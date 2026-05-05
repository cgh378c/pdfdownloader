"""意图搜索：用 LLM 生成 PubMed 检索句，并执行 PubMed/Crossref 检索。

精简自 ``pdfdownloaderbase.py``，删除：
- Semantic Scholar 检索器
- PDF 下载、OA 分类、期刊抓取
- 重复的 ``LiteratureSearchGenerator.__init__``
"""

from __future__ import annotations

import logging
import os
import random
import time
import xml.etree.ElementTree as ET
from time import sleep
from typing import Any, Dict, List, Optional

import requests

try:
    from openai import AzureOpenAI
except ImportError:  # pragma: no cover - openai 在最小依赖下可能未安装
    AzureOpenAI = None  # type: ignore

try:
    from .literature import Literature
except ImportError:  # 允许 ``python api.py`` 这种直接运行
    from literature import Literature  # type: ignore


logger = logging.getLogger("intent_search_and_download.searcher")


PUBMED_API_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
CROSSREF_WORK_URL = "https://api.crossref.org/works/"

AZURE_OPENAI_CONFIG: Dict[str, str] = {
    "endpoint": os.environ.get(
        "AZURE_OPENAI_ENDPOINT", "https://athena13.openai.azure.com/"
    ),
    "deployment": os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-5"),
    "subscription_key": os.environ.get("AZURE_OPENAI_API_KEY", ""),
    "api_version": os.environ.get("AZURE_OPENAI_API_VERSION", "2024-12-01-preview"),
}


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


class RateLimiter:
    """以"上次请求间隔"为粒度的简单速率限制器。"""

    def __init__(self, rate_limit: float = 1.0):
        self.rate_limit = rate_limit
        self._last_request_time = 0.0

    def wait(self) -> None:
        elapsed = time.time() - self._last_request_time
        if elapsed < self.rate_limit:
            sleep(self.rate_limit - elapsed)
        self._last_request_time = time.time()


# ---------------------------------------------------------------------------
# PubMed searcher
# ---------------------------------------------------------------------------


class PubMedSearcher:
    """PubMed E-utilities 检索器。"""

    def __init__(self, api_key: Optional[str] = None, max_retries: int = 3):
        self.api_key = api_key or os.environ.get("NCBI_API_KEY") or None
        self.rate_limit = 0.5 if self.api_key else 1.0
        self.rate_limiter = RateLimiter(self.rate_limit)
        self.session = requests.Session()
        self.max_retries = max_retries
        self.base_url = PUBMED_API_BASE

    # ---- 公开 API ----

    def search(self, query: str, max_results: int = 50, **kwargs: Any) -> List[Literature]:
        """按检索句搜索 PubMed，返回 ``Literature`` 列表。"""
        try:
            pmids = self._search_pmids(query, max_results, **kwargs)
            if not pmids:
                logger.info("PubMed 未检索到任何 PMID: query=%r", query[:80])
                return []
            return self._fetch_details(pmids)
        except Exception as exc:
            logger.error("PubMed 检索失败: %s", exc)
            return []

    def search_by_pmid(self, pmid: str) -> Optional[Literature]:
        """按 PMID 取单篇文献元数据。"""
        pmid = (pmid or "").strip()
        if not pmid:
            return None

        params: Dict[str, Any] = {
            "db": "pubmed",
            "id": pmid,
            "retmode": "xml",
            "rettype": "abstract",
        }
        if self.api_key:
            params["api_key"] = self.api_key

        try:
            self.rate_limiter.wait()
            response = self.session.get(
                f"{self.base_url}efetch.fcgi", params=params, timeout=30
            )
            response.raise_for_status()
            root = ET.fromstring(response.content)
            for article in root.findall("PubmedArticle"):
                literature = self._parse_literature(article)
                if literature:
                    return literature
            return None
        except (requests.RequestException, ET.ParseError) as exc:
            logger.error("通过 PMID 检索失败 - PMID=%s, error=%s", pmid, exc)
            return None

    # ---- 内部实现 ----

    def _search_pmids(self, query: str, max_results: int, **kwargs: Any) -> List[str]:
        params: Dict[str, Any] = {
            "db": "pubmed",
            "term": query,
            "retmode": "json",
            "retmax": min(max_results, 10000),
            "sort": kwargs.get("sort", "relevance"),
        }
        if self.api_key:
            params["api_key"] = self.api_key
        if "mindate" in kwargs:
            params["mindate"] = kwargs["mindate"]
        if "maxdate" in kwargs:
            params["maxdate"] = kwargs["maxdate"]
        if "mindate" in params or "maxdate" in params:
            params.setdefault("datetype", "pdat")

        # 长查询用 POST 避免 414
        use_post = len(query) > 500
        data = self._make_request(
            f"{self.base_url}esearch.fcgi", params=params, use_post=use_post
        )
        idlist = data.get("esearchresult", {}).get("idlist", [])
        return [str(pmid) for pmid in idlist]

    def _fetch_details(self, pmids: List[str]) -> List[Literature]:
        if not pmids:
            return []

        params: Dict[str, Any] = {
            "db": "pubmed",
            "id": ",".join(pmids),
            "retmode": "xml",
            "rettype": "abstract",
        }
        if self.api_key:
            params["api_key"] = self.api_key

        try:
            self.rate_limiter.wait()
            response = self.session.get(
                f"{self.base_url}efetch.fcgi", params=params, timeout=30
            )
            response.raise_for_status()
            root = ET.fromstring(response.content)
            results: List[Literature] = []
            for article in root.findall("PubmedArticle"):
                literature = self._parse_literature(article)
                if literature:
                    results.append(literature)
            return results
        except (requests.RequestException, ET.ParseError) as exc:
            logger.error("PubMed efetch 失败: %s", exc)
            return []

    def _parse_literature(self, raw_data: ET.Element) -> Optional[Literature]:
        try:
            medline_citation = raw_data.find("MedlineCitation")
            if medline_citation is None:
                return None
            article = medline_citation.find("Article")
            if article is None:
                return None

            title_elem = article.find("ArticleTitle")
            title = title_elem.text if title_elem is not None and title_elem.text else ""
            if not title:
                return None

            authors_list: List[str] = []
            author_list = article.find("AuthorList")
            if author_list is not None:
                for author in author_list.findall("Author"):
                    last = author.findtext("LastName") or ""
                    fore = author.findtext("ForeName") or ""
                    full = f"{last} {fore}".strip()
                    if full:
                        authors_list.append(full)

            abstract = ""
            abstract_elem = article.find("Abstract")
            if abstract_elem is not None:
                parts = [
                    text.text for text in abstract_elem.findall("AbstractText") if text.text
                ]
                abstract = " ".join(parts)

            journal = ""
            journal_elem = article.find("Journal")
            if journal_elem is not None:
                journal = journal_elem.findtext("Title") or ""

            publication_date = ""
            journal_issue = article.find("JournalIssue")
            if journal_issue is not None:
                pub_date = journal_issue.find("PubDate")
                if pub_date is not None:
                    year = pub_date.findtext("Year") or ""
                    month = pub_date.findtext("Month") or ""
                    if year and month:
                        publication_date = f"{year}-{month}"
                    elif year:
                        publication_date = year

            doi = ""
            article_ids_parent = raw_data.find("PubmedData")
            if article_ids_parent is not None:
                article_ids = article_ids_parent.find("ArticleIdList")
                if article_ids is not None:
                    for article_id in article_ids.findall("ArticleId"):
                        if (article_id.get("IdType") or "").lower() == "doi" and article_id.text:
                            doi = article_id.text
                            break

            pmid = medline_citation.findtext("PMID") or ""

            return Literature(
                title=title,
                authors=authors_list,
                abstract=abstract,
                publication_date=publication_date,
                journal=journal,
                doi=doi or None,
                pmid=pmid or None,
                source="PubMed",
                url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else None,
            )
        except Exception as exc:
            logger.error("解析 PubMed XML 失败: %s", exc)
            return None

    def _make_request(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        use_post: bool = False,
        retry_count: int = 0,
    ) -> Dict[str, Any]:
        self.rate_limiter.wait()
        try:
            if use_post:
                response = self.session.post(url, data=params, timeout=30)
            else:
                response = self.session.get(url, params=params, timeout=30)

            if response.status_code == 429 and retry_count < self.max_retries:
                wait = (2 ** retry_count) * self.rate_limit + random.uniform(0, 1)
                logger.warning("触发限速，等待 %.1fs 后重试", wait)
                sleep(wait)
                return self._make_request(url, params, use_post, retry_count + 1)

            response.raise_for_status()
            return response.json()
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status and status >= 500 and retry_count < self.max_retries:
                wait = (2 ** retry_count) * self.rate_limit
                logger.warning("PubMed %s 错误，等待 %.1fs 后重试", status, wait)
                sleep(wait)
                return self._make_request(url, params, use_post, retry_count + 1)
            logger.error("PubMed HTTP 错误: %s", exc)
            return {}
        except (requests.ConnectionError, requests.Timeout) as exc:
            if retry_count < self.max_retries:
                wait = (2 ** retry_count) * self.rate_limit
                logger.warning("PubMed 网络错误，等待 %.1fs 后重试: %s", wait, exc)
                sleep(wait)
                return self._make_request(url, params, use_post, retry_count + 1)
            logger.error("PubMed 网络错误超出重试: %s", exc)
            return {}
        except requests.RequestException as exc:
            logger.error("PubMed 请求失败: %s", exc)
            return {}


# ---------------------------------------------------------------------------
# LLM-driven query generation
# ---------------------------------------------------------------------------


class LiteratureSearchGenerator:
    """通过 Azure OpenAI 把自然语言意图转成 PubMed 检索句；失败时退化到关键词提取。"""

    def __init__(self, config: Optional[Dict[str, str]] = None):
        cfg = config or AZURE_OPENAI_CONFIG
        self.model = cfg.get("deployment", "gpt-5")
        self.client = None

        subscription_key = cfg.get("subscription_key")
        if subscription_key and AzureOpenAI is not None:
            try:
                self.client = AzureOpenAI(
                    azure_endpoint=cfg["endpoint"],
                    api_key=subscription_key,
                    api_version=cfg["api_version"],
                )
                logger.info("Azure OpenAI 客户端初始化成功")
            except Exception as exc:
                logger.error("Azure OpenAI 初始化失败，将使用手工 fallback: %s", exc)
                self.client = None
        else:
            logger.warning("Azure OpenAI 未配置或 openai 未安装，将使用手工 fallback")

    # ---- 公开 API ----

    def generate_pubmed_query(self, intent: str, context: Optional[Dict] = None) -> str:
        if self.client is None:
            return self._manual_pubmed_query(intent, context)

        prompt = self._construct_pubmed_prompt(intent, context)
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是一个专业的医学文献检索专家，擅长生成 PubMed 检索句。\n"
                            "根据用户的检索意图生成符合 PubMed 语法的精确检索句：\n"
                            "1. 使用正确的 PubMed 字段标签（[TIAB], [MeSH], [AU] 等）\n"
                            "2. 合理使用布尔运算符（AND, OR, NOT）\n"
                            "3. 考虑同义词与近义词\n"
                            "4. 只返回检索句，不要任何解释"
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                max_completion_tokens=20000,
            )
            return response.choices[0].message.content.strip()
        except Exception as exc:
            logger.error("LLM 生成 PubMed 检索句失败，回退到手工 fallback: %s", exc)
            return self._manual_pubmed_query(intent, context)

    # ---- 内部实现 ----

    @staticmethod
    def _construct_pubmed_prompt(intent: str, context: Optional[Dict]) -> str:
        prompt = f"用户检索意图：{intent}\n\n"
        if context:
            prompt += "额外上下文：\n"
            for key, value in context.items():
                prompt += f"- {key}: {value}\n"
            prompt += "\n"
        prompt += "请生成对应的 PubMed 检索句："
        return prompt

    @staticmethod
    def _manual_pubmed_query(intent: str, context: Optional[Dict] = None) -> str:
        """没有 LLM 时的兜底：抽取关键词组合 [TIAB] 检索句。"""
        intent_lower = intent.lower()
        tumor_keywords = ["tumor", "cancer", "carcinoma", "neoplasm", "tumour", "malignant"]
        immune_keywords = ["immune", "immunotherapy", "checkpoint", "pd-1", "pd-l1", "ctla-4"]

        parts: List[str] = []
        for keyword in tumor_keywords + immune_keywords:
            if keyword in intent_lower:
                parts.append(f'"{keyword}"[TIAB]')

        if not parts:
            for word in intent.split()[:3]:
                if len(word) > 3:
                    parts.append(f'"{word}"[TIAB]')

        if len(parts) > 1:
            query = " AND ".join(parts)
        elif parts:
            query = parts[0]
        else:
            query = intent

        if context and "year_range" in context:
            year_range = str(context["year_range"])
            if "-" in year_range:
                start, end = year_range.split("-", 1)
                query += f" AND ({start.strip()}[PDAT] : {end.strip()}[PDAT])"

        return query


# ---------------------------------------------------------------------------
# Service entry point
# ---------------------------------------------------------------------------


class IntentSearchService:
    """对外暴露的入口：意图搜索 + PMID/DOI 单篇检索。"""

    def __init__(
        self,
        ncbi_api_key: Optional[str] = None,
        azure_config: Optional[Dict[str, str]] = None,
    ):
        self.pubmed_searcher = PubMedSearcher(api_key=ncbi_api_key)
        self.query_generator = LiteratureSearchGenerator(azure_config)

    # ---- 意图搜索 ----

    def search_by_intent(
        self,
        intent: str,
        context: Optional[Dict] = None,
        max_results: int = 50,
    ) -> Dict[str, Any]:
        query = self.query_generator.generate_pubmed_query(intent, context)
        pubmed_kwargs = self._extract_pubmed_params(context or {})
        results = self.pubmed_searcher.search(query, max_results=max_results, **pubmed_kwargs)
        return {
            "intent": intent,
            "pubmed_query": query,
            "results": results,
        }

    # ---- 标识符检索 ----

    def search_by_pmid(self, pmid: str) -> Optional[Literature]:
        return self.pubmed_searcher.search_by_pmid(pmid)

    def search_by_doi(self, doi: str) -> Optional[Literature]:
        """通过 Crossref 把 DOI 解析成 ``Literature``。"""
        doi = (doi or "").strip()
        if not doi:
            return None

        try:
            self.pubmed_searcher.rate_limiter.wait()
            response = self.pubmed_searcher.session.get(
                f"{CROSSREF_WORK_URL}{doi}", timeout=30
            )
            response.raise_for_status()
            message = response.json().get("message", {})
        except (requests.RequestException, ValueError) as exc:
            logger.error("Crossref 解析 DOI 失败 - DOI=%s, error=%s", doi, exc)
            return None

        title_list = message.get("title") or []
        title = title_list[0] if title_list else ""
        if not title:
            return None

        authors: List[str] = []
        for author in (message.get("author") or [])[:10]:
            if not isinstance(author, dict):
                continue
            given = author.get("given") or ""
            family = author.get("family") or ""
            full = f"{family} {given}".strip()
            if full:
                authors.append(full)

        date_parts = (
            message.get("issued", {}).get("date-parts")
            or message.get("created", {}).get("date-parts")
            or []
        )
        publication_date = ""
        if date_parts and date_parts[0]:
            publication_date = "-".join(str(p) for p in date_parts[0] if p is not None)

        container_titles = message.get("container-title") or []
        journal = container_titles[0] if container_titles else ""

        return Literature(
            title=title,
            authors=authors,
            abstract=message.get("abstract", "") or "",
            publication_date=publication_date,
            journal=journal,
            doi=doi,
            url=f"https://doi.org/{doi}",
            source="Crossref",
        )

    # ---- 工具 ----

    @staticmethod
    def _extract_pubmed_params(context: Dict) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        if "mindate" in context:
            params["mindate"] = context["mindate"]
        if "maxdate" in context:
            params["maxdate"] = context["maxdate"]
        if "year_range" in context:
            year_range = str(context["year_range"])
            if "-" in year_range:
                start, end = year_range.split("-", 1)
                params.setdefault("mindate", start.strip())
                params.setdefault("maxdate", end.strip())
        if "sort" in context:
            params["sort"] = context["sort"]
        return params


__all__ = [
    "AZURE_OPENAI_CONFIG",
    "IntentSearchService",
    "Literature",
    "LiteratureSearchGenerator",
    "PubMedSearcher",
    "RateLimiter",
]
