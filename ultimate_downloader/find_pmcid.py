"""PMID / DOI -> PMCID 多通道解析器。

为什么需要多通道？
------------------

NCBI 的 ``idconv`` 接口虽然最快、最常命中，但它依赖跨表 join：PMID 在
PubMed 已 index、PMC 已 上线 fulltext，但 idconv 内部索引还没同步时，会返回
``records[].errmsg = "no PMCID found"``，把这条文献误标成"不在 PMC"。我们之前
``_resolve_pmcid`` 只查这一个接口，因此存在客观上"PMC 有这篇文章但找不到"的漏召。

本模块按以下顺序尝试，任一命中即停：

1. NCBI idconv (idtype=pmid) —— 最快，命中率最高
2. NCBI idconv (idtype=doi) —— PMID 没命中时常被 DOI 救回来
3. Europe PMC search (EXT_ID:{pmid} SRC:MED) —— Europe PMC 自己的 index
4. Europe PMC search (DOI:"{doi}")
5. NCBI elink (pubmed -> pmc) —— 老牌官方 link，独立数据通路
6. NCBI efetch (PubMed XML 中的 ArticleIdList[IdType="pmc"])

每一路都独立 ``try/except``，任意单路失败（超时 / 502 / parse error）都
不影响后续 channel；命中后写入进程级缓存。
"""

from __future__ import annotations

import logging
import re
import threading
import xml.etree.ElementTree as ET
from typing import Any, Callable, Optional

try:
    import requests
except ImportError:  # pragma: no cover - 仅在最小化运行环境下触发
    requests = None  # type: ignore


NCBI_IDCONV_URL = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
EUROPEPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
NCBI_EUTILS_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
NCBI_ELINK_URL = f"{NCBI_EUTILS_BASE}/elink.fcgi"
NCBI_EFETCH_URL = f"{NCBI_EUTILS_BASE}/efetch.fcgi"

DEFAULT_STRATEGIES: tuple[str, ...] = (
    "ncbi_idconv_pmid",
    "ncbi_idconv_doi",
    "europepmc_search_pmid",
    "europepmc_search_doi",
    "ncbi_elink",
    "ncbi_efetch",
)

logger = logging.getLogger("ultimate_downloader.find_pmcid")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def normalize_pmcid(value: Any) -> Optional[str]:
    """把 ``'PMC1234567'`` / ``'1234567'`` / ``'  pmc 1234567 '`` 统一成 ``'PMC1234567'``。"""
    if value is None:
        return None
    text = str(value).strip().upper().replace(" ", "")
    if not text:
        return None
    if text.startswith("PMC"):
        text = text[3:]
    if not text or not text.isdigit():
        return None
    return f"PMC{text}"


def strip_pmc_prefix(value: Any) -> Optional[str]:
    """与 :func:`normalize_pmcid` 一致，但只返回数字部分。"""
    norm = normalize_pmcid(value)
    if not norm:
        return None
    return norm[3:]


def _normalize_pmid(pmid: Optional[str]) -> Optional[str]:
    if pmid is None:
        return None
    s = str(pmid).strip()
    if not s or not s.isdigit():
        return None
    return s


def _normalize_doi(doi: Optional[str]) -> Optional[str]:
    if doi is None:
        return None
    s = str(doi).strip()
    if not s:
        return None
    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", s, flags=re.I)
    s = re.sub(r"^doi:\s*", "", s, flags=re.I)
    s = s.strip()
    return s or None


# ---------------------------------------------------------------------------
# main resolver
# ---------------------------------------------------------------------------


class PMCIDResolver:
    """PMID/DOI -> PMCID 的多通道解析器。

    线程安全：每次 ``resolve`` 调用是独立的；缓存有锁保护，
    传入的 ``session`` 必须线程安全（``requests.Session`` 满足该要求）。
    """

    DEFAULT_TIMEOUT = 15.0

    def __init__(
        self,
        *,
        session: Optional[Any] = None,
        contact_email: str = "",
        tool_name: str = "pdfdownloader",
        rate_limit_wait: Optional[Callable[[], None]] = None,
        timeout: float = DEFAULT_TIMEOUT,
        strategies: Optional[tuple[str, ...]] = None,
        cache: Optional[dict] = None,
        cache_lock: Optional[threading.Lock] = None,
        cache_negative: bool = True,
        log: Optional[logging.Logger] = None,
    ):
        if session is None:
            if requests is None:
                raise RuntimeError(
                    "requests 不可用，PMCIDResolver 需要传入 session 或安装 requests"
                )
            session = requests.Session()
        self._session = session
        self._contact_email = contact_email or ""
        self._tool_name = tool_name or "pdfdownloader"
        self._rate_limit_wait = rate_limit_wait or (lambda: None)
        self._timeout = max(1.0, float(timeout))
        self._strategies = tuple(strategies) if strategies else DEFAULT_STRATEGIES
        self._cache: dict[tuple[str, str], Optional[str]] = (
            cache if cache is not None else {}
        )
        self._cache_lock = cache_lock or threading.Lock()
        self._cache_negative = bool(cache_negative)
        self._log = log or logger

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------

    def resolve(
        self,
        *,
        pmid: Optional[str] = None,
        doi: Optional[str] = None,
    ) -> Optional[str]:
        """返回标准化的 ``PMC1234567``，没有则 None。``pmid`` / ``doi`` 至少一个非空。"""
        norm_pmid = _normalize_pmid(pmid)
        norm_doi = _normalize_doi(doi)
        if not norm_pmid and not norm_doi:
            return None

        cache_key = (norm_pmid or "", (norm_doi or "").lower())
        with self._cache_lock:
            if cache_key in self._cache:
                return self._cache[cache_key]

        strategies = self._build_strategy_chain(norm_pmid, norm_doi)
        resolved: Optional[str] = None
        first_error: Optional[str] = None

        for name, runner in strategies:
            try:
                self._rate_limit_wait()
                candidate = runner()
            except Exception as exc:
                if first_error is None:
                    first_error = f"{name}: {exc}"
                self._log.debug(
                    "PMCID strategy %s 失败 pmid=%s doi=%s: %s",
                    name,
                    norm_pmid,
                    norm_doi,
                    exc,
                )
                continue
            normalized = normalize_pmcid(candidate)
            if normalized:
                self._log.info(
                    "PMCID 解析命中 strategy=%s pmid=%s doi=%s -> %s",
                    name,
                    norm_pmid,
                    norm_doi,
                    normalized,
                )
                resolved = normalized
                break

        if resolved is None and first_error is not None:
            self._log.debug(
                "PMCID 所有 strategy 都未命中 pmid=%s doi=%s, first_error=%s",
                norm_pmid,
                norm_doi,
                first_error,
            )

        if resolved is not None or self._cache_negative:
            with self._cache_lock:
                self._cache[cache_key] = resolved
        return resolved

    def resolve_pmid(self, pmid: Optional[str]) -> Optional[str]:
        """单参数兼容入口，等价于 ``resolve(pmid=pmid)``。"""
        return self.resolve(pmid=pmid)

    # ------------------------------------------------------------------
    # strategy chain
    # ------------------------------------------------------------------

    def _build_strategy_chain(
        self,
        pmid: Optional[str],
        doi: Optional[str],
    ) -> list[tuple[str, Callable[[], Optional[str]]]]:
        registry: dict[str, Callable[[], Optional[str]]] = {}
        if pmid:
            registry["ncbi_idconv_pmid"] = lambda: self._via_idconv(pmid, "pmid")
            registry["europepmc_search_pmid"] = lambda: self._via_europepmc_search(
                pmid=pmid
            )
            registry["ncbi_elink"] = lambda: self._via_ncbi_elink(pmid)
            registry["ncbi_efetch"] = lambda: self._via_ncbi_efetch(pmid)
        if doi:
            registry["ncbi_idconv_doi"] = lambda: self._via_idconv(doi, "doi")
            registry["europepmc_search_doi"] = lambda: self._via_europepmc_search(
                doi=doi
            )

        chain = []
        for name in self._strategies:
            runner = registry.get(name)
            if runner is not None:
                chain.append((name, runner))
        return chain

    # ------------------------------------------------------------------
    # individual strategies
    # ------------------------------------------------------------------

    def _via_idconv(self, identifier: str, idtype: str) -> Optional[str]:
        params = {
            "ids": identifier,
            "idtype": idtype,
            "format": "json",
            "tool": self._tool_name,
        }
        if self._contact_email:
            params["email"] = self._contact_email
        response = self._session.get(
            NCBI_IDCONV_URL, params=params, timeout=self._timeout
        )
        response.raise_for_status()
        payload = response.json() or {}
        for record in payload.get("records", []) or []:
            errmsg = record.get("errmsg")
            if errmsg:
                # idconv 的 errmsg 包含 "no PMCID found" / "PMID xxxx is not a valid id" 等。
                # 我们只是跳过这一条 record；后续 strategy 仍可补救。
                self._log.debug(
                    "idconv errmsg (%s=%s): %s", idtype, identifier, errmsg
                )
                continue
            candidate = record.get("pmcid")
            if candidate:
                return candidate
        return None

    def _via_europepmc_search(
        self,
        *,
        pmid: Optional[str] = None,
        doi: Optional[str] = None,
    ) -> Optional[str]:
        if pmid:
            query = f"EXT_ID:{pmid} AND SRC:MED"
        elif doi:
            # DOI 中可能含特殊字符，用引号包住交给 Europe PMC 解析。
            query = f'DOI:"{doi}"'
        else:
            return None
        params = {
            "query": query,
            "format": "json",
            "resultType": "lite",
            "pageSize": 5,
            "tool": self._tool_name,
        }
        if self._contact_email:
            params["email"] = self._contact_email
        response = self._session.get(
            EUROPEPMC_SEARCH_URL, params=params, timeout=self._timeout
        )
        response.raise_for_status()
        payload = response.json() or {}
        for record in payload.get("resultList", {}).get("result", []) or []:
            candidate = record.get("pmcid")
            if candidate:
                return candidate
        return None

    def _via_ncbi_elink(self, pmid: str) -> Optional[str]:
        params = {
            "dbfrom": "pubmed",
            "db": "pmc",
            "id": pmid,
            "tool": self._tool_name,
        }
        if self._contact_email:
            params["email"] = self._contact_email
        response = self._session.get(
            NCBI_ELINK_URL, params=params, timeout=self._timeout
        )
        response.raise_for_status()
        try:
            root = ET.fromstring(response.text)
        except ET.ParseError as exc:
            self._log.debug("elink XML 解析失败 pmid=%s: %s", pmid, exc)
            return None
        # 严格定位 LinkSet/LinkSetDb[DbTo='pmc']/Link/Id
        for linkset_db in root.iter("LinkSetDb"):
            db_to = linkset_db.findtext("DbTo")
            if db_to != "pmc":
                continue
            for link in linkset_db.iter("Link"):
                pmc_id = link.findtext("Id")
                if pmc_id and pmc_id.strip().isdigit():
                    return pmc_id.strip()
        return None

    def _via_ncbi_efetch(self, pmid: str) -> Optional[str]:
        params = {
            "db": "pubmed",
            "id": pmid,
            "retmode": "xml",
            "tool": self._tool_name,
        }
        if self._contact_email:
            params["email"] = self._contact_email
        response = self._session.get(
            NCBI_EFETCH_URL, params=params, timeout=self._timeout
        )
        response.raise_for_status()
        try:
            root = ET.fromstring(response.text)
        except ET.ParseError as exc:
            self._log.debug("efetch XML 解析失败 pmid=%s: %s", pmid, exc)
            return None
        for aid in root.iter("ArticleId"):
            if (aid.get("IdType") or "").lower() == "pmc" and aid.text:
                return aid.text
        return None


__all__ = [
    "DEFAULT_STRATEGIES",
    "EUROPEPMC_SEARCH_URL",
    "NCBI_EFETCH_URL",
    "NCBI_ELINK_URL",
    "NCBI_IDCONV_URL",
    "PMCIDResolver",
    "normalize_pmcid",
    "strip_pmc_prefix",
]
