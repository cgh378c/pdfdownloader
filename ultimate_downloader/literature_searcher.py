from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional


PUBMED_SEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_FETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
SEMANTIC_SCHOLAR_SEARCH_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
SEMANTIC_SCHOLAR_PAPER_URL = "https://api.semanticscholar.org/graph/v1/paper"
SEMANTIC_SCHOLAR_FIELDS = ",".join(
    [
        "title",
        "authors",
        "year",
        "venue",
        "abstract",
        "url",
        "externalIds",
        "publicationDate",
        "citationCount",
    ]
)
STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "into",
    "that",
    "this",
    "using",
    "study",
    "analysis",
    "research",
}
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 0.2
RETRYABLE_HTTP_STATUS_CODES = {429, 500, 502, 503, 504}
SOURCE_PUBMED = "pubmed"
SOURCE_SEMANTIC_SCHOLAR = "semantic_scholar"


logger = logging.getLogger("ultimate_downloader.literature_searcher")


@dataclass
class Literature:
    title: str
    authors: list[str]
    abstract: str
    publication_date: str
    journal: str
    doi: Optional[str] = None
    pmid: Optional[str] = None
    semantic_scholar_id: Optional[str] = None
    url: Optional[str] = None
    citation_count: Optional[int] = None
    source: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QueryBundle:
    pubmed_query: str
    semantic_scholar_query: str


@dataclass
class SearchPayload:
    query: str
    generated_at: str
    pubmed_query: str
    semantic_scholar_query: str
    pubmed: list[Literature] = field(default_factory=list)
    semantic_scholar: list[Literature] = field(default_factory=list)
    pubmed_status: str = "skipped"
    semantic_scholar_status: str = "skipped"
    pubmed_error: Optional[str] = None
    semantic_scholar_error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "generated_at": self.generated_at,
            "pubmed_query": self.pubmed_query,
            "semantic_scholar_query": self.semantic_scholar_query,
            "pubmed": [paper.to_dict() for paper in self.pubmed],
            "semantic_scholar": [paper.to_dict() for paper in self.semantic_scholar],
            "pubmed_status": self.pubmed_status,
            "semantic_scholar_status": self.semantic_scholar_status,
            "pubmed_error": self.pubmed_error,
            "semantic_scholar_error": self.semantic_scholar_error,
        }


class LiteratureQueryGenerator:
    def generate_queries(self, intent: str) -> QueryBundle:
        keywords = self._extract_keywords(intent)
        pubmed_query = " AND ".join(f'"{keyword}"[TIAB]' for keyword in keywords)
        semantic_query = " ".join(keywords)
        return QueryBundle(
            pubmed_query=pubmed_query,
            semantic_scholar_query=semantic_query,
        )

    def _extract_keywords(self, intent: str) -> list[str]:
        tokens = re.findall(r"[A-Za-z0-9\-]+", intent.lower())
        keywords = [token for token in tokens if token not in STOPWORDS]
        if not keywords:
            return ["tumor", "microenvironment"]
        return keywords[:8]


class RateLimitedSearcher:
    def __init__(
        self,
        *,
        rate_limit_seconds: float,
        time_func: Optional[Callable[[], float]] = None,
        sleep_func: Optional[Callable[[float], None]] = None,
    ):
        self.rate_limit_seconds = rate_limit_seconds
        self._time_func = time_func or time.time
        self._sleep_func = sleep_func or time.sleep
        self._last_request_time: Optional[float] = None

    def _wait_for_rate_limit(self) -> None:
        current_time = self._time_func()
        if self._last_request_time is not None:
            elapsed = current_time - self._last_request_time
            if elapsed < self.rate_limit_seconds:
                self._sleep_func(self.rate_limit_seconds - elapsed)
        self._last_request_time = current_time


class PubMedSearcher(RateLimitedSearcher):
    def __init__(
        self,
        *,
        json_fetcher: Callable[..., dict[str, Any]],
        text_fetcher: Callable[..., str],
        api_key: Optional[str] = None,
        time_func: Optional[Callable[[], float]] = None,
        sleep_func: Optional[Callable[[float], None]] = None,
    ):
        rate_limit_seconds = 0.5 if api_key else 1.0
        super().__init__(
            rate_limit_seconds=rate_limit_seconds,
            time_func=time_func,
            sleep_func=sleep_func,
        )
        self._json_fetcher = json_fetcher
        self._text_fetcher = text_fetcher
        self._api_key = api_key

    def search(self, query: str, max_results: int = 10) -> list[Literature]:
        logger.info("开始检索 PubMed: query=%r, max_results=%s", query, max_results)
        try:
            self._wait_for_rate_limit()
            payload = self._json_fetcher(
                "pubmed-search",
                query=query,
                max_results=max_results,
                api_key=self._api_key,
            )
            pmids = payload.get("esearchresult", {}).get("idlist", [])
            if not pmids:
                logger.warning("PubMed 未检索到结果: query=%r", query)
                return []

            self._wait_for_rate_limit()
            xml_text = self._text_fetcher(
                "pubmed-fetch",
                ids=pmids,
                api_key=self._api_key,
            )
            papers = self._parse_fetch_xml(xml_text)
            if papers:
                logger.info("PubMed 检索成功: query=%r, count=%s", query, len(papers))
            else:
                logger.warning("PubMed 未检索到有效文献: query=%r", query)
            return papers
        except Exception:
            logger.error("PubMed 检索失败: query=%r", query, exc_info=True)
            raise

    def search_by_pmid(self, pmid: str) -> Optional[Literature]:
        results = self.search(f'"{pmid}"[PMID]', max_results=1)
        literature = results[0] if results else None
        if literature is not None:
            logger.info("通过 PMID 检索成功: pmid=%s, title=%s", pmid, _truncate_text(literature.title))
        else:
            logger.warning("未找到 PMID 对应文献: pmid=%s", pmid)
        return literature

    def _parse_fetch_xml(self, xml_text: str) -> list[Literature]:
        root = ET.fromstring(xml_text)
        papers: list[Literature] = []
        for article in root.findall(".//PubmedArticle"):
            medline = article.find("MedlineCitation")
            article_node = medline.find("Article") if medline is not None else None
            if medline is None or article_node is None:
                continue

            title = self._read_text(article_node.find("ArticleTitle"))
            if not title:
                continue

            authors = []
            for author in article_node.findall(".//Author"):
                parts = [self._read_text(author.find("ForeName")), self._read_text(author.find("LastName"))]
                full_name = " ".join(part for part in parts if part).strip()
                if full_name:
                    authors.append(full_name)

            abstract_parts = []
            for abstract_node in article_node.findall(".//AbstractText"):
                abstract_text = "".join(abstract_node.itertext()).strip()
                if abstract_text:
                    abstract_parts.append(abstract_text)
            abstract = "\n".join(abstract_parts)
            journal = self._read_text(article_node.find(".//Journal/Title"))
            year = self._read_text(article_node.find(".//JournalIssue/PubDate/Year"))
            pmid = self._read_text(medline.find("PMID"))
            doi = None
            for article_id in article.findall(".//ArticleId"):
                if (article_id.get("IdType") or "").lower() == "doi":
                    doi = self._read_text(article_id)
                    break

            papers.append(
                Literature(
                    title=title,
                    authors=authors,
                    abstract=abstract,
                    publication_date=year,
                    journal=journal,
                    doi=doi or None,
                    pmid=pmid or None,
                    source="PubMed",
                )
            )
        return papers

    def _read_text(self, element: Optional[ET.Element]) -> str:
        if element is None:
            return ""
        return "".join(element.itertext()).strip()


class SemanticScholarSearcher(RateLimitedSearcher):
    def __init__(
        self,
        *,
        json_fetcher: Callable[..., dict[str, Any]],
        api_key: Optional[str] = None,
        time_func: Optional[Callable[[], float]] = None,
        sleep_func: Optional[Callable[[float], None]] = None,
    ):
        rate_limit_seconds = 1.5 if api_key else 3.0
        super().__init__(
            rate_limit_seconds=rate_limit_seconds,
            time_func=time_func,
            sleep_func=sleep_func,
        )
        self._json_fetcher = json_fetcher
        self._api_key = api_key

    def search(self, query: str, max_results: int = 10) -> list[Literature]:
        logger.info("开始检索 Semantic Scholar: query=%r, max_results=%s", query, max_results)
        try:
            self._wait_for_rate_limit()
            payload = self._json_fetcher(
                "semantic-search",
                query=query,
                max_results=max_results,
                api_key=self._api_key,
            )
            papers = [
                paper
                for item in payload.get("data", [])
                if (paper := self._parse_record(item)) is not None
            ]
            if papers:
                logger.info("Semantic Scholar 检索成功: query=%r, count=%s", query, len(papers))
            else:
                logger.warning("Semantic Scholar 未检索到结果: query=%r", query)
            return papers
        except Exception:
            logger.error("Semantic Scholar 检索失败: query=%r", query, exc_info=True)
            raise

    def search_by_paper_id(self, paper_id: str) -> Optional[Literature]:
        logger.info("开始通过 Semantic Scholar ID 检索文献: paper_id=%s", paper_id)
        try:
            self._wait_for_rate_limit()
            payload = self._json_fetcher(
                "semantic-paper",
                paper_id=paper_id,
                api_key=self._api_key,
            )
            literature = self._parse_record(payload)
            if literature is not None:
                logger.info(
                    "通过 Semantic Scholar ID 检索成功: paper_id=%s, title=%s",
                    paper_id,
                    _truncate_text(literature.title),
                )
            else:
                logger.warning("未找到 Semantic Scholar ID 对应文献: paper_id=%s", paper_id)
            return literature
        except Exception:
            logger.error("通过 Semantic Scholar ID 检索失败: paper_id=%s", paper_id, exc_info=True)
            raise

    def _parse_record(self, raw_data: dict[str, Any]) -> Optional[Literature]:
        title = raw_data.get("title", "").strip()
        if not title:
            return None
        external_ids = raw_data.get("externalIds") or {}
        return Literature(
            title=title,
            authors=[author.get("name", "").strip() for author in raw_data.get("authors", []) if author.get("name")],
            abstract=(raw_data.get("abstract") or "").strip(),
            publication_date=(raw_data.get("publicationDate") or str(raw_data.get("year") or "")).strip(),
            journal=(raw_data.get("venue") or "").strip(),
            doi=(
                external_ids.get("DOI")
                or external_ids.get("doi")
                or raw_data.get("doi")
                or None
            ),
            pmid=(
                external_ids.get("PubMed")
                or external_ids.get("pubmed")
                or external_ids.get("PMID")
                or external_ids.get("pmid")
                or None
            ),
            semantic_scholar_id=(raw_data.get("paperId") or "").strip() or None,
            url=(raw_data.get("url") or "").strip() or None,
            citation_count=raw_data.get("citationCount"),
            source="Semantic Scholar",
        )


class LiteratureSearcher:
    def __init__(
        self,
        *,
        json_fetcher: Optional[Callable[..., dict[str, Any]]] = None,
        text_fetcher: Optional[Callable[..., str]] = None,
        semantic_scholar_api_key: Optional[str] = None,
        ncbi_api_key: Optional[str] = None,
        source_executor_factory: Optional[Callable[[int], Any]] = None,
    ):
        self._json_fetcher = json_fetcher or _default_json_fetcher
        self._text_fetcher = text_fetcher or _default_text_fetcher
        self._source_executor_factory = source_executor_factory or _default_source_executor_factory
        self.query_generator = LiteratureQueryGenerator()
        self.pubmed_searcher = PubMedSearcher(
            json_fetcher=self._json_fetcher,
            text_fetcher=self._text_fetcher,
            api_key=ncbi_api_key or os.environ.get("NCBI_API_KEY"),
        )
        self.semantic_scholar_searcher = SemanticScholarSearcher(
            json_fetcher=self._json_fetcher,
            api_key=semantic_scholar_api_key or os.environ.get("SEMANTIC_SCHOLAR_API_KEY"),
        )

    def generate_queries(self, intent: str) -> QueryBundle:
        return self.query_generator.generate_queries(intent)

    def search_by_intent(self, intent: str, max_results: int = 10) -> dict[str, Any]:
        logger.info("开始按意图检索文献: intent=%r, max_results=%s", intent, max_results)
        queries = self.generate_queries(intent)
        logger.info(
            "已生成检索语句: pubmed_query=%r, semantic_scholar_query=%r",
            queries.pubmed_query,
            queries.semantic_scholar_query,
        )
        result = self.search_by_query(
            pubmed_query=queries.pubmed_query,
            semantic_scholar_query=queries.semantic_scholar_query,
            max_results=max_results,
        )
        result["query"] = intent
        error_sources = [
            source_name
            for source_name in (SOURCE_PUBMED, SOURCE_SEMANTIC_SCHOLAR)
            if result.get(f"{source_name}_status") == "error"
        ]
        logger.info(
            "文献检索完成: intent=%r, pubmed_count=%s, semantic_scholar_count=%s, total=%s, error_sources=%s",
            intent,
            len(result["pubmed"]),
            len(result["semantic_scholar"]),
            len(result["pubmed"]) + len(result["semantic_scholar"]),
            ",".join(error_sources) if error_sources else "none",
        )
        return result

    def search_by_query(
        self,
        *,
        pubmed_query: Optional[str] = None,
        semantic_scholar_query: Optional[str] = None,
        max_results: int = 10,
    ) -> dict[str, Any]:
        result = {
            "pubmed_query": pubmed_query or "",
            "semantic_scholar_query": semantic_scholar_query or "",
            "pubmed": [],
            "semantic_scholar": [],
            "pubmed_status": "skipped",
            "semantic_scholar_status": "skipped",
            "pubmed_error": None,
            "semantic_scholar_error": None,
        }
        source_jobs: list[tuple[str, str, Callable[[str, int], list[Literature]], str]] = []
        if pubmed_query:
            source_jobs.append((SOURCE_PUBMED, "PubMed", self.pubmed_searcher.search, pubmed_query))
        if semantic_scholar_query:
            source_jobs.append(
                (
                    SOURCE_SEMANTIC_SCHOLAR,
                    "Semantic Scholar",
                    self.semantic_scholar_searcher.search,
                    semantic_scholar_query,
                )
            )

        if not source_jobs:
            return result

        with self._source_executor_factory(len(source_jobs)) as executor:
            futures = {
                source_name: executor.submit(self._run_source_search, display_name, search_func, query, max_results)
                for source_name, display_name, search_func, query in source_jobs
            }

            for source_name, source_result in ((name, future.result()) for name, future in futures.items()):
                result[source_name] = source_result["items"]
                result[f"{source_name}_status"] = source_result["status"]
                result[f"{source_name}_error"] = source_result["error"]

        return result

    def search_by_identifier(self, identifier: str, id_type: str = "auto") -> Optional[Literature]:
        kind = self._detect_id_type(identifier) if id_type == "auto" else id_type
        logger.info("开始按标识符检索文献: identifier=%r, id_type=%s", identifier, kind)
        if kind == "pmid":
            literature = self.pubmed_searcher.search_by_pmid(identifier)
        elif kind == "semantic_scholar":
            literature = self.semantic_scholar_searcher.search_by_paper_id(identifier)
        elif kind == "doi":
            results = self.semantic_scholar_searcher.search(identifier, max_results=1)
            literature = results[0] if results else None
        else:
            logger.warning("无法识别的文献标识符类型: identifier=%r, id_type=%s", identifier, kind)
            return None

        if literature is not None:
            logger.info(
                "按标识符检索成功: identifier=%r, id_type=%s, title=%s",
                identifier,
                kind,
                _truncate_text(literature.title),
            )
        else:
            logger.warning("按标识符未找到文献: identifier=%r, id_type=%s", identifier, kind)
        return literature

    def build_payload(self, query: str, result: dict[str, Any]) -> SearchPayload:
        return SearchPayload(
            query=query,
            generated_at=datetime.now().isoformat(timespec="seconds"),
            pubmed_query=result.get("pubmed_query", ""),
            semantic_scholar_query=result.get("semantic_scholar_query", ""),
            pubmed=result.get("pubmed", []),
            semantic_scholar=result.get("semantic_scholar", []),
            pubmed_status=result.get("pubmed_status", "skipped"),
            semantic_scholar_status=result.get("semantic_scholar_status", "skipped"),
            pubmed_error=result.get("pubmed_error"),
            semantic_scholar_error=result.get("semantic_scholar_error"),
        )

    def _detect_id_type(self, identifier: str) -> str:
        value = identifier.strip()
        if value.isdigit():
            return "pmid"
        if value.startswith("10.") or "/" in value:
            return "doi"
        return "semantic_scholar"

    def _run_source_search(
        self,
        display_name: str,
        search_func: Callable[[str, int], list[Literature]],
        query: str,
        max_results: int,
    ) -> dict[str, Any]:
        logger.info("准备执行 %s 检索: query=%r", display_name, query)
        try:
            items = search_func(query, max_results=max_results)
            if items:
                logger.info("%s 来源检索完成: query=%r, count=%s", display_name, query, len(items))
            else:
                logger.warning("%s 未检索到结果: query=%r", display_name, query)
            return {"items": items, "status": "success", "error": None}
        except Exception as exc:
            logger.error("%s 来源检索失败但将继续其它来源: query=%r", display_name, query, exc_info=True)
            return {"items": [], "status": "error", "error": str(exc)}


def _default_json_fetcher(kind: str, **kwargs: Any) -> dict[str, Any]:
    if kind == "pubmed-search":
        params = {
            "db": "pubmed",
            "term": kwargs["query"],
            "retmode": "json",
            "retmax": kwargs["max_results"],
            "sort": "relevance",
        }
        if kwargs.get("api_key"):
            params["api_key"] = kwargs["api_key"]
        return _request_json(PUBMED_SEARCH_URL, params=params)

    if kind == "semantic-search":
        params = {
            "query": kwargs["query"],
            "limit": kwargs["max_results"],
            "fields": SEMANTIC_SCHOLAR_FIELDS,
        }
        headers = _semantic_headers(kwargs.get("api_key"))
        return _request_json(SEMANTIC_SCHOLAR_SEARCH_URL, params=params, headers=headers)

    if kind == "semantic-paper":
        url = f"{SEMANTIC_SCHOLAR_PAPER_URL}/{urllib.parse.quote(kwargs['paper_id'])}"
        params = {"fields": SEMANTIC_SCHOLAR_FIELDS}
        headers = _semantic_headers(kwargs.get("api_key"))
        return _request_json(url, params=params, headers=headers)

    raise ValueError(f"Unsupported JSON fetch kind: {kind}")


def _default_text_fetcher(kind: str, **kwargs: Any) -> str:
    if kind == "pubmed-fetch":
        params = {
            "db": "pubmed",
            "id": ",".join(kwargs["ids"]),
            "retmode": "xml",
            "rettype": "abstract",
        }
        if kwargs.get("api_key"):
            params["api_key"] = kwargs["api_key"]
        return _request_text(PUBMED_FETCH_URL, params=params)
    raise ValueError(f"Unsupported text fetch kind: {kind}")


def _request_json(url: str, *, params: dict[str, Any], headers: Optional[dict[str, str]] = None) -> dict[str, Any]:
    text = _request_text(url, params=params, headers=headers)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        logger.error("JSON 解析失败: url=%s, params=%r", url, params, exc_info=True)
        raise


def _request_text(url: str, *, params: dict[str, Any], headers: Optional[dict[str, str]] = None) -> str:
    query = urllib.parse.urlencode(params, doseq=True)
    request = urllib.request.Request(
        f"{url}?{query}",
        headers=headers or {},
        method="GET",
    )
    last_error: Optional[Exception] = None
    for attempt in range(1, DEFAULT_MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT_SECONDS) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            last_error = exc
            if _should_retry_http_error(exc) and attempt < DEFAULT_MAX_RETRIES:
                delay = _compute_retry_delay(attempt, exc.headers)
                logger.warning(
                    "请求文本内容失败，准备重试: url=%s, params=%r, attempt=%s/%s, status=%s, delay=%.2fs",
                    url,
                    params,
                    attempt,
                    DEFAULT_MAX_RETRIES,
                    exc.code,
                    delay,
                )
                time.sleep(delay)
                continue
            logger.error("请求文本内容失败: url=%s, params=%r", url, params, exc_info=True)
            raise
        except (TimeoutError, socket.timeout, urllib.error.URLError) as exc:
            last_error = exc
            if attempt < DEFAULT_MAX_RETRIES:
                delay = _compute_retry_delay(attempt)
                logger.warning(
                    "请求文本内容超时或连接失败，准备重试: url=%s, params=%r, attempt=%s/%s, delay=%.2fs",
                    url,
                    params,
                    attempt,
                    DEFAULT_MAX_RETRIES,
                    delay,
                )
                time.sleep(delay)
                continue
            logger.error("请求文本内容失败: url=%s, params=%r", url, params, exc_info=True)
            raise

    if last_error is not None:
        raise last_error
    raise RuntimeError(f"请求文本内容失败: {url}")


def _semantic_headers(api_key: Optional[str]) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "ultimate-downloader/1.0"}
    if api_key:
        headers["x-api-key"] = api_key
    return headers


def _truncate_text(value: str, limit: int = 80) -> str:
    if len(value) <= limit:
        return value
    return f"{value[: limit - 3]}..."


def _should_retry_http_error(exc: urllib.error.HTTPError) -> bool:
    return exc.code in RETRYABLE_HTTP_STATUS_CODES


def _compute_retry_delay(attempt: int, headers: Optional[Any] = None) -> float:
    retry_after = None
    if headers is not None:
        retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return max(float(retry_after), 0.0)
        except ValueError:
            pass
    return DEFAULT_RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))


def _default_source_executor_factory(worker_count: int) -> ThreadPoolExecutor:
    return ThreadPoolExecutor(max_workers=max(worker_count, 1), thread_name_prefix="ultimate-search")
