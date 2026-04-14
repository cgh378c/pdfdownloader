#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
健壮版统一PDF下载器

这个类整合了所有PDF下载和文献检索功能：
1. 用户输入意图，利用LLM生成检索句进行检索与下载
2. 用户输入pmid、semantic Scholar id、DOI进行直接检索与下载
3. 将文献分为OA和非OA
"""

import os
import sys
import time
from time import sleep
from typing import Dict, List, Optional, Any
from dataclasses import dataclass
import logging
import requests
import re
import json
import importlib.util
import threading
from collections import deque

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

# 导入RateLimiter类
try:
    from pdfdownloaderbase import RateLimiter, AdaptiveRateLimiter
    logging.info("成功导入pdfdownloaderbase.RateLimiter和AdaptiveRateLimiter")
except ImportError as e:
    logging.warning(f"无法导入pdfdownloaderbase.RateLimiter: {e}")
    # 如果导入失败，定义一个简单的RateLimiter和AdaptiveRateLimiter
    class RateLimiter:
        def __init__(self, rate_limit: float = 1.0):
            self.rate_limit = rate_limit
            self._last_request_time = 0

        def wait(self):
            current_time = time.time()
            time_diff = current_time - self._last_request_time
            if time_diff < self.rate_limit:
                sleep(self.rate_limit - time_diff)
            self._last_request_time = time.time()

    class AdaptiveRateLimiter(RateLimiter):
        def __init__(self, rate_limit: float = 1.0):
            super().__init__(rate_limit)
            self.original_rate_limit = rate_limit
            self.error_count = 0
            self.request_count = 0
            self.error_rate_threshold = 0.3

        def wait(self):
            if self.request_count > 10:
                current_error_rate = self.error_count / self.request_count
                if current_error_rate > self.error_rate_threshold:
                    self.rate_limit = min(self.original_rate_limit * 1.5, 10.0)
            super().wait()
            self.request_count += 1

        def report_error(self):
            self.error_count += 1

        def report_success(self):
            pass
    logging.info("使用内置的RateLimiter和AdaptiveRateLimiter实现")

@dataclass
class Literature:
    """统一的文献数据结构"""
    title: str
    authors: List[str]
    abstract: str
    publication_date: str
    journal: str
    doi: Optional[str] = None
    pmid: Optional[str] = None
    semantic_scholar_id: Optional[str] = None
    url: Optional[str] = None
    keywords: Optional[List[str]] = None
    citation_count: Optional[int] = None
    source: Optional[str] = None
    source_engine: Optional[str] = None
    pdf_url: Optional[str] = None
    open_access_pdf_url: Optional[str] = None
    pdf_downloaded: bool = False
    pdf_path: Optional[str] = None
    is_open_access: bool = False
    oa_status: str = "unknown"
    oa_sources: Optional[List[str]] = None

    def to_dict(self) -> Dict:
        """转换为字典格式"""
        return {
            "title": self.title,
            "authors": self.authors,
            "abstract": self.abstract,
            "publication_date": self.publication_date,
            "journal": self.journal,
            "doi": self.doi,
            "pmid": self.pmid,
            "semantic_scholar_id": self.semantic_scholar_id,
            "url": self.url,
            "keywords": self.keywords,
            "citation_count": self.citation_count,
            "source": self.source,
            "source_engine": self.source_engine,
            "pdf_url": self.pdf_url,
            "open_access_pdf_url": self.open_access_pdf_url,
            "pdf_downloaded": self.pdf_downloaded,
            "pdf_path": self.pdf_path,
            "is_open_access": self.is_open_access,
            "oa_status": self.oa_status,
            "oa_sources": self.oa_sources
        }


class ImprovedNetworkQualityMonitor:
    """改进的网络质量监控器，用于智能动态调整下载策略"""

    def __init__(self, history_size=50):
        self.response_times = deque(maxlen=history_size)
        self.error_count = 0
        self.total_requests = 0
        self.success_streak = 0  # 连续成功次数
        self.quality_history = deque(maxlen=10)  # 质量历史
        self.quality_threshold = 0.7

    def record_request(self, response_time, success=True):
        """记录请求信息，带智能分析"""
        self.response_times.append(response_time)
        self.total_requests += 1

        if success:
            self.success_streak += 1
            self.error_count = max(0, self.error_count - 1)
        else:
            self.success_streak = 0
            self.error_count += 1

    def get_network_quality(self):
        """改进的网络质量评估，考虑历史趋势"""
        if not self.response_times:
            return 'medium'

        # 计算加权平均响应时间 (最近的数据权重更高)
        weights = [0.9 ** i for i in range(len(self.response_times))]
        weighted_avg = sum(rt * w for rt, w in zip(self.response_times, weights)) / sum(weights)

        # 考虑连续成功次数
        error_rate = self.error_count / max(self.total_requests, 1)

        # 智能评估
        if weighted_avg < 3 and error_rate < 0.2 and self.success_streak >= 3:
            quality = 'high'
        elif weighted_avg < 6 and error_rate < 0.4:
            quality = 'medium'
        else:
            # 如果是连续失败，但之前是高质量，可能是临时波动
            if self.quality_history and self.quality_history[-1] == 'high' and error_rate < 0.6:
                quality = 'medium'  # 降级但不降到最低
            else:
                quality = 'low'

        self.quality_history.append(quality)
        return quality

    def get_avg_response_time(self):
        """获取平均响应时间"""
        if not self.response_times:
            return 0
        return sum(self.response_times) / len(self.response_times)

    def should_retry_with_larger_timeout(self):
        """判断是否应该使用更大的超时重试"""
        if len(self.response_times) < 3:
            return True

        # 如果最近有成功记录，说明网络还可以
        recent_success = sum(1 for rt in list(self.response_times)[-3:] if rt < 10)
        return recent_success >= 2


class SmartTimeoutCalculator:
    """智能超时计算器，考虑服务器性能"""

    def __init__(self):
        self.base_timeouts = {'high': 45, 'medium': 90, 'low': 180}
        self.size_factors = {'high': 1.0, 'medium': 1.5, 'low': 2.0}
        self.min_timeout = 30
        self.max_timeout = 600

        # 服务器响应历史
        self.server_response_times = {}
        self.server_success_rates = {}

    def calculate(self, file_size_mb, network_quality, server_url=None):
        """智能计算超时时间，考虑服务器性能"""
        # 基础超时
        base = self.base_timeouts.get(network_quality, 90)
        factor = self.size_factors.get(network_quality, 1.5)

        # 文件大小调整
        size_adjustment = file_size_mb * factor

        # 服务器性能调整
        server_adjustment = 0
        if server_url:
            server_key = self._extract_domain(server_url)
            if server_key in self.server_response_times:
                avg_response = self.server_response_times[server_key]
                if avg_response > 10:  # 慢服务器
                    server_adjustment = 30  # 额外30秒
                elif avg_response < 3:  # 快服务器
                    server_adjustment = -15  # 减少15秒

        # 动态超时
        dynamic_timeout = base + size_adjustment + server_adjustment

        # 限制范围
        return max(self.min_timeout, min(dynamic_timeout, self.max_timeout))

    def record_server_performance(self, server_url, response_time, success):
        """记录服务器性能"""
        if not server_url:
            return

        server_key = self._extract_domain(server_url)

        # 初始化服务器记录
        if server_key not in self.server_response_times:
            self.server_response_times[server_key] = []
            self.server_success_rates[server_key] = []

        # 记录响应时间 (保留最近20次)
        self.server_response_times[server_key].append(response_time)
        if len(self.server_response_times[server_key]) > 20:
            self.server_response_times[server_key].pop(0)

        # 记录成功率
        self.server_success_rates[server_key].append(1 if success else 0)
        if len(self.server_success_rates[server_key]) > 20:
            self.server_success_rates[server_key].pop(0)

    def _extract_domain(self, url):
        """提取域名"""
        from urllib.parse import urlparse
        try:
            parsed = urlparse(url)
            domain = parsed.netloc.lower()
            if domain.startswith('www.'):
                domain = domain[4:]
            return domain
        except:
            return url


class RobustUnifiedPDFDownloader:
    """
    健壮版统一PDF下载器

    功能：
    1. 意图搜索：用户输入意图，LLM生成检索句，自动搜索和下载
    2. ID检索：通过PMID、Semantic Scholar ID、DOI直接检索和下载
    3. OA分类：自动识别文献的开放获取状态
    """

    def __init__(self, config: Dict = None):
        """
        初始化下载器

        Args:
            config: 配置字典，包含：
                - ncbi_api_key: PubMed API密钥
                - semantic_scholar_api_key: Semantic Scholar API密钥
                - pdf_download_dir: PDF下载目录
                - rate_limit: 请求频率限制（秒）
                - base_timeout: 基础超时时间（秒），默认120
                - max_retries: 最大重试次数，默认3
                - size_factor: 文件大小因子，默认2.0
                - network_check_enabled: 是否启用网络检测，默认True
        """
        self.config = config or {}

        # 初始化网络监控和超时计算器
        self.network_monitor = ImprovedNetworkQualityMonitor()
        self.timeout_calculator = SmartTimeoutCalculator()

        # 初始化搜索组件
        self._init_search_components()

        # 初始化PDF下载组件
        self._init_pdf_components()

        # 初始化成功率统计器
        self._init_success_tracker()

        # 初始化替代PDF源搜索器
        self._init_alternative_sources()

        # 优化连接池
        self._optimize_connection_pool()

        logging.info("健壮版统一PDF下载器初始化完成")

    def _optimize_connection_pool(self):
        """优化连接池设置"""

        # 增加连接池大小
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=20,      # 连接池大小
            pool_maxsize=20,          # 最大连接数
            max_retries=3,            # 最大重试次数
            pool_block=False          # 不阻塞等待连接
        )

        # 设置超时参数
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

        # 调整TCP参数
        import socket
        socket.setdefaulttimeout(300)  # 全局超时5分钟

    def _get_adaptive_timeout(self, file_size_mb=0):
        """获取自适应超时时间"""
        network_quality = self.network_monitor.get_network_quality()
        return self.timeout_calculator.calculate(file_size_mb, network_quality)

    def _init_search_components(self):
        """初始化搜索相关组件"""
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

        # 导入必要的搜索功能
        from pdfdownloaderbase import (
            PubMedSearcher,
            SemanticScholarSearcher,
            LiteratureSearchGenerator
        )

        self.pubmed_searcher = PubMedSearcher(
            api_key=self.config.get("ncbi_api_key")
        )
        self.semantic_scholar_searcher = SemanticScholarSearcher(
            api_key=self.config.get("semantic_scholar_api_key")
        )
        self.query_generator = LiteratureSearchGenerator()

    def _init_pdf_components(self):
        """初始化PDF下载相关组件"""
        download_dir = self.config.get("pdf_download_dir", "pdf_downloads")
        if not os.path.exists(download_dir):
            os.makedirs(download_dir)

        # 初始化PDF下载所需的基本组件
        self.download_dir = download_dir
        self.session = requests.Session()
        self._setup_session_headers()

        # 记录会话刷新时间
        self._last_session_refresh = time.time()
        self._max_session_age = 300  # 5分钟

        # 加载PDF下载方法
        self._init_pdf_methods()

    def _setup_session_headers(self):
        """设置session头信息"""
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Accept': 'application/pdf,application/json,*/*',
            'Accept-Language': 'en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
        })

    def _refresh_session_if_needed(self):
        """定期刷新HTTP会话以避免连接问题"""
        if time.time() - self._last_session_refresh > self._max_session_age:
            try:
                self.session.close()
            except:
                pass
            self.session = requests.Session()
            self._setup_session_headers()
            self._last_session_refresh = time.time()
            logging.info("HTTP会话已刷新")

    def _init_success_tracker(self):
        """初始化成功率统计器"""
        try:
            # 动态导入SuccessRateTracker
            spec = importlib.util.spec_from_file_location("pdf_success_optimizer",
                                                         os.path.join(os.path.dirname(__file__),
                                                                      "..", "pdf_success_optimizer.py"))
            pdf_success_optimizer = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(pdf_success_optimizer)
            self.SuccessRateTracker = pdf_success_optimizer.SuccessRateTracker

            cache_file = os.path.join(self.download_dir, "success_rate_cache.json")
            self.success_tracker = self.SuccessRateTracker(cache_file)
            logging.info("成功率统计器初始化完成")
        except Exception as e:
            logging.error(f"Failed to initialize success tracker: {e}")
            self.success_tracker = None

        # 初始化下载统计追踪器
        self._init_download_statistics()

        # 初始化替代PDF源搜索器
        self._init_alternative_sources()

    def _init_alternative_sources(self):
        """初始化替代PDF源搜索器"""
        def safe_init_api(api_class, name):
            """安全地初始化API，提供详细错误信息"""
            try:
                api = api_class()
                logging.info(f"{name} API初始化成功")
                return api
            except Exception as e:
                logging.warning(f"{name} API初始化失败: {e}")
                return None

        try:
            # 动态导入Alternative PDF Sources模块
            spec = importlib.util.spec_from_file_location("alternative_pdf_sources",
                                                         os.path.join(os.path.dirname(__file__),
                                                                      "..", "alternative_pdf_sources.py"))
            if spec and spec.loader:
                alternative_pdf_sources = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(alternative_pdf_sources)

                # 安全地初始化各个API
                self.doaj_api = safe_init_api(alternative_pdf_sources.DOAJAPI, "DOAJ")
                self.europe_pmc_api = safe_init_api(alternative_pdf_sources.EuropePMCAPI, "Europe PMC")

                # BASE API is disabled by default, can be enabled via environment variable
                self.base_api = None
                if os.environ.get("ENABLE_BASE_API", "false").lower() == "true":
                    self.base_api = safe_init_api(alternative_pdf_sources.BASEAPI, "BASE")

                # 检查是否有任何API初始化成功
                if self.doaj_api or self.europe_pmc_api or self.base_api:
                    logging.info("替代PDF源搜索器初始化完成（部分API可用）")
                else:
                    logging.warning("替代PDF源搜索器初始化失败：所有API均不可用")

            else:
                logging.error("无法加载alternative_pdf_sources模块")
                self.doaj_api = None
                self.europe_pmc_api = None
                self.base_api = None

        except Exception as e:
            logging.error(f"替代PDF源初始化严重错误: {e}")
            import traceback
            logging.error(traceback.format_exc())
            self.doaj_api = None
            self.europe_pmc_api = None
            self.base_api = None

    def _init_pdf_methods(self):
        """初始化PDF下载方法，从原PDFDownloader复制关键逻辑"""
        # 缓存管理
        self.cache_file = os.path.join(self.download_dir, "pdf_url_cache.json")
        self._url_cache = {}
        self._load_cache()

        # 跟踪失败的网站的集合（修复：在此处初始化）
        self._failed_sites = set()

        # 优化速率限制配置
        self.rate_limit = self._get_optimal_rate_limit()
        self.rate_limiter = AdaptiveRateLimiter(self.rate_limit)
        logging.info(f"速率限制器配置: {self.rate_limit} 秒/请求 (自适应)")

    def _load_cache(self):
        """加载PDF URL缓存"""
        if os.path.exists(self.cache_file):
            try:
                with open(self.cache_file, 'r', encoding='utf-8') as f:
                    self._url_cache = json.load(f)
            except:
                self._url_cache = {}

    def _save_cache(self):
        """保存PDF URL缓存"""
        try:
            with open(self.cache_file, 'w', encoding='utf-8') as f:
                json.dump(self._url_cache, f, ensure_ascii=False, indent=2)
        except:
            pass

    def _get_optimal_rate_limit(self) -> float:
        """根据API密钥配置获取最优的速率限制"""
        # 如果提供了PubMed API key，可以使用更快的频率
        if self.config.get("ncbi_api_key"):
            return 1.0  # PubMed有API key时：每秒1个请求（更保守）
        # 如果没有API key，使用保守的频率
        return 3.0  # 默认保守频率（从2.0增加到3.0）

    def _rate_limit_wait(self):
        """使用RateLimiter进行频率控制"""
        before_time = time.time()
        self.rate_limiter.wait()
        after_time = time.time()
        wait_time = after_time - before_time
        if wait_time > 0.1:  # 只记录有实际等待的情况
            logging.debug(f"速率限制等待: {wait_time:.3f} 秒")

    def classify_oa_status(self, literature: Literature, check_unpaywall: bool = True) -> str:
        """
        分类文献的OA状态（从原PDFDownloader复制）

        Args:
            literature: 文献对象
            check_unpaywall: 是否通过Unpaywall API检查

        Returns:
            "open_access" - 开放获取文献
            "paywalled" - 付费墙文献
            "unknown" - 未知状态
        """
        oa_sources = []

        # 方法1：检查Semantic Scholar的开放获取信息
        if literature.open_access_pdf_url:
            literature.is_open_access = True
            literature.oa_status = "open_access"
            oa_sources.append("semantic_scholar")
            literature.oa_sources = oa_sources
            return "open_access"

        # 方法2：检查PubMed Central免费全文
        if literature.pmid and literature.source == "PubMed":
            try:
                self._rate_limit_wait()
                pmc_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{literature.pmid}/"
                response = self.session.head(pmc_url, timeout=15, allow_redirects=True)
                if response.status_code == 200 and 'pmc/articles' in response.url:
                    literature.is_open_access = True
                    literature.oa_status = "open_access"
                    oa_sources.append("pubmed_central")
                    literature.oa_sources = oa_sources
                    return "open_access"
            except:
                pass

        # 方法3：通过Unpaywall API检查
        if check_unpaywall and literature.doi:
            try:
                self._rate_limit_wait()
                unpaywall_url = f"https://api.unpaywall.org/v2/{literature.doi}"
                headers = {
                    "User-Agent": "Academic-Paper-Downloader/1.0 (mailto:your@email.com)"
                }
                response = self.session.get(unpaywall_url, headers=headers, timeout=30)
                if response.status_code == 200:
                    data = response.json()
                    if data.get('is_oa') and data.get('best_oa_location'):
                        oa_location = data['best_oa_location']
                        if oa_location.get('url'):
                            literature.is_open_access = True
                            literature.oa_status = "open_access"
                            oa_sources.append("unpaywall")
                            literature.open_access_pdf_url = oa_location['url']
                            literature.oa_sources = oa_sources
                            return "open_access"
            except:
                pass

        # 方法4：标记为付费墙或未知
        if literature.url:
            # 检查是否为常见的付费墙网站
            paywall_sites = ['sciencedirect.com', 'nature.com', 'cell.com', 'science.org']
            url_lower = literature.url.lower()
            if any(site in url_lower for site in paywall_sites):
                literature.oa_status = "paywalled"
            else:
                literature.oa_status = "unknown"
        else:
            literature.oa_status = "unknown"

        literature.oa_sources = oa_sources
        return literature.oa_status

    def search_by_intent(self, intent: str, context: Dict = None, max_results: int = 50) -> Dict:
        """
        根据用户意图搜索文献（使用LLM生成检索句）

        Args:
            intent: 用户检索意图描述
            context: 额外的上下文信息
            max_results: 每个平台的最大返回结果数

        Returns:
            包含PubMed和Semantic Scholar检索结果的字典
        """
        logging.info(f"开始意图搜索: {intent}")

        # 生成检索句
        self.query_generator.last_intent = intent
        queries = self.query_generator.generate_both_queries(intent, context)

        results = {}

        # PubMed检索
        if queries[0]:
            try:
                self._rate_limit_wait()
                pubmed_results = self.pubmed_searcher.search(
                    queries[0],
                    max_results=max_results
                )
                results["pubmed"] = pubmed_results
                results["pubmed_query"] = queries[0]
                logging.info(f"PubMed搜索成功: {len(pubmed_results)}篇文献")
            except Exception as e:
                logging.error(f"PubMed搜索失败: {e}")
                results["pubmed"] = []
                results["pubmed_error"] = str(e)

        # Semantic Scholar检索
        if queries[1]:
            try:
                self._rate_limit_wait()
                ss_results = self.semantic_scholar_searcher.search(
                    queries[1],
                    max_results=max_results
                )
                results["semantic_scholar"] = ss_results
                results["semantic_scholar_query"] = queries[1]
                logging.info(f"Semantic Scholar搜索成功: {len(ss_results)}篇文献")
            except Exception as e:
                logging.error(f"Semantic Scholar搜索失败: {e}")
                results["semantic_scholar"] = []
                results["semantic_scholar_error"] = str(e)

        return results

    def search_by_id(self, identifier: str, id_type: str = "auto") -> Optional[Literature]:
        """
        通过标识符检索文献（PMID、DOI、Semantic Scholar ID）

        Args:
            identifier: PMID、Semantic Scholar ID或DOI
            id_type: "pmid"、"semantic_scholar"、"doi" 或 "auto" 自动检测

        Returns:
            Literature对象或None
        """
        logging.info(f"开始ID检索: {identifier} (类型: {id_type})")

        if not identifier or not identifier.strip():
            logging.warning("标识符为空")
            return None

        identifier = identifier.strip()

        # 自动检测ID类型
        if id_type == "auto":
            id_type = self._detect_id_type(identifier)

        try:
            self._rate_limit_wait()

            if id_type == "pmid":
                return self.pubmed_searcher.search_by_pmid(identifier)
            elif id_type == "semantic_scholar":
                return self.semantic_scholar_searcher.search_by_paper_id(identifier)
            elif id_type == "doi":
                return self._search_by_doi_simple(identifier)
            else:
                logging.error(f"不支持的ID类型: {id_type}")
                return None
        except Exception as e:
            logging.error(f"ID检索失败: {e}")
            return None

    def _search_by_doi_simple(self, doi: str) -> Optional[Literature]:
        """
        通过DOI检索文献（简化版）

        Args:
            doi: 文献DOI

        Returns:
            Literature对象或None
        """
        logging.info(f"通过DOI检索文献: {doi}")

        try:
            # 使用Semantic Scholar API搜索DOI
            self._rate_limit_wait()
            ss_results = self.semantic_scholar_searcher.search(f'"{doi}"', max_results=3)
            if ss_results:
                # 查找DOI匹配的文献
                for literature in ss_results:
                    if literature.doi and literature.doi.lower() == doi.lower():
                        return literature
            return None
        except Exception as e:
            logging.error(f"通过DOI检索文献失败: {e}")
            return None

    def download_pdf(self, literature: Literature, force: bool = False) -> bool:
        """
        下载文献PDF

        Args:
            literature: 文献对象
            force: 是否强制重新下载

        Returns:
            是否下载成功
        """
        logging.info(f"开始下载PDF: {literature.title[:50]}...")

        # Windows系统超时保护（使用多线程）
        # 设置120秒超时保护
        try:
            import threading
            result = [None]
            exception = [None]

            def download_thread():
                try:
                    # 调用原来的download_pdf逻辑，但使用attempt=0
                    result[0] = self._download_pdf_with_retry(literature, force, max_retries=3)
                except Exception as e:
                    exception[0] = e

            thread = threading.Thread(target=download_thread)
            thread.daemon = True
            thread.start()
            thread.join(timeout=120)  # 120秒超时

            if thread.is_alive():
                # 线程仍在运行，超时
                logging.warning(f"PDF下载超时，跳过: {literature.title[:50]}...")
                return False
            elif exception[0]:
                # 线程中发生异常
                logging.error(f"PDF下载错误: {exception[0]}")
                return False
            else:
                # 正常完成
                return result[0]

        except Exception as e:
            logging.error(f"超时保护机制错误: {e}")
            # 降级方案：直接调用内部方法
            return self._download_pdf_with_retry(literature, force, max_retries=3)

    def _download_pdf_with_retry(self, literature: Literature, force: bool, max_retries: int) -> bool:
        """带重试的PDF下载方法"""
        for attempt in range(max_retries):
            try:
                # 进行OA分类
                self.classify_oa_status(literature)

                # 策略1：使用现有OA链接
                if literature.is_open_access and literature.open_access_pdf_url:
                    start_time = time.time()
                    success = self._download_direct_pdf(literature.open_access_pdf_url, literature)
                    response_time = time.time() - start_time

                    # 记录成功率统计
                    if self.success_tracker:
                        strategy_name = "semantic_scholar_oa"
                        if literature.source == "PubMed":
                            strategy_name = "pubmed_central"
                        elif "unpaywall" in (literature.oa_sources or []):
                            strategy_name = "unpaywall"

                        self.success_tracker.record_attempt(
                            strategy=strategy_name,
                            success=success,
                            response_time=response_time,
                            journal=literature.journal
                        )

                    if success:
                        # 更新下载统计
                        self.update_download_stat('successful_downloads')
                        return True

                # 策略2：尝试替代PDF源
                alt_success = self._try_alternative_sources(literature)
                if alt_success:
                    return True

                # 策略3：非OA文献或所有策略都失败
                logging.warning(f"所有下载策略失败: {literature.title[:50]}...")
                if self.success_tracker:
                    self.success_tracker.record_attempt(
                        strategy="fallback_failed",
                        success=False,
                        response_time=0.0,
                        journal=literature.journal
                    )
                return False

            except Exception as e:
                error_str = str(e)
                logging.error(f"PDF下载出错 (尝试 {attempt + 1}/{max_retries}): {error_str}")

                # 检查是否是403错误
                if "403" in error_str:
                    if attempt < max_retries - 1:
                        wait_time = (2 ** attempt) * self.rate_limit
                        logging.warning(f"403错误，等待 {wait_time} 秒后重试...")
                        sleep(wait_time)
                        continue
                    else:
                        logging.error("403错误，达到最大重试次数")

                # 记录错误统计
                if self.success_tracker:
                    self.success_tracker.record_attempt(
                        strategy="error",
                        success=False,
                        response_time=0.0,
                        journal=literature.journal
                    )

                # 如果不是403错误，或者已经重试完毕，返回False
                if "403" not in error_str or attempt == max_retries - 1:
                    return False

        return False

    def _download_pdf_internal(self, literature: Literature, force: bool = False) -> bool:
        """内部PDF下载方法（无超时保护）"""
        logging.info(f"开始下载PDF: {literature.title[:50]}...")

        # 添加重试机制，特别是针对403错误
        max_retries = 3
        for attempt in range(max_retries):
            try:
                # 进行OA分类
                self.classify_oa_status(literature)

                # 策略1：使用现有OA链接
                if literature.is_open_access and literature.open_access_pdf_url:
                    start_time = time.time()
                    success = self._download_direct_pdf(literature.open_access_pdf_url, literature)
                    response_time = time.time() - start_time

                    # 记录成功率统计
                    if self.success_tracker:
                        strategy_name = "semantic_scholar_oa"
                        if literature.source == "PubMed":
                            strategy_name = "pubmed_central"
                        elif "unpaywall" in (literature.oa_sources or []):
                            strategy_name = "unpaywall"

                        self.success_tracker.record_attempt(
                            strategy=strategy_name,
                            success=success,
                            response_time=response_time,
                            journal=literature.journal
                        )

                    if success:
                        # 更新下载统计
                        self.update_download_stat('successful_downloads')
                        return True

                # 策略2：尝试替代PDF源
                alt_success = self._try_alternative_sources(literature)
                if alt_success:
                    return True

                # 策略3：非OA文献或所有策略都失败
                logging.warning(f"所有下载策略失败: {literature.title[:50]}...")
                if self.success_tracker:
                    self.success_tracker.record_attempt(
                        strategy="fallback_failed",
                        success=False,
                        response_time=0.0,
                        journal=literature.journal
                    )
                return False

            except Exception as e:
                error_str = str(e)
                logging.error(f"PDF下载出错 (尝试 {attempt + 1}/{max_retries}): {error_str}")

                # 检查是否是403错误
                if "403" in error_str:
                    if attempt < max_retries - 1:
                        wait_time = (2 ** attempt) * self.rate_limit
                        logging.warning(f"403错误，等待 {wait_time} 秒后重试...")
                        sleep(wait_time)
                        continue
                    else:
                        logging.error("403错误，达到最大重试次数")

                # 记录错误统计
                if self.success_tracker:
                    self.success_tracker.record_attempt(
                        strategy="error",
                        success=False,
                        response_time=0.0,
                        journal=literature.journal
                    )

                # 如果不是403错误，或者已经重试完毕，返回False
                if "403" not in error_str or attempt == max_retries - 1:
                    return False

        return False

    def _try_alternative_sources(self, literature: Literature) -> bool:
        """
        尝试使用替代PDF源下载

        Args:
            literature: 文献对象

        Returns:
            是否下载成功
        """
        alt_sources = []

        # 策略2a：DOAJ (Directory of Open Access Journals)
        if self.doaj_api and literature.doi:
            try:
                self._rate_limit_wait()
                doaj_result = self.doaj_api.search_article(literature.doi)
                if doaj_result:
                    alt_sources.append(("doaj", doaj_result))
            except Exception as e:
                logging.warning(f"DOAJ search failed: {e}")

        # 策略2b：Europe PMC - 修复参数错误
        if self.europe_pmc_api:
            try:
                self._rate_limit_wait()
                # 修复：移除by_doi参数，使用正确的调用方式
                pmc_result = self.europe_pmc_api.search_article(
                    literature.doi or literature.title
                    # 移除 by_doi=bool(literature.doi) 参数
                )
                if pmc_result:
                    alt_sources.append(("europmc", pmc_result))
            except Exception as e:
                logging.warning(f"Europe PMC search failed: {e}")

        # 策略2c：BASE (if enabled)
        if self.base_api and literature.title:
            try:
                self._rate_limit_wait()
                base_results = self.base_api.search_article(literature.title)
                if base_results:
                    alt_sources.append(("base", base_results[0]))  # Use first result
            except Exception as e:
                logging.warning(f"BASE search failed: {e}")

        # 按优先级尝试下载
        for source_name, pdf_url in alt_sources:
            try:
                start_time = time.time()
                success = self._download_direct_pdf(pdf_url, literature)
                response_time = time.time() - start_time

                if self.success_tracker:
                    self.success_tracker.record_attempt(
                        strategy=f"alt_{source_name}",
                        success=success,
                        response_time=response_time,
                        journal=literature.journal
                    )

                if success:
                    logging.info(f"通过{source_name}下载成功: {literature.title[:50]}...")
                    return True
            except Exception as e:
                logging.warning(f"通过{source_name}下载失败: {e}")

        return False

    def _get_site_specific_config(self, url: str) -> dict:
        """根据网站类型返回特定的配置"""
        # 严格限制的网站：快速失败，避免长时间重试
        strict_sites = [
            'cell.com',
            'cellpress.com',
            'science.sciencemag.org',
            'sciencemag.org',
            'jitc.bmj.com',
            'bmj.com',
            'europepmc.org',
            'mdpi.com',
            'mdpi.org',
            'aacrjournals.org',
            'cancerres.aacrjournals.org',
            'cancerimmunology.aacrjournals.org',
            'cancerdiscovery.aacrjournals.org',
            'aging-us.com',
            'aacr.org',
        ]

        # 需要中等限制的网站
        moderate_sites = [
            'nature.com',
            'science.org',
            'pnas.org',
        ]

        # 宽松的网站
        easy_sites = [
            'biomedcentral.com',
            'springer.com',
            'mdpi.com',
            'plos.org',
        ]

        url_lower = url.lower()

        for site in strict_sites:
            if site in url_lower:
                return {
                    'max_retries': 1,  # 只试1次
                    'rate_limit': 5.0,  # 5秒限速
                    'timeout': 20,  # 20秒超时
                    'skip_if_failed': True  # 失败则跳过
                }

        for site in moderate_sites:
            if site in url_lower:
                return {
                    'max_retries': 2,  # 试2次
                    'rate_limit': 3.0,  # 3秒限速
                    'timeout': 30,  # 30秒超时
                    'skip_if_failed': False
                }

        for site in easy_sites:
            if site in url_lower:
                return {
                    'max_retries': 3,  # 试3次
                    'rate_limit': 2.0,  # 2秒限速
                    'timeout': 30,  # 30秒超时
                    'skip_if_failed': False
                }

        # 默认配置
        return {
            'max_retries': self.config.get("max_retries", 3),
            'rate_limit': self.config.get("rate_limit", 2.0),
            'timeout': self.config.get("timeout", 30),
            'skip_if_failed': False
        }

    def _download_direct_pdf(self, pdf_url: str, literature: Literature) -> bool:
        """
        直接下载PDF文件（支持分块下载和动态超时）

        Args:
            pdf_url: PDF URL
            literature: 文献对象

        Returns:
            是否下载成功
        """
        # 获取网站特定的配置
        site_config = self._get_site_specific_config(pdf_url)

        # 对于严格限制的网站，快速检查是否值得尝试
        if site_config.get('skip_if_failed'):
            # 检查是否已经尝试过这个网站且失败
            site_key = self._extract_domain(pdf_url)
            if hasattr(self, '_failed_sites') and site_key in self._failed_sites:
                logging.warning(f"跳过已知失败的网站: {site_key}")
                return False

        max_retries = site_config['max_retries']
        retry_delay = self.config.get("retry_delay", 2)
        base_timeout = site_config['timeout']

        for attempt in range(max_retries):
            try:
                # 检查并刷新会话
                self._refresh_session_if_needed()

                self._rate_limit_wait()

                # 创建安全的文件名
                safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)
                safe_title = safe_title[:50]  # 限制文件名长度
                pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}.pdf"
                pdf_path = os.path.join(self.download_dir, pdf_filename)

                # 分块下载实现
                success = self._download_with_chunking(pdf_url, pdf_path, literature, base_timeout, attempt, max_retries, retry_delay)
                if success:
                    literature.pdf_downloaded = True
                    literature.pdf_path = pdf_path
                    literature.pdf_url = pdf_url

                    # 保存到缓存
                    cache_key = f"{literature.pmid or literature.doi or literature.title}"
                    self._url_cache[cache_key] = pdf_url
                    self._save_cache()

                    logging.info(f"PDF下载成功: {pdf_path}")
                    return True

            except requests.exceptions.ConnectionError as e:
                logging.warning(f"连接错误，尝试 {attempt + 1}/{max_retries}: {e}")
                if attempt < max_retries - 1:
                    wait_time = retry_delay * (2 ** attempt)
                    logging.info(f"连接错误，等待 {wait_time} 秒后重试...")
                    sleep(wait_time)
                else:
                    logging.error(f"连接错误，达到最大重试次数: {literature.title[:50]}...")
                    return False
            except requests.exceptions.Timeout as e:
                logging.warning(f"请求超时，尝试 {attempt + 1}/{max_retries}: {e}")
                if attempt < max_retries - 1:
                    wait_time = retry_delay * (2 ** attempt)
                    logging.info(f"超时，等待 {wait_time} 秒后重试...")
                    sleep(wait_time)
                else:
                    logging.error(f"请求超时，达到最大重试次数: {literature.title[:50]}...")
                    return False
            except Exception as e:
                logging.error(f"PDF下载失败 (尝试 {attempt + 1}/{max_retries}): {e}")
                if attempt >= max_retries - 1:
                    return False

        return False

    def _download_with_chunking(self, pdf_url: str, pdf_path: str, literature: Literature, base_timeout: int, attempt: int, max_retries: int, retry_delay: float) -> bool:
        """
        使用分块下载和智能超时下载PDF文件

        Args:
            pdf_url: PDF URL
            pdf_path: 保存路径
            literature: 文献对象
            base_timeout: 基础超时时间（将被自适应调整）
            attempt: 当前重试次数
            max_retries: 最大重试次数
            retry_delay: 重试延迟

        Returns:
            是否下载成功
        """
        temp_path = None
        try:
            # 首先获取文件大小（使用智能超时）
            file_size = 0
            file_size_mb = 0
            dynamic_timeout = self._get_adaptive_timeout(0)  # 使用自适应超时

            try:
                # 尝试获取文件大小，使用GET请求并设置stream=True
                get_response = self.session.get(pdf_url, timeout=10, stream=True, allow_redirects=True)
                if get_response.status_code in [200, 206]:
                    content_length = get_response.headers.get('content-length')
                    if content_length:
                        file_size = int(content_length)
                        file_size_mb = file_size / (1024 * 1024)

                        # 使用自适应超时计算器
                        dynamic_timeout = self._get_adaptive_timeout(file_size_mb)

                        # 记录网络质量
                        self.network_monitor.record_request(10, success=True)

                        logging.info(f"文件大小: {file_size_mb:.1f}MB, 自适应超时: {dynamic_timeout:.1f}秒, 网络质量: {self.network_monitor.get_network_quality()}")

                    # 如果是200状态且文件较大，直接下载
                    if get_response.status_code == 200 and file_size > 5 * 1024 * 1024:  # 大于5MB
                        logging.info("大文件(>5MB)，使用直接下载")
                        # 清理目标文件
                        if os.path.exists(pdf_path):
                            try:
                                os.remove(pdf_path)
                            except:
                                pass

                        os.makedirs(os.path.dirname(pdf_path), exist_ok=True)

                        with open(pdf_path, 'wb') as f:
                            for chunk in get_response.iter_content(chunk_size=8192):
                                if chunk:
                                    f.write(chunk)

                        literature.pdf_downloaded = True
                        literature.pdf_path = pdf_path
                        literature.pdf_url = pdf_url
                        logging.info(f"PDF大文件直接下载成功: {pdf_path}")
                        return True

            except Exception as e:
                # GET请求失败，记录网络质量并继续尝试分块下载
                self.network_monitor.record_request(10, success=False)
                logging.debug(f"获取文件大小失败，尝试分块下载: {e}")

            # 分块下载
            chunk_size = 1024 * 1024  # 1MB per chunk
            downloaded = 0
            start_time = time.time()

            # 创建临时文件
            temp_path = pdf_path + '.tmp'

            # 清理可能存在的临时文件和目标文件（修复文件访问冲突）
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception as e:
                    logging.debug(f"无法删除临时文件 {temp_path}: {e}")
                    # 尝试重命名临时文件而不是删除
                    try:
                        import uuid
                        backup_path = temp_path + '.' + str(uuid.uuid4()) + '.bak'
                        os.rename(temp_path, backup_path)
                        logging.debug(f"临时文件重命名为: {backup_path}")
                    except:
                        pass

            # 清理目标文件（如果存在）
            if os.path.exists(pdf_path):
                try:
                    os.remove(pdf_path)
                except Exception as e:
                    logging.debug(f"无法删除目标文件 {pdf_path}: {e}")
                    # 尝试重命名目标文件
                    try:
                        import uuid
                        backup_path = pdf_path + '.' + str(uuid.uuid4()) + '.bak'
                        os.rename(pdf_path, backup_path)
                        logging.debug(f"目标文件重命名为: {backup_path}")
                    except:
                        pass

            # 确保目标目录存在
            os.makedirs(os.path.dirname(pdf_path), exist_ok=True)

            # 智能重试机制用于分块下载
            chunk_attempt = 0
            max_chunk_attempts = 5  # 增加重试次数
            last_success_bytes = downloaded

            with open(temp_path, 'wb') as f:
                while True:
                    # 检查是否达到最大重试次数
                    if chunk_attempt >= max_chunk_attempts:
                        logging.warning(f"分块下载达到最大重试次数")
                        if os.path.exists(temp_path):
                            try:
                                os.remove(temp_path)
                            except:
                                pass
                        return False

                    # 智能检测：如果连续多次没有进展，调整策略
                    if chunk_attempt > 0 and downloaded == last_success_bytes:
                        # 没有进展，可能是网络问题
                        network_quality = self.network_monitor.get_network_quality()
                        if network_quality == 'low':
                            # 网络质量差，增加延迟
                            sleep(retry_delay * (2 ** chunk_attempt))
                        else:
                            # 网络质量正常，可能是服务器问题
                            sleep(retry_delay * chunk_attempt)

                    # 计算剩余超时时间（基于网络质量动态调整）
                    elapsed = time.time() - start_time
                    network_quality = self.network_monitor.get_network_quality()

                    # 网络质量差时使用更长的超时
                    if network_quality == 'low':
                        adjusted_timeout = dynamic_timeout * 1.5
                    elif network_quality == 'medium':
                        adjusted_timeout = dynamic_timeout * 1.2
                    else:
                        adjusted_timeout = dynamic_timeout

                    remaining_timeout = max(adjusted_timeout - elapsed, 15)

                    # 设置Range头
                    headers = {
                        'Range': f'bytes={downloaded}-{downloaded + chunk_size - 1}'
                    }

                    # 根据网络质量调整块大小
                    if network_quality == 'low':
                        current_chunk_size = chunk_size // 2  # 网络差时减小块大小
                    else:
                        current_chunk_size = chunk_size

                    try:
                        response = self.session.get(
                            pdf_url,
                            headers=headers,
                            timeout=min(remaining_timeout, 45),  # 增加单次请求超时
                            stream=True,
                            allow_redirects=True  # 允许重定向
                        )

                        if response.status_code == 206:  # Partial Content
                            for chunk in response.iter_content(chunk_size=current_chunk_size):
                                if chunk:
                                    f.write(chunk)
                                    downloaded += len(chunk)

                                    # 更新最后成功字节数
                                    last_success_bytes = downloaded

                                    # 检查超时
                                    elapsed = time.time() - start_time
                                    if elapsed > adjusted_timeout:
                                        logging.warning(f"下载超时: {literature.title[:50]}...")
                                        if os.path.exists(temp_path):
                                            try:
                                                os.remove(temp_path)
                                            except:
                                                pass
                                        return False
                        elif response.status_code == 200:
                            # 服务器不支持分块，直接下载剩余内容
                            for chunk in response.iter_content(chunk_size=current_chunk_size):
                                if chunk:
                                    f.write(chunk)
                                    downloaded += len(chunk)
                        elif response.status_code == 403:
                            # 403错误，记录网站失败
                            logging.warning(f"403错误，访问被拒绝: {pdf_url}")
                            if os.path.exists(temp_path):
                                try:
                                    os.remove(temp_path)
                                except:
                                    pass
                            return False
                        elif response.status_code == 405:
                            # 405 Method Not Allowed，尝试直接下载
                            logging.warning(f"405错误，尝试直接下载: {pdf_url}")
                            if os.path.exists(temp_path):
                                try:
                                    os.remove(temp_path)
                                except:
                                    pass
                            return self._download_simple(pdf_url, pdf_path, literature, base_timeout)
                        else:
                            logging.warning(f"下载失败，状态码: {response.status_code}")
                            if os.path.exists(temp_path):
                                try:
                                    os.remove(temp_path)
                                except:
                                    pass
                            return False

                    except requests.exceptions.Timeout:
                        logging.warning(f"分块下载超时，尝试重新连接...")
                        chunk_attempt += 1
                        if attempt < max_retries - 1:
                            wait_time = retry_delay * (2 ** attempt)
                            sleep(wait_time)
                        continue
                    except requests.exceptions.ConnectionError as e:
                        logging.warning(f"连接错误，尝试 {chunk_attempt + 1}/{max_chunk_attempts}: {e}")
                        chunk_attempt += 1
                        if chunk_attempt < max_chunk_attempts:
                            wait_time = retry_delay * chunk_attempt
                            sleep(wait_time)
                        continue
                    except Exception as e:
                        logging.error(f"分块下载错误: {e}")
                        if os.path.exists(temp_path):
                            try:
                                os.remove(temp_path)
                            except:
                                pass
                        return False

                    # 检查是否下载完成
                    if response.status_code == 200:
                        break
                    if file_size > 0 and downloaded >= file_size:
                        break
                    if file_size == 0:
                        # 无法获取文件大小，基于超时判断
                        elapsed = time.time() - start_time
                        if elapsed > dynamic_timeout:
                            break

            # 下载成功，重命名临时文件
            if os.path.exists(temp_path):
                # 再次检查并清理目标文件
                if os.path.exists(pdf_path):
                    try:
                        os.remove(pdf_path)
                    except:
                        pass
                try:
                    os.rename(temp_path, pdf_path)
                    literature.pdf_downloaded = True
                    literature.pdf_path = pdf_path
                    literature.pdf_url = pdf_url
                    logging.info(f"PDF下载成功: {pdf_path}")
                    return True
                except Exception as e:
                    logging.error(f"重命名临时文件失败: {e}")
                    return False
            else:
                return False

        except Exception as e:
            logging.error(f"分块下载初始化失败: {e}")
            # 清理临时文件
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except:
                    pass
            return False

    def _download_simple(self, pdf_url: str, pdf_path: str, literature: Literature, timeout: int) -> bool:
        """
        简单下载方法，用于处理405错误等无法使用分块下载的情况

        Args:
            pdf_url: PDF URL
            pdf_path: 保存路径
            literature: 文献对象
            timeout: 超时时间

        Returns:
            是否下载成功
        """
        try:
            logging.info(f"尝试简单下载: {pdf_url}")
            self._rate_limit_wait()

            response = self.session.get(pdf_url, timeout=timeout, stream=True, allow_redirects=True)
            if response.status_code == 200:
                # 清理目标文件
                if os.path.exists(pdf_path):
                    try:
                        os.remove(pdf_path)
                    except:
                        pass

                os.makedirs(os.path.dirname(pdf_path), exist_ok=True)

                with open(pdf_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)

                literature.pdf_downloaded = True
                literature.pdf_path = pdf_path
                literature.pdf_url = pdf_url
                logging.info(f"PDF简单下载成功: {pdf_path}")
                return True
            else:
                logging.warning(f"简单下载失败，状态码: {response.status_code}")
                return False
        except Exception as e:
            logging.error(f"简单下载失败: {e}")
            return False

    def _download_direct_pdf(self, pdf_url: str, literature: Literature) -> bool:
        """
        直接下载PDF文件（支持分块下载和动态超时）

        Args:
            pdf_url: PDF URL
            literature: 文献对象

        Returns:
            是否下载成功
        """
        # 获取网站特定的配置
        site_config = self._get_site_specific_config(pdf_url)

        # 对于严格限制的网站，快速检查是否值得尝试
        if site_config.get('skip_if_failed'):
            # 检查是否已经尝试过这个网站且失败
            site_key = self._extract_domain(pdf_url)
            if site_key in self._failed_sites:
                logging.warning(f"跳过已知失败的网站: {site_key}")
                self.update_download_stat('skipped_downloads')
                return False

        max_retries = site_config['max_retries']
        retry_delay = self.config.get("retry_delay", 2)
        base_timeout = site_config['timeout']

        for attempt in range(max_retries):
            try:
                # 检查并刷新会话
                self._refresh_session_if_needed()

                self._rate_limit_wait()

                # 创建安全的文件名
                safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)
                safe_title = safe_title[:50]  # 限制文件名长度
                pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}.pdf"
                pdf_path = os.path.join(self.download_dir, pdf_filename)

                # 分块下载实现
                success = self._download_with_chunking(pdf_url, pdf_path, literature, base_timeout, attempt, max_retries, retry_delay)
                if success:
                    literature.pdf_downloaded = True
                    literature.pdf_path = pdf_path
                    literature.pdf_url = pdf_url

                    # 保存到缓存
                    cache_key = f"{literature.pmid or literature.doi or literature.title}"
                    self._url_cache[cache_key] = pdf_url
                    self._save_cache()

                    logging.info(f"PDF下载成功: {pdf_path}")
                    return True

            except requests.exceptions.ConnectionError as e:
                logging.warning(f"连接错误，尝试 {attempt + 1}/{max_retries}: {e}")
                if attempt < max_retries - 1:
                    wait_time = retry_delay * (2 ** attempt)
                    logging.info(f"连接错误，等待 {wait_time} 秒后重试...")
                    sleep(wait_time)
                else:
                    logging.error(f"连接错误，达到最大重试次数: {literature.title[:50]}...")
                    # 记录失败的网站
                    site_key = self._extract_domain(pdf_url)
                    self._failed_sites.add(site_key)
                    self.update_download_stat('failed_downloads')
                    return False
            except requests.exceptions.Timeout as e:
                logging.warning(f"请求超时，尝试 {attempt + 1}/{max_retries}: {e}")
                if attempt < max_retries - 1:
                    # 超时后增加超时时间
                    wait_time = retry_delay * (2 ** attempt)
                    logging.info(f"超时，等待 {wait_time} 秒后重试（增加超时时间）...")
                    sleep(wait_time)
                else:
                    logging.error(f"请求超时，达到最大重试次数: {literature.title[:50]}...")
                    # 记录失败的网站
                    site_key = self._extract_domain(pdf_url)
                    self._failed_sites.add(site_key)
                    self.update_download_stat('failed_downloads')
                    return False
            except Exception as e:
                error_str = str(e)
                logging.error(f"PDF下载失败 (尝试 {attempt + 1}/{max_retries}): {error_str}")
                if attempt >= max_retries - 1:
                    # 记录失败的网站
                    site_key = self._extract_domain(pdf_url)
                    self._failed_sites.add(site_key)
                    self.update_download_stat('failed_downloads')
                    return False

        return False

    def _extract_domain(self, url: str) -> str:
        """从URL中提取主域名"""
        try:
            from urllib.parse import urlparse
            parsed = urlparse(url)
            domain = parsed.netloc.lower()

            # 提取主域名（去掉www和子域名）
            if domain.startswith('www.'):
                domain = domain[4:]

            # 处理biomedcentral.com的子域名
            if domain.endswith('.biomedcentral.com'):
                return 'biomedcentral.com'

            # 处理其他子域名
            parts = domain.split('.')
            if len(parts) >= 2:
                return f"{parts[-2]}.{parts[-1]}"

            return domain
        except:
            return url

    def _try_cell_com_fallback(self, pdf_url: str, literature: Literature) -> bool:
        """处理Cell.com的403错误"""
        try:
            # 方案1：尝试通过PubMed Central获取
            if literature.pmid:
                pmc_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{literature.pmid}/"
                response = self.session.head(pmc_url, timeout=15, allow_redirects=True)
                if response.status_code == 200 and 'pmc/articles' in response.url:
                    return self._download_direct_pdf(pmc_url, literature)

            # 方案2：尝试通过Europe PMC获取
            if self.europe_pmc_api:
                pmc_result = self.europe_pmc_api.search_article(literature.doi or literature.title)
                if pmc_result:
                    return self._download_direct_pdf(pmc_result, literature)

            # 方案3：记录失败，跳过这篇文献
            logging.warning(f"Cell.com文章无法下载，记录为失败: {literature.title[:50]}...")
            return False

        except Exception as e:
            logging.warning(f"Cell.com专用备用方案失败: {e}")
            return False

    def _try_403_fallback(self, pdf_url: str, literature: Literature) -> bool:
        """处理403错误的通用备用方案"""
        try:
            # 创建安全的文件名（修复：在此方法中定义）
            safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)
            safe_title = safe_title[:50]  # 限制文件名长度

            # 特殊处理：Cell.com网站
            if 'cell.com' in pdf_url or 'cellpress.com' in pdf_url:
                return self._try_cell_com_fallback(pdf_url, literature)

            # 方案1：尝试通过文本化内容访问
            textise_url = pdf_url.replace('/pdf/', '/pdf/named/').replace('.pdf', '/main.pdf')

            # 方案2：尝试使用不同的用户代理
            alt_headers = {
                'User-Agent': 'Academic-Paper-Downloader/1.0 (mailto:your@email.com)',
            }

            # 方案3：对于biomedcentral.com，尝试使用textise服务
            if 'biomedcentral.com' in pdf_url:
                textise_url = pdf_url.replace('/counter/pdf/', '/showPdf.aspx?pii=')

            # 方案4：对于Springer链接，尝试直接PDF链接
            if 'link.springer.com' in pdf_url and not pdf_url.endswith('.pdf'):
                direct_pdf_url = pdf_url.replace('/article/', '/content/pdf/') + '.pdf'
                alt_sources = [("direct_springer", direct_pdf_url)]
            else:
                alt_sources = [("original", pdf_url), ("textise", textise_url)]

            for source_name, attempt_url in alt_sources:
                try:
                    if source_name == "direct_springer":
                        response = self.session.get(attempt_url, timeout=30, stream=True, headers=alt_headers)
                    else:
                        response = self.session.get(attempt_url, timeout=30, stream=True)

                    if response.status_code == 200:
                        # 创建备用文件名
                        alt_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}_{source_name}.pdf"
                        alt_path = os.path.join(self.download_dir, alt_filename)

                        with open(alt_path, 'wb') as f:
                            for chunk in response.iter_content(chunk_size=8192):
                                f.write(chunk)

                        literature.pdf_downloaded = True
                        literature.pdf_path = alt_path
                        literature.pdf_url = attempt_url

                        logging.info(f"PDF备用方案下载成功({source_name}): {alt_path}")
                        return True
                except Exception as e:
                    logging.warning(f"备用方案{source_name}失败: {e}")
                    continue

            return False

        except Exception as e:
            logging.warning(f"403备用方案整体失败: {e}")
            return False

    def download_by_id(self, identifier: str, id_type: str = "auto") -> bool:
        """
        通过标识符直接下载PDF

        Args:
            identifier: PMID、Semantic Scholar ID或DOI
            id_type: "pmid"、"semantic_scholar"、"doi" 或 "auto" 自动检测

        Returns:
            是否下载成功
        """
        logging.info(f"通过ID直接下载: {identifier}")

        literature = self.search_by_id(identifier, id_type)
        if literature:
            return self.download_pdf(literature)
        return False

    def classify_literature_oa(self, results: Dict, check_unpaywall: bool = True) -> Dict:
        """
        对检索结果进行OA分类

        Args:
            results: 检索结果字典
            check_unpaywall: 是否通过Unpaywall API检查

        Returns:
            包含OA分类统计的字典
        """
        logging.info("开始OA分类")

        classification_stats = {
            "total": 0,
            "open_access": 0,
            "paywalled": 0,
            "unknown": 0,
            "by_source": {
                "semantic_scholar": 0,
                "pubmed_central": 0,
                "unpaywall": 0
            }
        }

        # 处理PubMed文献
        pubmed_results = results.get("pubmed", [])
        for literature in pubmed_results:
            classification_stats["total"] += 1
            oa_status = self.classify_oa_status(literature, check_unpaywall)
            classification_stats[oa_status] += 1

            # 统计OA来源
            if literature.oa_sources:
                for source in literature.oa_sources:
                    if source in classification_stats["by_source"]:
                        classification_stats["by_source"][source] += 1

        # 处理Semantic Scholar文献
        ss_results = results.get("semantic_scholar", [])
        for literature in ss_results:
            classification_stats["total"] += 1
            oa_status = self.classify_oa_status(literature, check_unpaywall)
            classification_stats[oa_status] += 1

            # 统计OA来源
            if literature.oa_sources:
                for source in literature.oa_sources:
                    if source in classification_stats["by_source"]:
                        classification_stats["by_source"][source] += 1

        # 计算OA百分比
        if classification_stats["total"] > 0:
            classification_stats["oa_percentage"] = round(
                (classification_stats["open_access"] / classification_stats["total"]) * 100, 2
            )
        else:
            classification_stats["oa_percentage"] = 0.0

        logging.info(f"OA分类完成: {classification_stats['open_access']}/{classification_stats['total']} ({classification_stats['oa_percentage']}%)")

        return classification_stats

    def filter_open_access(self, results: Dict) -> Dict[str, List[Literature]]:
        """
        从检索结果中过滤出开放获取文献

        Args:
            results: 检索结果字典

        Returns:
            仅包含开放获取文献的字典
        """
        logging.info("过滤OA文献")

        oa_results = {"pubmed": [], "semantic_scholar": []}

        # 过滤PubMed文献
        pubmed_results = results.get("pubmed", [])
        for literature in pubmed_results:
            if literature.is_open_access:
                oa_results["pubmed"].append(literature)

        # 过滤Semantic Scholar文献
        ss_results = results.get("semantic_scholar", [])
        for literature in ss_results:
            if literature.is_open_access:
                oa_results["semantic_scholar"].append(literature)

        logging.info(f"找到 {len(oa_results['pubmed'])+len(oa_results['semantic_scholar'])} 篇OA文献")

        return oa_results

    def _detect_id_type(self, identifier: str) -> str:
        """
        自动检测标识符类型

        Args:
            identifier: 标识符字符串

        Returns:
            ID类型: "pmid", "semantic_scholar", "doi"
        """
        # DOI检测
        if identifier.startswith("10.") or "/" in identifier:
            return "doi"

        # PMID检测（通常是纯数字）
        if identifier.isdigit():
            return "pmid"

        # Semantic Scholar ID（通常是字母数字组合，特定格式）
        return "semantic_scholar"

    def search_and_download(self, query: str, max_results: int = 10,
                           download_pdfs: bool = True, classify_oa: bool = True) -> Dict:
        """
        一站式搜索并下载文献

        Args:
            query: 检索意图或关键词
            max_results: 每个平台的最大检索结果数
            download_pdfs: 是否自动下载PDF
            classify_oa: 是否自动进行OA分类

        Returns:
            包含检索结果、下载统计和OA分类的字典
        """
        logging.info(f"开始一站式搜索下载: {query}")

        result = {
            "search_results": None,
            "download_stats": None,
            "oa_statistics": None,
            "success": False,
            "error": None
        }

        try:
            # 重置下载统计
            self._reset_download_statistics()

            # 步骤1：执行检索
            search_results = self.search_by_intent(query, max_results=max_results)
            result["search_results"] = search_results

            # 获取所有文献并更新总文献数统计
            all_papers = search_results.get("pubmed", []) + search_results.get("semantic_scholar", [])
            self.update_download_stat('total_literature', len(all_papers))

            # 步骤2：OA分类
            if classify_oa:
                oa_stats = self.classify_literature_oa(search_results)
                result["oa_statistics"] = oa_stats

                # 更新可下载文献数统计
                downloadable_count = len([p for p in all_papers if p.is_open_access])
                self.update_download_stat('downloadable_literature', downloadable_count)

            # 步骤3：下载PDF
            if download_pdfs:
                download_stats = {"success": 0, "failed": 0}

                # 只下载OA文献
                for paper in all_papers:
                    if paper.is_open_access:
                        success = self.download_pdf(paper)
                        if success:
                            download_stats["success"] += 1
                        else:
                            download_stats["failed"] += 1

                result["download_stats"] = download_stats

            result["success"] = True
            logging.info("一站式搜索下载完成")

        except Exception as e:
            result["error"] = str(e)
            logging.error(f"一站式搜索下载失败: {e}")

        # 添加成功率统计信息
        if self.success_tracker:
            result["strategy_stats"] = self.get_success_statistics()

        # 添加下载统计信息（新的统计器）
        result["download_statistics"] = self.get_download_statistics()

        return result

    def get_success_statistics(self) -> Dict:
        """
        获取成功率统计信息

        Returns:
            包含各种策略成功率的字典
        """
        if not self.success_tracker:
            return {"error": "Success tracker not available"}

        try:
            stats = {}

            # 获取所有策略的推荐（包含成功率）
            strategy_recommendations = self.success_tracker.get_strategy_recommendations()

            # 转换为字典格式
            for strategy, score in strategy_recommendations:
                if strategy in self.success_tracker.stats:
                    strategy_stats = self.success_tracker.stats[strategy]
                    stats[strategy] = {
                        "attempts": strategy_stats.attempts,
                        "successes": strategy_stats.successes,
                        "success_rate": round(strategy_stats.success_rate, 3),
                        "weighted_score": round(score, 3),
                        "avg_response_time": round(strategy_stats.avg_response_time, 3)
                    }

            # 获取总体统计
            total_attempts = sum(s.attempts for s in self.success_tracker.stats.values())
            total_successes = sum(s.successes for s in self.success_tracker.stats.values())
            overall_success_rate = total_successes / total_attempts if total_attempts > 0 else 0

            stats["_overall"] = {
                "total_attempts": total_attempts,
                "total_successes": total_successes,
                "overall_success_rate": round(overall_success_rate, 3)
            }

            return stats

        except Exception as e:
            logging.error(f"Failed to get success statistics: {e}")
            return {"error": str(e)}

    def _init_download_statistics(self):
        """初始化下载统计追踪器"""
        # 下载统计：总文献数、可下载文献数、成功下载数
        self.download_stats = {
            'total_literature': 0,      # 总文献数
            'downloadable_literature': 0,  # 可下载文献数（OA文献）
            'successful_downloads': 0,   # 成功下载数
            'failed_downloads': 0,       # 失败下载数
            'skipped_downloads': 0       # 跳过下载数（如cell.com等限制性网站）
        }
        logging.info("下载统计追踪器初始化完成")

    def update_download_stat(self, stat_type, count=1):
        """更新下载统计

        Args:
            stat_type: 统计类型，可选值：
                - 'total_literature': 总文献数
                - 'downloadable_literature': 可下载文献数
                - 'successful_downloads': 成功下载数
                - 'failed_downloads': 失败下载数
                - 'skipped_downloads': 跳过下载数
            count: 增加的数量
        """
        if stat_type in self.download_stats:
            self.download_stats[stat_type] += count
        else:
            logging.warning(f"未知的统计类型: {stat_type}")

    def get_download_statistics(self):
        """获取下载统计信息

        Returns:
            包含下载统计的字典
        """
        stats = self.download_stats.copy()

        # 计算下载成功率
        if stats['downloadable_literature'] > 0:
            stats['download_success_rate'] = round(
                stats['successful_downloads'] / stats['downloadable_literature'], 3
            )
        else:
            stats['download_success_rate'] = 0.0

        # 计算OA率
        if stats['total_literature'] > 0:
            stats['oa_rate'] = round(
                stats['downloadable_literature'] / stats['total_literature'], 3
            )
        else:
            stats['oa_rate'] = 0.0

        return stats

    def _reset_download_statistics(self):
        """重置下载统计追踪器"""
        self.download_stats = {
            'total_literature': 0,
            'downloadable_literature': 0,
            'successful_downloads': 0,
            'failed_downloads': 0,
            'skipped_downloads': 0
        }
        logging.debug("下载统计已重置")

    def get_best_strategy_for_journal(self, journal: str) -> Optional[str]:
        """
        获取指定期刊的最佳下载策略

        Args:
            journal: 期刊名称

        Returns:
            最佳策略名称或None
        """
        if not self.success_tracker:
            return None

        try:
            return self.success_tracker.get_best_strategy(journal)
        except Exception as e:
            logging.error(f"Failed to get best strategy for journal {journal}: {e}")
            return None