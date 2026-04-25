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
from urllib.parse import urlparse
import random
from bs4 import BeautifulSoup

SCIHUB_DOMAINS = [
    "https://sci-hub.box",
    "https://sci-hub.st",
    "https://sci-hub.red"
]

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
        self._pmcid_cache = {}

        # 跟踪失败的网站的集合（修复：在此处初始化）
        self._failed_sites = set()

        # 优化速率限制配置
        self.rate_limit = self._get_optimal_rate_limit()
        self.rate_limiter = AdaptiveRateLimiter(self.rate_limit)
        logging.info(f"速率限制器配置: {self.rate_limit} 秒/请求 (自适应)")

        # 清理临时文件
        self._cleanup_temp_files()

        # 初始化PDF URL验证缓存
        self._url_validation_cache = {}
        self._max_validation_cache_size = 1000
        self._browser_fallback_semaphore = threading.Semaphore(1)
        self._browser_fallback_lock = threading.Lock()
        self._last_browser_fallback_time = 0.0

    @staticmethod
    def _normalize_pmcid(pmcid: Optional[str]) -> Optional[str]:
        """规范化 PMCID，统一返回 `PMC1234567` 形式。"""
        if not pmcid:
            return None

        value = str(pmcid).strip().upper()
        if not value:
            return None

        if value.startswith("PMC"):
            value = value[3:]

        if not value.isdigit():
            return None

        return f"PMC{value}"

    @staticmethod
    def _build_europepmc_article_url(pmcid: Optional[str]) -> Optional[str]:
        """根据 PMCID 构造 Europe PMC 文章页 URL。"""
        normalized = str(pmcid).strip().upper() if pmcid else ""
        if normalized.startswith("PMC"):
            normalized = normalized[3:]
        if not normalized or not normalized.isdigit():
            return None
        normalized = f"PMC{normalized}"
        return f"https://europepmc.org/articles/{normalized}"

    def _cleanup_temp_files(self):
        """清理临时文件和恢复可能的中断下载"""
        try:
            temp_files = [f for f in os.listdir(self.download_dir) if f.endswith('.tmp')]
            if temp_files:
                logging.info(f"发现 {len(temp_files)} 个临时文件，开始清理...")

            for temp_file in temp_files:
                temp_path = os.path.join(self.download_dir, temp_file)
                try:
                    # 检查文件大小
                    file_size = os.path.getsize(temp_path)
                    if file_size == 0:
                        # 空文件，直接删除
                        os.remove(temp_path)
                        logging.debug(f"清理空临时文件: {temp_file}")
                    else:
                        # 有内容的临时文件，尝试恢复或保留
                        logging.debug(f"保留非空临时文件: {temp_file} ({file_size} bytes)")
                except Exception as e:
                    logging.warning(f"清理临时文件失败 {temp_file}: {e}")
                    try:
                        os.remove(temp_path)
                    except:
                        pass

            # 清理过期的备份文件（.bak）
            backup_files = [f for f in os.listdir(self.download_dir) if f.endswith('.bak')]
            for backup_file in backup_files:
                try:
                    backup_path = os.path.join(self.download_dir, backup_file)
                    # 删除超过24小时的备份文件
                    file_age = time.time() - os.path.getctime(backup_path)
                    if file_age > 86400:  # 24小时
                        os.remove(backup_path)
                        logging.debug(f"清理过期备份文件: {backup_file}")
                except Exception as e:
                    logging.debug(f"清理备份文件失败 {backup_file}: {e}")

        except Exception as e:
            logging.warning(f"临时文件清理过程出错: {e}")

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

    def _resolve_pmcid(self, pmid: str) -> Optional[str]:
        """通过 PMID 解析对应的 PMCID。"""
        if not pmid:
            return None

        pmid = str(pmid).strip()
        if not pmid:
            return None

        if pmid in self._pmcid_cache:
            return self._pmcid_cache[pmid]

        try:
            self._rate_limit_wait()
            contact_email = (
                self.config.get("contact_email")
                or self.config.get("email")
                or os.environ.get("PMC_IDCONV_EMAIL")
                or os.environ.get("UNPAYWALL_EMAIL")
                or "zhangqi01@dp.tech"
            )
            tool_name = self.config.get("pmc_tool_name") or "pdfdownloader"
            response = self.session.get(
                "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/",
                params={
                    "ids": pmid,
                    "idtype": "pmid",
                    "format": "json",
                    "tool": tool_name,
                    "email": contact_email,
                },
                timeout=15,
            )
            response.raise_for_status()
            data = response.json()

            for record in data.get("records", []):
                pmcid = (record.get("pmcid") or "").strip()
                if pmcid:
                    if pmcid.upper().startswith("PMC"):
                        pmcid = pmcid[3:]
                    self._pmcid_cache[pmid] = pmcid
                    return pmcid
        except Exception as e:
            logging.debug(f"PMCID解析失败 - PMID: {pmid}, 错误: {e}")

        self._pmcid_cache[pmid] = None
        return None

    def _get_pmc_article_url(self, literature: Literature) -> Optional[str]:
        """为文献生成可访问的 PMC 文章页 URL（HTML）。"""
        pmcid = self._resolve_pmcid(literature.pmid)
        if not pmcid:
            return None
        return f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmcid}/"

    def _get_pmc_pdf_url(self, literature: Literature) -> Optional[str]:
        """
        为文献获取可直接下载的 PMC PDF URL。

        优先通过 Europe PMC 正式 REST API（www.ebi.ac.uk）查询 fullTextUrlList，
        取可靠的 PDF 条目，这是最可靠的方式。

        注意：
          - pmc.ncbi.nlm.nih.gov /pdf/ 路径需要浏览器执行 JS PoW 挑战，requests 无法通过
          - europepmc.org/backend/ptpmcrender.fcgi 为旧后端接口，存在连接不稳定问题
          - 如果 Europe PMC 只返回 HTML 页面而不返回可靠 PDF 链接，则返回 None，
            让调用方回退到其他来源
        """
        if not literature.pmid:
            return None

        pmcid = self._resolve_pmcid(literature.pmid)
        if not pmcid:
            return None

        # 优先：通过 EuropePMC API 的 search_by_pmid 获取 fullTextUrl
        if self.europe_pmc_api:
            try:
                result = self.europe_pmc_api.search_by_pmid(literature.pmid)
                if result and hasattr(result, 'url') and result.url:
                    logging.debug(f"Europe PMC API 返回 PDF URL: {result.url}")
                    return result.url
            except Exception as e:
                logging.debug(f"Europe PMC API 查询失败: {e}")

        logging.debug(f"Europe PMC 未返回可靠 PDF 链接，PMCID: PMC{pmcid}")
        return None

    def _classify_oa_with_timeout(self, literature: Literature, check_unpaywall: bool,
                                   timeout_per_paper: int = 30, max_retries: int = 2) -> str:
        """
        带超时和重试机制的OA状态分类

        Args:
            literature: 文献对象
            check_unpaywall: 是否通过Unpaywall API检查
            timeout_per_paper: 超时时间（秒）
            max_retries: 最大重试次数

        Returns:
            OA状态："open_access", "paywalled", "unknown", 或 "failed"
        """
        for attempt in range(max_retries + 1):
            try:
                # 使用线程实现超时控制
                result = {"status": None, "exception": None}

                def classify_worker():
                    try:
                        result["status"] = self.classify_oa_status_sync(literature, check_unpaywall)
                    except Exception as e:
                        result["exception"] = e

                # 创建并启动线程
                thread = threading.Thread(target=classify_worker)
                thread.daemon = True
                thread.start()
                thread.join(timeout=timeout_per_paper)

                # 检查是否超时
                if thread.is_alive():
                    logging.warning(f"文献OA分类超时: {literature.title[:50]}... (尝试 {attempt + 1}/{max_retries + 1})")
                    continue  # 重试

                # 检查是否有异常
                if result["exception"]:
                    logging.warning(f"文献OA分类异常: {result['exception']} (尝试 {attempt + 1}/{max_retries + 1})")
                    continue  # 重试

                # 成功返回结果
                return result["status"]

            except Exception as e:
                logging.warning(f"文献OA分类失败: {e} (尝试 {attempt + 1}/{max_retries + 1})")
                if attempt < max_retries:
                    time.sleep(1 * (attempt + 1))  # 指数退避
                continue

        # 所有重试都失败
        logging.error(f"文献OA分类最终失败: {literature.title[:50]}... (pmid={literature.pmid}, doi={literature.doi})")
        return "failed"

    def classify_oa_status_sync(self, literature: Literature, check_unpaywall: bool = True) -> str:
        """
        同步OA状态分类（不带超时）
        原classify_oa_status方法的逻辑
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
                pmc_article_url = self._get_pmc_article_url(literature)
                if pmc_article_url:
                    self._rate_limit_wait()
                    response = self.session.get(pmc_article_url, timeout=15, allow_redirects=True)
                    if response.status_code == 200:
                        literature.is_open_access = True
                        literature.oa_status = "open_access"
                        oa_sources.append("pubmed_central")
                        literature.oa_sources = oa_sources
                        # 写入真实 PDF 地址，供后续下载策略使用
                        if not literature.open_access_pdf_url:
                            literature.open_access_pdf_url = self._get_pmc_pdf_url(literature)
                        return "open_access"
            except:
                pass

        # 方法3：通过Unpaywall API检查
        if check_unpaywall and literature.doi:
            try:
                self._rate_limit_wait()
                unpaywall_url = f"https://api.unpaywall.org/v2/{literature.doi}?email=zhangqi01@dp.tech"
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

    def classify_oa_status(self, literature: Literature, check_unpaywall: bool = True) -> str:
        """
        分类文献的OA状态（兼容原有接口）

        Args:
            literature: 文献对象
            check_unpaywall: 是否通过Unpaywall API检查

        Returns:
            "open_access" - 开放获取文献
            "paywalled" - 付费墙文献
            "unknown" - 未知状态
        """
        try:
            return self.classify_oa_status_sync(literature, check_unpaywall)
        except Exception as e:
            logging.error(f"OA分类异常: {e}")
            return "unknown"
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
                pmc_article_url = self._get_pmc_article_url(literature)
                if pmc_article_url:
                    self._rate_limit_wait()
                    response = self.session.get(pmc_article_url, timeout=15, allow_redirects=True)
                    if response.status_code == 200:
                        literature.is_open_access = True
                        literature.oa_status = "open_access"
                        oa_sources.append("pubmed_central")
                        literature.oa_sources = oa_sources
                        # 写入真实 PDF 地址，供后续下载策略使用
                        if not literature.open_access_pdf_url:
                            literature.open_access_pdf_url = self._get_pmc_pdf_url(literature)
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

    def get_scihub_pdf(self, doi: str) -> Optional[str]:
        """
        从 Sci-Hub 解析非OA文献的直接 PDF 链接。

        Args:
            doi: 文献 DOI

        Returns:
            PDF 直接下载链接，若所有域名均失败则返回 None
        """
        if not doi:
            return None

        domains = SCIHUB_DOMAINS[:]
        random.shuffle(domains)

        for domain in domains:
            try:
                page_url = f"{domain}/{doi}"
                logging.info(f"尝试 Sci-Hub 域名: {page_url}")
                self._rate_limit_wait()

                resp = self.session.get(
                    page_url,
                    timeout=20,
                    allow_redirects=True,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
                )

                if resp.status_code != 200:
                    logging.debug(f"Sci-Hub {domain} 返回 {resp.status_code}，跳过")
                    continue

                soup = BeautifulSoup(resp.text, "html.parser")

                # 方式1: <embed id="pdf" src="...">
                embed = soup.find("embed", {"id": "pdf"})
                if embed and embed.get("src"):
                    pdf_url = embed["src"]
                    if not pdf_url.startswith("http"):
                        pdf_url = "https:" + pdf_url
                    logging.info(f"Sci-Hub embed 解析成功: {pdf_url}")
                    return pdf_url

                # 方式2: <iframe> 内嵌 PDF 查看器
                iframe = soup.find("iframe")
                if iframe and iframe.get("src"):
                    src = iframe["src"]
                    # 过滤非 PDF 的 iframe（如 captcha）
                    if any(kw in src for kw in [".pdf", "download", "sci-hub"]):
                        pdf_url = src if src.startswith("http") else "https:" + src
                        logging.info(f"Sci-Hub iframe 解析成功: {pdf_url}")
                        return pdf_url

                # 方式3: 下载按钮 onclick="location.href='...'"
                for button in soup.find_all("button", {"onclick": True}):
                    onclick = button["onclick"]
                    parts = re.findall(r"location\.href\s*=\s*['\"]([^'\"]+)['\"]", onclick)
                    if parts:
                        pdf_url = parts[0]
                        if not pdf_url.startswith("http"):
                            pdf_url = "https:" + pdf_url
                        logging.info(f"Sci-Hub button 解析成功: {pdf_url}")
                        return pdf_url

                # 方式4: <a> 标签中的 PDF 链接
                for a in soup.find_all("a", href=True):
                    href = a["href"]
                    if href.endswith(".pdf") or "/pdf/" in href:
                        pdf_url = href if href.startswith("http") else f"{domain}{href}"
                        logging.info(f"Sci-Hub anchor 解析成功: {pdf_url}")
                        return pdf_url

                # 方式5: 从页面内 JS / meta 提取 PDF URL
                for script in soup.find_all("script"):
                    text = script.string or ""
                    matches = re.findall(r'["\']([^"\']*\.pdf[^"\']*)["\']', text)
                    for m in matches:
                        if m.startswith("//") or m.startswith("http") or m.startswith("/"):
                            pdf_url = m if m.startswith("http") else "https:" + m
                            logging.info(f"Sci-Hub script 解析成功: {pdf_url}")
                            return pdf_url

                logging.debug(f"Sci-Hub {domain} 页面中未找到 PDF 链接")

            except requests.exceptions.ConnectionError:
                logging.warning(f"Sci-Hub 域名 {domain} 无法连接，跳过")
                continue
            except requests.exceptions.Timeout:
                logging.warning(f"Sci-Hub 域名 {domain} 请求超时，跳过")
                continue
            except Exception as e:
                logging.warning(f"Sci-Hub 域名 {domain} 请求失败: {e}")
                continue

        logging.warning(f"所有 Sci-Hub 域名均未能获取 PDF 链接，DOI: {doi}")
        return None

    def download_from_scihub(self, literature: Literature) -> bool:
        """
        通过 Sci-Hub 下载文献 PDF（OA 与非OA 均适用）。

        Args:
            literature: 文献对象（需包含 doi 字段）

        Returns:
            是否下载成功
        """
        if not literature.doi:
            logging.debug("文献无 DOI，跳过 Sci-Hub 下载")
            return False

        logging.info(f"尝试通过 Sci-Hub 下载: {literature.title[:50]}...")
        start_time = time.time()

        pdf_url = self.get_scihub_pdf(literature.doi)
        if not pdf_url:
            logging.warning(f"Sci-Hub 未找到 PDF 链接: {literature.doi}")
            if self.success_tracker:
                self.success_tracker.record_attempt(
                    strategy="scihub",
                    success=False,
                    response_time=time.time() - start_time,
                    journal=literature.journal
                )
            return False

        success = self._download_direct_pdf(pdf_url, literature)
        response_time = time.time() - start_time

        if self.success_tracker:
            self.success_tracker.record_attempt(
                strategy="scihub",
                success=success,
                response_time=response_time,
                journal=literature.journal
            )

        if success:
            logging.info(f"Sci-Hub 下载成功: {literature.title[:50]}...")
            self.update_download_stat('successful_downloads')
        else:
            logging.warning(f"Sci-Hub 下载失败: {literature.title[:50]}...")

        return success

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
                # 策略1：优先通过 Sci-Hub 下载（有 DOI 即尝试，无需 OA 判断）
                if literature.doi:
                    logging.info(f"策略1: Sci-Hub 优先下载: {literature.title[:50]}...")
                    scihub_success = self.download_from_scihub(literature)
                    if scihub_success:
                        return True

                # 策略2：Europe PMC 浏览器保底（放在 Sci-Hub 之后、OA 之前）
                browser_fallback_success = self._download_europepmc_browser_fallback(literature)
                if browser_fallback_success:
                    return True

                # 策略3：使用 OA 直接链接
                self.classify_oa_status(literature)
                if literature.is_open_access and literature.open_access_pdf_url:
                    start_time = time.time()
                    success = self._download_direct_pdf(literature.open_access_pdf_url, literature)
                    response_time = time.time() - start_time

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
                        self.update_download_stat('successful_downloads')
                        return True

                # 策略4：尝试其他替代PDF源
                alt_success = self._try_alternative_sources(literature)
                if alt_success:
                    return True

                # 所有策略均失败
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
                # 策略1：优先通过 Sci-Hub 下载（有 DOI 即尝试，无需 OA 判断）
                if literature.doi:
                    logging.info(f"策略1: Sci-Hub 优先下载: {literature.title[:50]}...")
                    scihub_success = self.download_from_scihub(literature)
                    if scihub_success:
                        return True

                # 策略2：Europe PMC 浏览器保底（放在 Sci-Hub 之后、OA 之前）
                browser_fallback_success = self._download_europepmc_browser_fallback(literature)
                if browser_fallback_success:
                    return True

                # 策略3：使用 OA 直接链接
                self.classify_oa_status(literature)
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

                # 策略4：尝试其他替代PDF源
                alt_success = self._try_alternative_sources(literature)
                if alt_success:
                    return True

                # 所有策略均失败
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
        尝试使用替代PDF源下载（增强版）

        Args:
            literature: 文献对象

        Returns:
            是否下载成功
        """
        # 使用增强的替代源搜索
        alt_urls = self._enhanced_alternative_search(literature)

        # 按优先级尝试下载
        for source_name, pdf_url, priority in alt_urls:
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
                    logging.info(f"通过{source_name}下载成功 (优先级: {priority}): {literature.title[:50]}...")
                    return True
            except Exception as e:
                logging.warning(f"通过{source_name}下载失败: {e}")

        return False

    def _is_valid_pdf_url(self, url: str, timeout=10) -> bool:
        """验证PDF URL是否真实可访问"""
        # 检查缓存
        if url in self._url_validation_cache:
            return self._url_validation_cache[url]

        try:
            # 清理验证缓存如果太大
            if len(self._url_validation_cache) > self._max_validation_cache_size:
                self._url_validation_cache.clear()

            response = self.session.head(url, timeout=timeout, allow_redirects=True)
            if response.status_code == 200:
                content_type = response.headers.get('content-type', '').lower()
                if 'pdf' in content_type or url.endswith('.pdf'):
                    self._url_validation_cache[url] = True
                    return True
            elif response.status_code == 405:
                # HEAD方法不支持，尝试GET
                response = self.session.get(url, timeout=timeout, stream=True, allow_redirects=True)
                if response.status_code == 200:
                    self._url_validation_cache[url] = True
                    return True
        except Exception as e:
            logging.debug(f"URL验证失败 {url}: {e}")

        self._url_validation_cache[url] = False
        return False

    def _is_valid_downloaded_pdf(self, pdf_path: str) -> bool:
        """校验已下载文件是否为可打开的PDF。"""
        try:
            if not os.path.exists(pdf_path):
                return False

            file_size = os.path.getsize(pdf_path)
            if file_size <= 0:
                return False

            with open(pdf_path, 'rb') as f:
                header = f.read(5)
                if header != b'%PDF-':
                    return False

                tail_size = min(file_size, 2048)
                if file_size > tail_size:
                    f.seek(-tail_size, os.SEEK_END)
                else:
                    f.seek(0)
                tail = f.read()

            return b'%%EOF' in tail
        except Exception as e:
            logging.debug(f"PDF文件校验失败 {pdf_path}: {e}")
            return False

    def _finalize_downloaded_pdf(self, pdf_path: str, literature: Literature, pdf_url: str,
                                 success_message: str) -> bool:
        """统一校验并登记下载成功，避免把HTML或残缺文件误记为PDF。"""
        if not self._is_valid_downloaded_pdf(pdf_path):
            file_size = os.path.getsize(pdf_path) if os.path.exists(pdf_path) else 0
            logging.warning(f"下载文件校验失败，疑似非PDF或残缺文件: {pdf_path} ({file_size} bytes)")
            if os.path.exists(pdf_path):
                try:
                    os.remove(pdf_path)
                except Exception as e:
                    logging.debug(f"删除无效PDF失败 {pdf_path}: {e}")

            literature.pdf_downloaded = False
            literature.pdf_path = None
            literature.pdf_url = None
            return False

        literature.pdf_downloaded = True
        literature.pdf_path = pdf_path
        literature.pdf_url = pdf_url
        logging.info(success_message)
        return True

    def _enhanced_alternative_search(self, literature: Literature):
        """增强的替代PDF源搜索，带优先级排序和URL验证"""
        alt_sources = []

        # 1. DOAJ - 最高优先级
        if self.doaj_api and literature.doi:
            try:
                self._rate_limit_wait()
                doaj_result = self.doaj_api.search_article(literature.doi)
                if doaj_result and self._is_valid_pdf_url(doaj_result):
                    alt_sources.append(("doaj", doaj_result, 1.0))
            except Exception as e:
                logging.warning(f"DOAJ搜索失败: {e}")

        # 2. Europe PMC - 次高优先级
        if self.europe_pmc_api:
            try:
                self._rate_limit_wait()
                pmc_result = self.europe_pmc_api.search_article(literature.doi or literature.title)
                # search_article 返回 PDFSourceResult 对象，需取 .url 属性
                pmc_url = pmc_result.url if hasattr(pmc_result, 'url') else pmc_result
                if pmc_url and self._is_valid_pdf_url(pmc_url):
                    alt_sources.append(("europmc", pmc_url, 0.8))
            except Exception as e:
                logging.warning(f"Europe PMC搜索失败: {e}")

        # 3. PubMed Central - 使用 PDF 直链
        if literature.pmid:
            pmc_pdf_url = self._get_pmc_pdf_url(literature)
            if pmc_pdf_url:
                alt_sources.append(("pubmed_central", pmc_pdf_url, 0.9))

        # 4. Semantic Scholar OA URL
        if literature.open_access_pdf_url and self._is_valid_pdf_url(literature.open_access_pdf_url):
            alt_sources.append(("semantic_scholar", literature.open_access_pdf_url, 0.95))

        # 5. DOI直接解析
        if literature.doi:
            doi_url = f"https://doi.org/{literature.doi}"
            # 注意：DOI URL可能重定向，验证时需要考虑
            alt_sources.append(("doi_direct", doi_url, 0.6))

        # 按优先级排序
        alt_sources.sort(key=lambda x: x[2], reverse=True)
        return alt_sources

    def _get_site_specific_config(self, url: str) -> dict:
        """根据网站类型返回特定的配置"""
        # 严格限制网站：仅使用替代源，不直接下载
        strict_alternative_only = [
            'cell.com',
            'cellpress.com',
            'science.sciencemag.org',
            'sciencemag.org',
            'science.org',  # 扩展到science.org
            'nature.com',  # nature也需要特殊处理
        ]

        # 需要礼貌访问的网站（增加延迟和重试）
        polite_sites = {
            'nature.com': {'rate_limit': 10.0, 'timeout': 60, 'max_retries': 2, 'user_agent_rotation': True},
            'science.org': {'rate_limit': 10.0, 'timeout': 60, 'max_retries': 2, 'user_agent_rotation': True},
            'pnas.org': {'rate_limit': 6.0, 'timeout': 50, 'max_retries': 2, 'user_agent_rotation': True},
            'nejm.org': {'rate_limit': 8.0, 'timeout': 55, 'max_retries': 2, 'user_agent_rotation': True},
            'jama.com': {'rate_limit': 8.0, 'timeout': 55, 'max_retries': 2, 'user_agent_rotation': True},
        }

        # 中等限制网站
        moderate_sites = {
            'mdpi.com': {'rate_limit': 4.0, 'timeout': 45, 'max_retries': 3},
            'mdpi.org': {'rate_limit': 4.0, 'timeout': 45, 'max_retries': 3},
            'aacrjournals.org': {'rate_limit': 5.0, 'timeout': 45, 'max_retries': 2},
            'bmj.com': {'rate_limit': 5.0, 'timeout': 45, 'max_retries': 2},
            'oxfordjournals.org': {'rate_limit': 5.0, 'timeout': 45, 'max_retries': 2},
            'cambridge.org': {'rate_limit': 5.0, 'timeout': 45, 'max_retries': 2},
        }

        # 宽松网站
        easy_sites = {
            'biomedcentral.com': {'rate_limit': 2.0, 'timeout': 30, 'max_retries': 3},
            'springer.com': {'rate_limit': 2.5, 'timeout': 35, 'max_retries': 3},
            'plos.org': {'rate_limit': 1.5, 'timeout': 30, 'max_retries': 3},
            'europepmc.org': {'rate_limit': 2.5, 'timeout': 35, 'max_retries': 3},
            'arxiv.org': {'rate_limit': 1.0, 'timeout': 30, 'max_retries': 3},
            'frontiersin.org': {'rate_limit': 2.0, 'timeout': 35, 'max_retries': 3},
            'peerj.com': {'rate_limit': 1.5, 'timeout': 30, 'max_retries': 3},
        }

        url_lower = url.lower()

        # Europe PMC 后端直接下载 / 文章页：禁用 Range 分块，使用简单流式下载
        # europepmc.org/articles/?pdf=render 是 HTML 播放器，会被 _pick_best_fulltext_url 过滤
        # europepmc.org/articles/PMCxxxxxx 是文章 HTML 页，不支持 Range 请求
        if 'europepmc.org' in url_lower:
            return {
                'strategy': 'simple_stream',   # 标记：用简单流式下载，不发 Range 头
                'max_retries': 3,
                'rate_limit': 2.0,
                'timeout': 120,
                'skip_download': False,
            }

        # pmc.ncbi.nlm.nih.gov 的 /pdf/ 路径需要 JS PoW 挑战，无法直接下载，跳过
        if 'pmc.ncbi.nlm.nih.gov' in url_lower and '/pdf/' in url_lower:
            logging.warning(f"pmc.ncbi.nlm.nih.gov /pdf/ 路径需要 JS PoW 验证，跳过: {url_lower}")
            return {
                'strategy': 'alternative_only',
                'max_retries': 0,
                'skip_download': True,
                'reason': 'PMC /pdf/ 需要 JS PoW，请使用 Europe PMC 后端链接',
            }

        # 检查严格限制网站
        for site in strict_alternative_only:
            if site in url_lower:
                return {
                    'strategy': 'alternative_only',
                    'max_retries': 0,
                    'skip_download': True,
                    'reason': f'网站 {site} 严格限制，仅使用替代源'
                }

        # 检查礼貌访问网站
        for site, config in polite_sites.items():
            if site in url_lower:
                return {**config, 'strategy': 'polite'}

        # 检查中等限制网站
        for site, config in moderate_sites.items():
            if site in url_lower:
                return {**config, 'strategy': 'moderate'}

        # 检查宽松网站
        for site, config in easy_sites.items():
            if site in url_lower:
                return {**config, 'strategy': 'easy'}

        # 默认配置
        return {
            'strategy': 'standard',
            'max_retries': self.config.get("max_retries", 3),
            'rate_limit': self.config.get("rate_limit", 3.0),  # 从2.0增加到3.0，更保守
            'timeout': self.config.get("timeout", 45),  # 从30增加到45秒
            'skip_download': False
        }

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

                        return self._finalize_downloaded_pdf(
                            pdf_path,
                            literature,
                            pdf_url,
                            f"PDF大文件直接下载成功: {pdf_path}"
                        )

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
                    return self._finalize_downloaded_pdf(
                        pdf_path,
                        literature,
                        pdf_url,
                        f"PDF下载成功: {pdf_path}"
                    )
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

                return self._finalize_downloaded_pdf(
                    pdf_path,
                    literature,
                    pdf_url,
                    f"PDF简单下载成功: {pdf_path}"
                )
            else:
                logging.warning(f"简单下载失败，状态码: {response.status_code}")
                return False
        except Exception as e:
            logging.error(f"简单下载失败: {e}")
            return False

    def _download_simple_stream(self, pdf_url: str, literature: Literature, timeout: int = 120) -> bool:
        """
        简单流式下载，不发送 Range 头。

        适用于 europepmc.org 等会在收到 Range 请求时断开连接的站点。
        下载完成后用 _finalize_downloaded_pdf 做 PDF 魔数校验。
        """
        safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)[:50]
        pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}.pdf"
        pdf_path = os.path.join(self.download_dir, pdf_filename)

        for attempt in range(3):
            try:
                self._rate_limit_wait()
                logging.info(f"简单流式下载 (尝试 {attempt + 1}/3): {pdf_url}")

                response = self.session.get(
                    pdf_url,
                    timeout=timeout,
                    stream=True,
                    allow_redirects=True,
                )

                if response.status_code != 200:
                    logging.warning(f"下载失败，状态码: {response.status_code}")
                    continue

                content_type = response.headers.get('content-type', '').lower()
                content_length = int(response.headers.get('content-length', 0))
                logging.info(f"Content-Type: {content_type}, Content-Length: {content_length / 1024:.1f} KB")

                # 内容过小或明显是 HTML，跳过
                if content_length and content_length < 10 * 1024:
                    logging.warning(f"响应内容过小 ({content_length} bytes)，疑似非 PDF，跳过")
                    continue
                if 'text/html' in content_type and content_length and content_length < 50 * 1024:
                    logging.warning(f"响应为 HTML 页面，跳过")
                    continue

                os.makedirs(os.path.dirname(pdf_path) or '.', exist_ok=True)
                if os.path.exists(pdf_path):
                    try:
                        os.remove(pdf_path)
                    except Exception:
                        pass

                with open(pdf_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)

                return self._finalize_downloaded_pdf(
                    pdf_path, literature, pdf_url,
                    f"简单流式下载成功: {pdf_path}"
                )

            except requests.exceptions.ConnectionError as e:
                logging.warning(f"连接错误，尝试 {attempt + 1}/3: {e}")
            except requests.exceptions.Timeout:
                logging.warning(f"下载超时，尝试 {attempt + 1}/3")
            except Exception as e:
                logging.error(f"简单流式下载异常，尝试 {attempt + 1}/3: {e}")

        logging.error(f"简单流式下载失败，已达最大重试次数: {pdf_url}")
        return False

    def _download_europepmc_browser_fallback(self, literature: Literature) -> bool:
        """
        Europe PMC 浏览器级保底下载。

        设计原则：
          - 只作为最后保底策略
          - 单并发（Semaphore=1），避免多浏览器实例压垮系统
          - 额外限频，避免对 Europe PMC 页面产生高频访问
          - 按真实用户路径进入文章页，点击 “Open PDF” 触发浏览器下载
        """
        if not self.config.get("enable_browser_fallback", True):
            return False

        if not literature.pmid:
            logging.debug("文献无 PMID，跳过 Europe PMC 浏览器保底")
            return False

        pmcid = self._normalize_pmcid(self._resolve_pmcid(literature.pmid))
        if not pmcid:
            logging.debug(f"无法解析 PMCID，跳过 Europe PMC 浏览器保底: PMID={literature.pmid}")
            return False

        article_url = self._build_europepmc_article_url(pmcid)
        if not article_url:
            return False

        try:
            from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
        except Exception as e:
            logging.warning(f"Playwright 不可用，跳过 Europe PMC 浏览器保底: {e}")
            return False

        acquire_timeout = self.config.get("browser_fallback_acquire_timeout", 5)
        if not self._browser_fallback_semaphore.acquire(timeout=acquire_timeout):
            logging.warning("Europe PMC 浏览器保底并发槽位忙，跳过本次尝试")
            return False

        try:
            min_interval = float(self.config.get("browser_fallback_min_interval", 5.0))
            with self._browser_fallback_lock:
                elapsed = time.time() - self._last_browser_fallback_time
                wait_time = max(0.0, min_interval - elapsed)
                if wait_time > 0:
                    logging.info(f"Europe PMC 浏览器保底限频等待: {wait_time:.2f} 秒")
                    sleep(wait_time)
                self._last_browser_fallback_time = time.time()

            safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)[:50]
            pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}_browser.pdf"
            pdf_path = os.path.join(self.download_dir, pdf_filename)

            timeout_ms = int(self.config.get("browser_fallback_timeout_ms", 60000))
            headless = bool(self.config.get("browser_fallback_headless", True))
            user_agent = self.config.get(
                "browser_fallback_user_agent",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            )

            self._rate_limit_wait()
            logging.info(f"Europe PMC 浏览器保底使用 PMCID: {pmcid}")
            logging.info(f"尝试 Europe PMC 浏览器保底下载: {article_url}")

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=headless)
                context = browser.new_context(
                    user_agent=user_agent,
                    accept_downloads=True,
                )
                page = context.new_page()

                try:
                    page.goto(article_url, timeout=timeout_ms)
                    page.wait_for_load_state("networkidle", timeout=timeout_ms)

                    pdf_link = page.get_by_role("link", name=re.compile("open pdf", re.I))
                    if pdf_link.count() == 0:
                        pdf_link = page.locator("text=/open pdf/i")

                    if pdf_link.count() == 0:
                        logging.warning(f"Europe PMC 页面未找到 Open PDF 按钮: {article_url}")
                        return False

                    with page.expect_download(timeout=timeout_ms) as download_info:
                        pdf_link.first.click()

                    download = download_info.value

                    os.makedirs(os.path.dirname(pdf_path) or ".", exist_ok=True)
                    if os.path.exists(pdf_path):
                        try:
                            os.remove(pdf_path)
                        except Exception:
                            pass

                    download.save_as(pdf_path)
                finally:
                    try:
                        context.close()
                    finally:
                        browser.close()

            success = self._finalize_downloaded_pdf(
                pdf_path,
                literature,
                article_url,
                f"Europe PMC 浏览器保底下载成功: {pdf_path}",
            )

            if self.success_tracker:
                self.success_tracker.record_attempt(
                    strategy="europmc_browser",
                    success=success,
                    response_time=0.0,
                    journal=literature.journal,
                )

            return success

        except PlaywrightTimeoutError:
            logging.warning(f"Europe PMC 浏览器保底超时: {article_url}")
            return False
        except Exception as e:
            logging.warning(f"Europe PMC 浏览器保底失败: {e}")
            return False
        finally:
            self._browser_fallback_semaphore.release()

    def _download_pmc_pdf(self, pdf_url: str, literature: Literature) -> bool:
        """
        PMC 专用 PDF 下载方法。

        PMC 的 /pdf/ 路径返回 1817 字节小页面的原因：
          1. 未携带文章页访问时设置的 Session Cookie
          2. 分块下载发送的 Range 头使服务器返回 206 + 同一个小响应
        解决方法：
          1. 先 GET 文章 HTML 页，让 PMC 设置 Session Cookie
          2. 使用浏览器标准 Accept 头（不带 application/pdf）
          3. 不发 Range 头，直接流式下载完整文件
        """
        safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)
        safe_title = safe_title[:50]
        pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}.pdf"
        pdf_path = os.path.join(self.download_dir, pdf_filename)

        # 从 PDF URL 推断文章页 URL：
        # https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/pdf/ → /articles/PMC12345/
        article_url = re.sub(r'/pdf/.*$', '/', pdf_url)

        browser_headers = {
            'User-Agent': (
                'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/124.0.0.0 Safari/537.36'
            ),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
        }

        for attempt in range(3):
            try:
                self._rate_limit_wait()

                # 步骤1：预热 Cookie（访问文章 HTML 页）
                logging.info(f"PMC 预热 Cookie: {article_url}")
                warm = self.session.get(
                    article_url,
                    headers=browser_headers,
                    timeout=20,
                    allow_redirects=True,
                )
                if warm.status_code not in (200, 301, 302):
                    logging.warning(f"PMC 文章页访问失败 ({warm.status_code})，跳过 Cookie 预热")

                self._rate_limit_wait()

                # 步骤2：下载 PDF（携带 Referer + Cookie，不发 Range 头）
                pdf_headers = {
                    **browser_headers,
                    'Accept': 'application/pdf,*/*;q=0.9',
                    'Referer': article_url,
                }
                logging.info(f"PMC 流式下载 PDF: {pdf_url}")
                response = self.session.get(
                    pdf_url,
                    headers=pdf_headers,
                    timeout=120,
                    stream=True,
                    allow_redirects=True,
                )

                if response.status_code != 200:
                    logging.warning(
                        f"PMC PDF 下载失败，状态码: {response.status_code}，"
                        f"尝试 {attempt + 1}/3"
                    )
                    continue

                content_type = response.headers.get('content-type', '')
                content_length = int(response.headers.get('content-length', 0))
                logging.info(
                    f"PMC 响应 Content-Type: {content_type}, "
                    f"Content-Length: {content_length / 1024 / 1024:.2f} MB"
                )

                # 内容类型或大小异常时跳过（避免保存 HTML 页面）
                if content_length and content_length < 10 * 1024:
                    logging.warning(
                        f"PMC 响应内容过小 ({content_length} bytes)，"
                        f"疑似 HTML 页面而非 PDF，跳过"
                    )
                    continue

                os.makedirs(os.path.dirname(pdf_path) or '.', exist_ok=True)
                if os.path.exists(pdf_path):
                    try:
                        os.remove(pdf_path)
                    except Exception:
                        pass

                with open(pdf_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)

                return self._finalize_downloaded_pdf(
                    pdf_path, literature, pdf_url,
                    f"PMC PDF 下载成功: {pdf_path}"
                )

            except requests.exceptions.Timeout:
                logging.warning(f"PMC 下载超时，尝试 {attempt + 1}/3")
            except requests.exceptions.ConnectionError as e:
                logging.warning(f"PMC 连接错误，尝试 {attempt + 1}/3: {e}")
            except Exception as e:
                logging.error(f"PMC 下载异常，尝试 {attempt + 1}/3: {e}")

        logging.error(f"PMC PDF 下载失败，已达最大重试次数: {pdf_url}")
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

        # 对于严格限制的网站，仅使用替代源
        if site_config.get('skip_download') or site_config.get('strategy') == 'alternative_only':
            logging.warning(f"网站限制策略跳过直接下载: {pdf_url}")
            self.update_download_stat('skipped_downloads')
            return False

        # Europe PMC 等不支持 Range 请求的站点，使用简单流式下载
        if site_config.get('strategy') == 'simple_stream':
            return self._download_simple_stream(pdf_url, literature, site_config['timeout'])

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
                    # 超时后增加超时时间
                    wait_time = retry_delay * (2 ** attempt)
                    logging.info(f"超时，等待 {wait_time} 秒后重试（增加超时时间）...")
                    sleep(wait_time)
                else:
                    logging.error(f"请求超时，达到最大重试次数: {literature.title[:50]}...")
                    self.update_download_stat('failed_downloads')
                    return False
            except requests.exceptions.HTTPError as e:
                if e.response.status_code == 403:
                    logging.warning(f"403禁止访问，尝试备用方案: {pdf_url}")
                    return self._handle_403_error(pdf_url, literature)
                elif e.response.status_code == 404:
                    logging.warning(f"404文件不存在: {pdf_url}")
                    self.update_download_stat('failed_downloads')
                    return False
                else:
                    logging.error(f"HTTP错误 {e.response.status_code}: {pdf_url}")
                    self.update_download_stat('failed_downloads')
                    return False
            except Exception as e:
                error_str = str(e)
                logging.error(f"PDF下载失败 (尝试 {attempt + 1}/{max_retries}): {error_str}")
                if attempt >= max_retries - 1:
                    self.update_download_stat('failed_downloads')
                    return False

        return False

    
    def _handle_403_error(self, pdf_url: str, literature: Literature) -> bool:
        """处理403错误的增强策略"""
        logging.warning(f"处理403错误: {pdf_url}")

        # 策略1：更换用户代理
        user_agents = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Academic-Paper-Downloader/1.0 (mailto:research@university.edu)',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.1.1 Safari/605.1.15'
        ]

        for ua in user_agents:
            try:
                headers = {'User-Agent': ua}
                response = self.session.get(pdf_url, headers=headers, timeout=30, stream=True, allow_redirects=True)
                if response.status_code == 200:
                    # 创建安全的文件名
                    safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)
                    safe_title = safe_title[:50]
                    pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}_alt.pdf"
                    pdf_path = os.path.join(self.download_dir, pdf_filename)

                    # 保存PDF
                    os.makedirs(os.path.dirname(pdf_path), exist_ok=True)
                    with open(pdf_path, 'wb') as f:
                        for chunk in response.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)

                    return self._finalize_downloaded_pdf(
                        pdf_path,
                        literature,
                        pdf_url,
                        f"PDF备用方案下载成功(User-Agent轮换): {pdf_path}"
                    )
            except Exception as e:
                logging.debug(f"User-Agent轮换失败: {e}")
                continue

        # 策略2：尝试文本化服务（针对特定网站）
        if 'cell.com' in pdf_url or 'cellpress.com' in pdf_url:
            textise_url = pdf_url.replace('/pdf/', '/pdf/named/').replace('.pdf', '/main.pdf')
            try:
                response = self.session.get(textise_url, timeout=30, stream=True, allow_redirects=True)
                if response.status_code == 200:
                    safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)
                    safe_title = safe_title[:50]
                    pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}_textise.pdf"
                    pdf_path = os.path.join(self.download_dir, pdf_filename)

                    os.makedirs(os.path.dirname(pdf_path), exist_ok=True)
                    with open(pdf_path, 'wb') as f:
                        for chunk in response.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)

                    return self._finalize_downloaded_pdf(
                        pdf_path,
                        literature,
                        textise_url,
                        f"PDF备用方案下载成功(文本化服务): {pdf_path}"
                    )
            except Exception as e:
                logging.debug(f"文本化服务失败: {e}")

        # 策略3：强制使用替代PDF源
        return self._force_alternative_download(literature)

    def _force_alternative_download(self, literature: Literature) -> bool:
        """强制使用替代PDF源下载"""
        alt_sources = self._get_priority_pdf_sources(literature)

        for source_name, url, priority in alt_sources:
            try:
                # 使用更宽松的配置
                site_config = {
                    'max_retries': 2,
                    'rate_limit': 5.0,
                    'timeout': 60,
                    'skip_if_failed': False
                }

                # 直接下载
                if self._download_with_config(url, literature, site_config):
                    logging.info(f"强制替代源下载成功({source_name}, 优先级: {priority}): {url}")
                    return True
            except Exception as e:
                logging.warning(f"强制替代源下载失败 {source_name} {url}: {e}")

        # 最后保底：使用真实浏览器点击 Europe PMC 页面中的 Open PDF
        if self._download_europepmc_browser_fallback(literature):
            logging.info(f"Europe PMC 浏览器保底下载成功: {literature.title[:50]}...")
            return True

        return False

    def _get_priority_pdf_sources(self, literature: Literature):
        """获取优先级排序的PDF源（增强版，带URL验证和优先级）"""
        sources = []

        # 1. Semantic Scholar OA URL (最高优先级)
        if literature.open_access_pdf_url and self._is_valid_pdf_url(literature.open_access_pdf_url):
            sources.append(("semantic_scholar", literature.open_access_pdf_url, 0.95))

        # 2. PubMed Central - 使用 PDF 直链
        if literature.pmid:
            pmc_pdf_url = self._get_pmc_pdf_url(literature)
            if pmc_pdf_url:
                sources.append(("pubmed_central", pmc_pdf_url, 0.9))

        # 3. DOAJ
        if self.doaj_api and literature.doi:
            try:
                self._rate_limit_wait()
                doaj_url = self.doaj_api.search_article(literature.doi)
                if doaj_url and self._is_valid_pdf_url(doaj_url):
                    sources.append(("doaj", doaj_url, 0.8))
            except Exception as e:
                logging.warning(f"DOAJ搜索失败: {e}")

        # 4. Europe PMC
        if self.europe_pmc_api:
            try:
                self._rate_limit_wait()
                pmc_result = self.europe_pmc_api.search_article(literature.doi or literature.title)
                pmc_url = pmc_result.url if hasattr(pmc_result, 'url') else pmc_result
                if pmc_url and self._is_valid_pdf_url(pmc_url):
                    sources.append(("europmc", pmc_url, 0.7))
            except Exception as e:
                logging.warning(f"Europe PMC搜索失败: {e}")

        # 5. DOI直接解析
        if literature.doi:
            doi_url = f"https://doi.org/{literature.doi}"
            # DOI URL需要特殊处理，因为它可能重定向
            sources.append(("doi_direct", doi_url, 0.5))

        # 按优先级排序
        sources.sort(key=lambda x: x[2], reverse=True)
        return sources

    def _download_with_config(self, url: str, literature: Literature, config: dict) -> bool:
        """使用特定配置下载PDF"""
        try:
            self._rate_limit_wait()

            safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)
            safe_title = safe_title[:50]
            pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}_{config.get('suffix', 'alt')}.pdf"
            pdf_path = os.path.join(self.download_dir, pdf_filename)

            # 简单下载
            response = self.session.get(url, timeout=config['timeout'], stream=True, allow_redirects=True)
            if response.status_code == 200:
                os.makedirs(os.path.dirname(pdf_path), exist_ok=True)
                with open(pdf_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)

                return self._finalize_downloaded_pdf(
                    pdf_path,
                    literature,
                    url,
                    f"PDF配置下载成功: {pdf_path}"
                )
        except Exception as e:
            logging.warning(f"配置下载失败: {e}")

        return False

    def _extract_domain(self, url: str) -> str:
        """从URL中提取主域名"""
        try:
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
            # 方案1：尝试通过PubMed Central PDF直链获取
            if literature.pmid:
                pmc_pdf_url = self._get_pmc_pdf_url(literature)
                if pmc_pdf_url:
                    return self._download_direct_pdf(pmc_pdf_url, literature)

            # 方案2：尝试通过Europe PMC获取
            if self.europe_pmc_api:
                pmc_result = self.europe_pmc_api.search_article(literature.doi or literature.title)
                pmc_url = pmc_result.url if hasattr(pmc_result, 'url') else pmc_result
                if pmc_url:
                    return self._download_direct_pdf(pmc_url, literature)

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

                        return self._finalize_downloaded_pdf(
                            alt_path,
                            literature,
                            attempt_url,
                            f"PDF备用方案下载成功({source_name}): {alt_path}"
                        )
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

    def classify_literature_oa(self, results: Dict, check_unpaywall: bool = True,
                                timeout_per_paper: int = 30, max_retries: int = 2) -> Dict:
        """
        对检索结果进行OA分类（带超时处理和错误恢复）

        Args:
            results: 检索结果字典
            check_unpaywall: 是否通过Unpaywall API检查
            timeout_per_paper: 每篇文献处理的超时时间（秒）
            max_retries: 每篇文献的最大重试次数

        Returns:
            包含OA分类统计的字典
        """
        logging.info("开始OA分类")

        classification_stats = {
            "total": 0,
            "open_access": 0,
            "paywalled": 0,
            "unknown": 0,
            "failed": 0,  # 新增：处理失败的文献数
            "by_source": {
                "semantic_scholar": 0,
                "pubmed_central": 0,
                "unpaywall": 0
            }
        }

        # 处理PubMed文献
        pubmed_results = results.get("pubmed", [])
        total_papers = len(pubmed_results) + len(results.get("semantic_scholar", []))

        for idx, literature in enumerate(pubmed_results):
            classification_stats["total"] += 1

            # 进度报告
            if idx % 20 == 0:
                progress = (idx / total_papers) * 100
                logging.info(f"OA分类进度: {progress:.1f}% ({idx}/{total_papers})")

            # 带超时和重试的分类
            oa_status = self._classify_oa_with_timeout(
                literature, check_unpaywall, timeout_per_paper, max_retries
            )

            if oa_status == "failed":
                classification_stats["failed"] += 1
                continue

            classification_stats[oa_status] += 1

            # 统计OA来源
            if literature.oa_sources:
                for source in literature.oa_sources:
                    if source in classification_stats["by_source"]:
                        classification_stats["by_source"][source] += 1

        # 处理Semantic Scholar文献
        ss_results = results.get("semantic_scholar", [])
        for idx, literature in enumerate(ss_results):
            paper_idx = len(pubmed_results) + idx
            classification_stats["total"] += 1

            # 进度报告
            if paper_idx % 20 == 0:
                progress = (paper_idx / total_papers) * 100
                logging.info(f"OA分类进度: {progress:.1f}% ({paper_idx}/{total_papers})")

            # 带超时和重试的分类
            oa_status = self._classify_oa_with_timeout(
                literature, check_unpaywall, timeout_per_paper, max_retries
            )

            if oa_status == "failed":
                classification_stats["failed"] += 1
                continue

            classification_stats[oa_status] += 1

            # 统计OA来源
            if literature.oa_sources:
                for source in literature.oa_sources:
                    if source in classification_stats["by_source"]:
                        classification_stats["by_source"][source] += 1

        # 最终统计报告
        oa_percentage = (classification_stats["open_access"] / classification_stats["total"] * 100) if classification_stats["total"] > 0 else 0
        logging.info(f"OA分类完成: {classification_stats['total']}篇文献，"
                    f"OA文献: {classification_stats['open_access']}篇 ({oa_percentage:.1f}%)，"
                    f"失败: {classification_stats['failed']}篇")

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

    def export_literature_manifest(
        self,
        literature_list: List[Literature],
        output_path: str = None,
        query: str = "",
    ) -> str:
        """
        将待下载文献列表以 JSON 格式写入 txt 文件，供下载前核查。

        每条记录包含：
            - title        : 文献标题
            - doi          : DOI
            - source       : 来源数据库（PubMed / Semantic Scholar）
            - pdf_url      : 最优可用 PDF / 访问 URL
            - open_access_pdf_url : OA 直链（若有）
            - pmid         : PubMed ID（若有）
            - is_open_access : 是否 OA
            - journal      : 期刊名

        Args:
            literature_list : 待下载的 Literature 对象列表
            output_path     : 输出文件路径；若为 None，自动生成到下载目录
            query           : 检索意图（写入文件头，便于追溯）

        Returns:
            实际写入的文件路径
        """
        from datetime import datetime as _dt

        if output_path is None:
            ts = _dt.now().strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(
                self.download_dir, f"literature_manifest_{ts}.txt"
            )

        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

        def _best_url(lit: Literature) -> str:
            """按优先级选取最佳 PDF / 访问链接。"""
            if lit.doi:
                return f"https://sci-hub.se/{lit.doi}"
            if lit.open_access_pdf_url:
                return lit.open_access_pdf_url
            if lit.pdf_url:
                return lit.pdf_url
            if lit.doi:
                return f"https://doi.org/{lit.doi}"
            if lit.url:
                return lit.url
            if lit.pmid:
                return f"https://pubmed.ncbi.nlm.nih.gov/{lit.pmid}/"
            return ""

        records = []
        for lit in literature_list:
            records.append({
                "title": lit.title,
                "doi": lit.doi or "",
                "pmid": lit.pmid or "",
                "source": lit.source or "",
                "journal": lit.journal or "",
                "is_open_access": lit.is_open_access,
                "pdf_url": _best_url(lit),
                "open_access_pdf_url": lit.open_access_pdf_url or "",
            })

        payload = {
            "generated_at": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
            "query": query,
            "total": len(records),
            "has_doi": sum(1 for r in records if r["doi"]),
            "has_oa_url": sum(1 for r in records if r["open_access_pdf_url"]),
            "literature": records,
        }

        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        logging.info(f"文献清单已写入: {output_path}  ({len(records)} 篇)")
        return output_path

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

            # 步骤3：下载前生成文献清单
            if download_pdfs and all_papers:
                manifest_path = self.export_literature_manifest(
                    all_papers, query=query
                )
                result["manifest_path"] = manifest_path
                logging.info(f"下载清单已生成: {manifest_path}")

            # 步骤4：下载PDF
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