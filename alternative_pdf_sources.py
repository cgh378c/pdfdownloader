#!/usr/bin/env python
"""
Alternative PDF Sources Module
Implements additional open access APIs for PDF discovery:
- DOAJ (Directory of Open Access Journals)
- Europe PMC
- BASE (Bielefeld Academic Search Engine)
"""

from __future__ import annotations

import os
import json
import time
import logging
import hashlib
from typing import Optional, List, Dict, Tuple, Any
from dataclasses import dataclass
from threading import Lock
from urllib.parse import urlencode

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# API配置
DISABLE_BASE_API = os.environ.get("DISABLE_BASE_API", "false").lower() == "true"
BASE_API_TIMEOUT = int(os.environ.get("BASE_API_TIMEOUT", "3"))  # 默认3秒超时
BASE_API_HEALTH_CHECK_INTERVAL = int(os.environ.get("BASE_API_HEALTH_CHECK_INTERVAL", "1800"))  # 默认30分钟


class PDFSourceResult:
    """Result from alternative PDF source search"""

    def __init__(self, url: str, source: str, repository: Optional[str] = None,
                 license: Optional[str] = None, confidence: float = 0.0,
                 file_size: Optional[int] = None):
        self.url = url
        self.source = source
        self.repository = repository
        self.license = license
        self.confidence = confidence
        self.file_size = file_size


class EnhancedRateLimiter:
    """Rate limiter with adaptive timing based on API response"""

    def __init__(self, rate_limit: float = 5.0, backoff_factor: float = 1.5):
        self.rate_limit = rate_limit
        self.backoff_factor = backoff_factor
        self._last_request_time = 0
        self._lock = Lock()
        self._error_count = 0

    def wait(self):
        """Wait with adaptive timing based on recent errors"""
        with self._lock:
            current_time = time.time()
            time_since_last = current_time - self._last_request_time
            if time_since_last < self.rate_limit:
                sleep_time = self.rate_limit - time_since_last
                if self._error_count > 0:
                    sleep_time *= (self.backoff_factor ** self._error_count)
                logger.debug(f"Rate limiting: waiting {sleep_time:.2f}s (errors: {self._error_count})")
                time.sleep(sleep_time)
            self._last_request_time = time.time()

    def record_error(self):
        """Record an error to increase backoff"""
        with self._lock:
            self._error_count += 1
            if self._error_count > 5:
                self._error_count = 5  # Cap error count

    def record_success(self):
        """Record a success to reduce backoff"""
        with self._lock:
            if self._error_count > 0:
                self._error_count -= 1


class DOAJAPI:
    """Directory of Open Access Journals API integration"""

    def __init__(self, api_key: Optional[str] = None, rate_limit: float = 5.0):
        self.api_base = "https://doaj.org/api/v2/"
        self.api_key = api_key or os.environ.get("DOAJ_API_KEY")
        self.rate_limiter = EnhancedRateLimiter(rate_limit)
        self.session = self._setup_session()

    def _setup_session(self) -> requests.Session:
        """Setup session with retries"""
        session = requests.Session()
        retry_strategy = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504]
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json"
        })
        return session

    def search_by_doi(self, doi: str) -> Optional[PDFSourceResult]:
        """Search DOAJ by DOI"""
        if not doi:
            return None

        try:
            self.rate_limiter.wait()

            # Clean DOI
            doi = doi.strip().lower()
            if not doi.startswith('10.'):
                return None

            # DOAJ API search
            url = f"{self.api_base}search/articles/doi:{doi}"
            params = {}

            if self.api_key:
                params['api_key'] = self.api_key

            logger.debug(f"DOAJ search by DOI: {doi}")
            response = self.session.get(url, params=params, timeout=30)

            if response.status_code == 429:
                self.rate_limiter.record_error()
                logger.warning("DOAJ rate limit hit")
                return None

            if response.status_code != 200:
                return None

            self.rate_limiter.record_success()
            data = response.json()

            # Parse results
            results = data.get('results', [])
            if results:
                article = results[0]
                pdf_url = article.get('bibliographic', {}).get('fulltext_url')

                if pdf_url:
                    return PDFSourceResult(
                        url=pdf_url,
                        source='doaj',
                        repository='DOAJ',
                        license=article.get('bibliographic', {}).get('license'),
                        confidence=0.9
                    )

        except requests.exceptions.RequestException as e:
            logger.error(f"DOAJ request error: {e}")
            self.rate_limiter.record_error()
        except Exception as e:
            logger.error(f"DOAJ processing error: {e}")

        return None

    def search_by_metadata(self, title: str, authors: List[str], year: Optional[str] = None) -> List[PDFSourceResult]:
        """Search DOAJ by article metadata"""
        if not title or not authors:
            return []

        try:
            self.rate_limiter.wait()

            # Build query
            query_parts = [f'title:"{title}"']
            for author in authors[:3]:  # Limit authors to avoid overly specific query
                query_parts.append(f'author:"{author}"')
            if year:
                query_parts.append(f'year:{year}')

            query = " AND ".join(query_parts)

            url = f"{self.api_base}search/articles"
            params = {
                'q': query,
                'limit': 5
            }

            if self.api_key:
                params['api_key'] = self.api_key

            logger.debug(f"DOAJ metadata search: {query}")
            response = self.session.get(url, params=params, timeout=30)

            if response.status_code != 200:
                return []

            data = response.json()
            results = data.get('results', [])

            pdf_results = []
            for article in results:
                pdf_url = article.get('bibliographic', {}).get('fulltext_url')
                if pdf_url:
                    pdf_results.append(PDFSourceResult(
                        url=pdf_url,
                        source='doaj',
                        repository='DOAJ',
                        license=article.get('bibliographic', {}).get('license'),
                        confidence=0.8
                    ))

            return pdf_results

        except Exception as e:
            logger.error(f"DOAJ metadata search error: {e}")
            return []

    def search_article(self, identifier: str) -> Optional[PDFSourceResult]:
        """Unified search method for compatibility with OA classifier"""
        # Handle Literature objects
        if hasattr(identifier, 'doi') and identifier.doi:
            return self.search_by_doi(identifier.doi.strip())
        elif hasattr(identifier, 'title') and identifier.title:
            return self.search_by_metadata(identifier.title.strip(), [])
        # Handle string identifiers
        if isinstance(identifier, str):
            identifier = identifier.strip()
            # Try DOI first
            if identifier and (identifier.startswith('10.') or '/' in identifier):
                return self.search_by_doi(identifier)
            # Try metadata search with title (authors is optional, so we can skip it)
            results = self.search_by_metadata(identifier, [])
            return results[0] if results else None
        return None

    def search_pdf(self, literature: 'Literature') -> List[Dict[str, Any]]:
        """Search for PDF by literature object"""
        results = []

        # Try DOI search
        if literature.doi:
            result = self.search_by_doi(literature.doi)
            if result:
                results.append({
                    'pdf_url': result.url,
                    'license': result.license,
                    'source': result.source
                })

        # Try metadata search
        if not results:
            metadata_results = self.search_by_metadata(literature.title, literature.authors)
            for result in metadata_results:
                results.append({
                    'pdf_url': result.url,
                    'license': result.license,
                    'source': result.source
                })

        return results


class EuropePMCAPI:
    """Europe PMC API integration for open access articles"""

    def __init__(self, rate_limit: float = 3.0):
        self.api_base = "https://www.ebi.ac.uk/europepmc/webservices/rest/"
        self.rate_limiter = EnhancedRateLimiter(rate_limit)
        self.session = self._setup_session()

    def _setup_session(self) -> requests.Session:
        """Setup session with retries"""
        session = requests.Session()
        retry_strategy = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504]
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json"
        })
        return session

    @staticmethod
    def _pick_best_fulltext_url(article: dict) -> Optional[str]:
        """
        从 fullTextUrlList 中选出最佳可直接下载的 PDF URL。

        Europe PMC API 返回的 fullTextUrl[].url 是完整 URL（不需要拼前缀）。

        过滤规则：
          - 跳过 `?pdf=render` — 这是 HTML 播放器页面，向其发送 Range 请求会触发
            RemoteDisconnected，并非真实 PDF 二进制文件
          - 跳过 availabilityCode != 'OA' 的条目（需订阅）
        优先级：
          真实 PDF 链接 > 其他明确标注为 PDF 的 OA 链接

        注意：
          - Europe PMC 的 HTML 文章页（如 `/articles/PMCxxxxxx`）不是 PDF 下载链接
          - 当只有 HTML 页面而没有可靠 PDF 链接时，返回 None，让调用方回退到其他来源
        """
        entries = (
            article.get('fullTextUrlList', {})
                   .get('fullTextUrl', [])
        )
        if not entries:
            return None

        def is_usable(e: dict) -> bool:
            url = e.get('url', '')
            if not url:
                return False
            # 过滤 HTML 播放器：?pdf=render 不是真实 PDF
            if '?pdf=render' in url:
                return False
            # 过滤需要订阅的条目
            if e.get('availabilityCode') not in ('OA', 'F'):
                return False
            return True

        usable = [e for e in entries if is_usable(e)]
        if not usable:
            return None

        pdf_entries = [
            e for e in usable
            if e.get('documentStyle') == 'pdf' or e.get('url', '').lower().endswith('.pdf')
        ]

        for candidate_list in (pdf_entries,):
            # Europe PMC 自身站点优先
            for e in candidate_list:
                url = e.get('url', '')
                if url and 'europepmc.org' in url:
                    return url
            # 其次取列表第一条有效 URL
            for e in candidate_list:
                url = e.get('url', '')
                if url:
                    return url

        return None

    def search_by_doi(self, doi: str) -> Optional[PDFSourceResult]:
        """Search Europe PMC by DOI"""
        if not doi:
            return None

        try:
            self.rate_limiter.wait()

            doi = doi.strip()
            url = f"{self.api_base}search"
            params = {
                'query': f'DOI:"{doi}"',
                'format': 'json',
                'resultType': 'core'
            }

            logger.debug(f"Europe PMC search by DOI: {doi}")
            response = self.session.get(url, params=params, timeout=30)

            if response.status_code != 200:
                return None

            data = response.json()
            result_list = data.get('resultList', {}).get('result', [])

            if result_list:
                article = result_list[0]
                if article.get('isOpenAccess') == 'Y':
                    best_url = self._pick_best_fulltext_url(article)
                    if best_url:
                        return PDFSourceResult(
                            url=best_url,
                            source='europmc',
                            repository='Europe PMC',
                            license=article.get('license'),
                            confidence=0.95
                        )

        except Exception as e:
            logger.error(f"Europe PMC search error: {e}")

        return None

    def search_by_pmid(self, pmid: str) -> Optional[PDFSourceResult]:
        """Search Europe PMC by PMID"""
        if not pmid:
            return None

        try:
            self.rate_limiter.wait()

            url = f"{self.api_base}search"
            params = {
                'query': f'EXT_ID:{pmid}',
                'format': 'json',
                'resultType': 'core'
            }

            logger.debug(f"Europe PMC search by PMID: {pmid}")
            response = self.session.get(url, params=params, timeout=30)

            if response.status_code != 200:
                return None

            data = response.json()
            result_list = data.get('resultList', {}).get('result', [])

            if result_list:
                article = result_list[0]
                if article.get('isOpenAccess') == 'Y':
                    best_url = self._pick_best_fulltext_url(article)
                    if best_url:
                        return PDFSourceResult(
                            url=best_url,
                            source='europmc',
                            repository='Europe PMC',
                            license=article.get('license'),
                            confidence=0.95
                        )

        except Exception as e:
            logger.error(f"Europe PMC PMID search error: {e}")

        return None

    def search_article(self, identifier: str) -> Optional[PDFSourceResult]:
        """Unified search method for compatibility with OA classifier"""
        # Handle Literature objects
        if hasattr(identifier, 'pmid') and identifier.pmid:
            return self.search_by_pmid(identifier.pmid.strip())
        elif hasattr(identifier, 'doi') and identifier.doi:
            return self.search_by_doi(identifier.doi.strip())
        # Handle string identifiers
        if isinstance(identifier, str):
            identifier = identifier.strip()
            # Try DOI first
            if identifier and (identifier.startswith('10.') or '/' in identifier):
                return self.search_by_doi(identifier)
            # Try PMID
            if identifier and identifier.isdigit():
                return self.search_by_pmid(identifier)
        return None

    def search_pdf(self, literature: 'Literature') -> List[Dict[str, Any]]:
        """Search for PDF by literature object"""
        results = []

        # Try DOI search
        if literature.doi:
            result = self.search_by_doi(literature.doi)
            if result:
                results.append({
                    'pdf_url': result.url,
                    'license': result.license,
                    'source': result.source
                })

        # Try PMID search
        if not results and literature.pmid:
            result = self.search_by_pmid(literature.pmid)
            if result:
                results.append({
                    'pdf_url': result.url,
                    'license': result.license,
                    'source': result.source
                })

        return results


class BASEAPI:
    """Bielefeld Academic Search Engine API integration"""

    def __init__(self, api_key: Optional[str] = None, rate_limit: float = 4.0):
        self.api_base = "https://api.base-search.net/cgi-bin/BaseScript"
        self.api_key = api_key or os.environ.get("BASE_API_KEY")
        self.rate_limiter = EnhancedRateLimiter(rate_limit)
        self.session = self._setup_session()
        self._is_healthy = None  # API健康状态缓存
        self._last_health_check = 0  # 上次健康检查时间

    def search_article(self, identifier: str) -> Optional[PDFSourceResult]:
        """Unified search method for compatibility with OA classifier"""
        # Try DOI first
        if identifier and (identifier.startswith('10.') or '/' in identifier):
            return self.search_by_doi(identifier.strip())
        # Try metadata search with title (authors is optional, so we can skip it)
        results = self.search_by_metadata(identifier.strip(), [])
        return results[0] if results else None

    def search_pdf(self, literature: 'Literature') -> List[Dict[str, Any]]:
        """Search for PDF by literature object"""
        results = []

        # Try DOI search
        if literature.doi:
            result = self.search_by_doi(literature.doi)
            if result:
                results.append({
                    'pdf_url': result.url,
                    'license': result.license,
                    'source': result.source
                })

        return results

    def _is_api_healthy(self) -> bool:
        """Check if BASE API is healthy"""
        import time
        current_time = time.time()

        # 如果全局禁用，直接返回False
        if DISABLE_BASE_API:
            return False

        # 缓存健康状态
        if self._is_healthy is not None and (current_time - self._last_health_check) < BASE_API_HEALTH_CHECK_INTERVAL:
            return self._is_healthy

        # 如果最近有失败记录，快速返回False
        if self._is_healthy is False and (current_time - self._last_health_check) < 300:
            # 5分钟内如果有失败，认为API仍然不健康
            return False

        try:
            # 快速健康检查 - 使用更短的超时
            test_url = self.api_base
            test_params = {
                'func': 'Search',
                'query': 'test',
                'format': 'json',
                'hits': 1
            }
            response = self.session.get(test_url, params=test_params, timeout=(BASE_API_TIMEOUT, BASE_API_TIMEOUT + 2))
            self._is_healthy = response.status_code == 200
            if self._is_healthy:
                logger.debug("BASE API health check passed")
        except Exception as e:
            logger.debug(f"BASE API health check failed: {e}")
            self._is_healthy = False

        self._last_health_check = current_time
        return self._is_healthy

    def _setup_session(self) -> requests.Session:
        """Setup session with retries"""
        session = requests.Session()
        retry_strategy = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504]
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def search_by_doi(self, doi: str) -> Optional[PDFSourceResult]:
        """Search BASE by DOI"""
        if not doi:
            return None

        # 快速检查：如果API被全局禁用，直接返回None
        if os.environ.get("DISABLE_BASE_API", "false").lower() == "true":
            logger.debug(f"BASE API is globally disabled, skipping search for DOI {doi}")
            return None

        # 检查API健康状态
        if not self._is_api_healthy():
            logger.debug(f"BASE API is unhealthy, skipping search for DOI {doi}")
            return None

        try:
            self.rate_limiter.wait()

            doi = doi.strip()
            url = self.api_base
            params = {
                'func': 'Search',
                'query': f'doi:"{doi}"',
                'format': 'json',
                'hits': 5
            }

            if self.api_key:
                params['api_key'] = self.api_key

            logger.debug(f"BASE search by DOI: {doi}")
            # 减少超时时间，增加连接超时和读取超时的区分
            response = self.session.get(url, params=params, timeout=(5, 15))

            if response.status_code != 200:
                logger.warning(f"BASE API returned status code {response.status_code}")
                # 如果API返回错误，标记为不健康
                self._is_healthy = False
                return None

            data = response.json()
            results = data.get('hits', [])

            for result in results:
                if result.get('download_url'):
                    return PDFSourceResult(
                        url=result['download_url'],
                        source='base',
                        repository=result.get('institution'),
                        license=result.get('license'),
                        confidence=0.8
                    )

        except requests.exceptions.Timeout as e:
            logger.warning(f"BASE search timeout for DOI {doi}: {e}")
            # 超时标记为不健康
            self._is_healthy = False
            # 超时不是致命错误，继续尝试其他来源
        except requests.exceptions.ConnectionError as e:
            logger.warning(f"BASE connection error for DOI {doi}: {e}")
            # 连接错误，标记为不健康
            self._is_healthy = False
            # 连接错误，可能是网络问题或API服务不可用
        except json.JSONDecodeError as e:
            logger.error(f"BASE JSON decode error for DOI {doi}: {e}")
        except Exception as e:
            logger.error(f"BASE search error for DOI {doi}: {e}")

        return None

    def search_by_metadata(self, title: str, authors: List[str]) -> List[PDFSourceResult]:
        """Search BASE by article metadata"""
        if not title:
            return []

        try:
            self.rate_limiter.wait()

            # Build query
            query_parts = [f'"{title}"']
            for author in authors[:2]:  # Limit authors to avoid overly specific query
                query_parts.append(f'author:"{author}"')

            query = " AND ".join(query_parts)

            url = self.api_base
            params = {
                'func': 'Search',
                'query': query,
                'format': 'json',
                'hits': 5
            }

            if self.api_key:
                params['api_key'] = self.api_key

            logger.debug(f"BASE metadata search: {query}")
            response = self.session.get(url, params=params, timeout=(5, 15))

            if response.status_code != 200:
                return []

            data = response.json()
            results = data.get('hits', [])

            pdf_results = []
            for result in results:
                if result.get('download_url'):
                    pdf_results.append(PDFSourceResult(
                        url=result['download_url'],
                        source='base',
                        repository=result.get('institution'),
                        license=result.get('license'),
                        confidence=0.7
                    ))

            return pdf_results

        except Exception as e:
            logger.error(f"BASE metadata search error: {e}")
            return []

    def search(self, title: str, authors: List[str]) -> List[PDFSourceResult]:
        """Search BASE by article metadata"""
        # Try DOI search first if title looks like DOI
        if title and (title.startswith('10.') or '/' in title):
            result = self.search_by_doi(title)
            if result:
                return [result]
            return []

        # Try metadata search
        return self.search_by_metadata(title, authors)

    def search_pdf(self, literature: 'Literature') -> List[Dict[str, Any]]:
        """Search for PDF by literature object"""
        results = []

        # Try DOI search
        if literature.doi:
            result = self.search_by_doi(literature.doi)
            if result:
                results.append({
                    'pdf_url': result.url,
                    'license': result.license,
                    'source': result.source
                })

        # Try metadata search
        if not results:
            metadata_results = self.search_by_metadata(literature.title, literature.authors)
            for result in metadata_results:
                results.append({
                    'pdf_url': result.url,
                    'license': result.license,
                    'source': result.source
                })

        return results


# Export instances for easy use
doaj_api = DOAJAPI()
europmc_api = EuropePMCAPI()
base_api = BASEAPI()

if __name__ == "__main__":
    # Test the APIs
    test_doi = "10.1371/journal.pone.0241234"  # Example open access DOI

    print("Testing DOAJ API...")
    result = doaj_api.search_by_doi(test_doi)
    if result:
        print(f"Found PDF: {result.url}")
    else:
        print("No result from DOAJ")

    print("\nTesting Europe PMC API...")
    result = europmc_api.search_by_doi(test_doi)
    if result:
        print(f"Found PDF: {result.url}")
    else:
        print("No result from Europe PMC")

    print("\nTesting BASE API...")
    result = base_api.search_by_doi(test_doi)
    if result:
        print(f"Found PDF: {result.url}")
    else:
        print("No result from BASE")