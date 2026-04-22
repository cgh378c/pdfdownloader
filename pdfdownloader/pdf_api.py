#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
PDF下载器API接口模块
提供统一的文献搜索、下载、OA分类和统计功能接口
"""

import os
import sys
import logging
import asyncio
from typing import Dict, List, Optional, Any, Union
from dataclasses import dataclass, field
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

# 添加当前目录到路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from robust_pdf_downloader import RobustUnifiedPDFDownloader
from pdfdownloaderbase import Literature


# ============== 自定义异常 ==============

class PDFDownloaderError(Exception):
    """PDF下载器基础异常"""
    pass


class SearchError(PDFDownloaderError):
    """搜索错误"""
    pass


class DownloadError(PDFDownloaderError):
    """下载错误"""
    pass


class TimeoutError(PDFDownloaderError):
    """超时错误"""
    pass


class NetworkError(PDFDownloaderError):
    """网络错误"""
    pass


class NotFoundError(PDFDownloaderError):
    """资源未找到"""
    pass


class ConfigError(PDFDownloaderError):
    """配置错误"""
    pass


# ============== 数据结构定义 ==============

@dataclass
class SearchResult:
    """搜索结果"""
    papers: List[Literature] = field(default_factory=list)
    total_count: int = 0
    success: bool = False
    error: Optional[str] = None
    search_time: float = 0.0
    sources: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict:
        """转换为字典"""
        return {
            "papers": [p.to_dict() if hasattr(p, 'to_dict') else str(p) for p in self.papers],
            "total_count": self.total_count,
            "success": self.success,
            "error": self.error,
            "search_time": self.search_time,
            "sources": self.sources
        }


@dataclass
class DownloadResult:
    """下载结果"""
    success: bool = False
    file_path: Optional[str] = None
    status: str = "pending"  # 'success', 'failed', 'timeout', 'skipped', 'alternative_used'
    error: Optional[str] = None
    alternative_sources: List[str] = field(default_factory=list)
    download_time: float = 0.0
    file_size: int = 0

    def to_dict(self) -> Dict:
        """转换为字典"""
        return {
            "success": self.success,
            "file_path": self.file_path,
            "status": self.status,
            "error": self.error,
            "alternative_sources": self.alternative_sources,
            "download_time": self.download_time,
            "file_size": self.file_size
        }


@dataclass
class OAStatus:
    """OA状态"""
    is_open_access: bool = False
    status: str = "unknown"  # 'open_access', 'paywalled', 'unknown'
    sources: List[str] = field(default_factory=list)
    pdf_url: Optional[str] = None

    def to_dict(self) -> Dict:
        """转换为字典"""
        return {
            "is_open_access": self.is_open_access,
            "status": self.status,
            "sources": self.sources,
            "pdf_url": self.pdf_url
        }


@dataclass
class Statistics:
    """统计信息"""
    total_downloads: int = 0
    successful_downloads: int = 0
    failed_downloads: int = 0
    skipped_downloads: int = 0
    success_rate: float = 0.0
    network_quality: str = "unknown"
    strategy_stats: Dict[str, Any] = field(default_factory=dict)
    download_stats: Dict[str, Any] = field(default_factory=dict)
    timestamp: str = ""

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now().isoformat()

    def to_dict(self) -> Dict:
        """转换为字典"""
        return {
            "total_downloads": self.total_downloads,
            "successful_downloads": self.successful_downloads,
            "failed_downloads": self.failed_downloads,
            "skipped_downloads": self.skipped_downloads,
            "success_rate": self.success_rate,
            "network_quality": self.network_quality,
            "strategy_stats": self.strategy_stats,
            "download_stats": self.download_stats,
            "timestamp": self.timestamp
        }


@dataclass
class APIResponse:
    """统一API响应格式"""
    success: bool = False
    data: Optional[Any] = None
    error: Optional[str] = None
    message: str = ""
    timestamp: str = ""

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now().isoformat()

    def to_dict(self) -> Dict:
        """转换为字典"""
        return {
            "success": self.success,
            "data": self.data,
            "error": self.error,
            "message": self.message,
            "timestamp": self.timestamp
        }


# ============== 核心API类 ==============

class PDFDownloaderAPI:
    """
    PDF下载器API接口

    提供统一的文献搜索、下载、OA分类和统计功能

    使用示例:
        >>> config = {"pdf_download_dir": "downloads", "ncbi_api_key": "your_key"}
        >>> api = PDFDownloaderAPI(config)
        >>> result = api.search("pancreatic tumor", max_results=10)
        >>> print(f"找到 {result.total_count} 篇文献")
    """

    def __init__(self, config: Dict[str, Any] = None):
        """
        初始化API

        Args:
            config: 配置字典，支持以下参数:
                - pdf_download_dir: PDF下载目录 (必需)
                - ncbi_api_key: NCBI API密钥 (推荐)
                - rate_limit: 请求速率限制，秒/请求 (默认: 2.0)
                - timeout: 请求超时时间，秒 (默认: 60)
                - max_retries: 最大重试次数 (默认: 3)
        """
        if config is None:
            config = {}

        # 设置默认配置
        self.config = {
            "pdf_download_dir": config.get("pdf_download_dir", "downloads"),
            "ncbi_api_key": config.get("ncbi_api_key", ""),
            "rate_limit": config.get("rate_limit", 2.0),
            "timeout": config.get("timeout", 60),
            "max_retries": config.get("max_retries", 3)
        }

        # 确保下载目录存在
        os.makedirs(self.config["pdf_download_dir"], exist_ok=True)

        # 初始化下载器
        try:
            self.downloader = RobustUnifiedPDFDownloader(self.config)
            logging.info("PDFDownloaderAPI 初始化成功")
        except Exception as e:
            logging.error(f"PDFDownloaderAPI 初始化失败: {e}")
            raise ConfigError(f"初始化失败: {e}")

    def search(self, query: str, max_results: int = 50,
               sources: List[str] = None) -> SearchResult:
        """
        搜索文献

        Args:
            query: 搜索关键词
            max_results: 最大返回结果数 (默认: 50)
            sources: 搜索源列表 ['pubmed', 'semantic_scholar'] (默认: 全部)

        Returns:
            SearchResult: 搜索结果对象

        Raises:
            SearchError: 搜索失败时抛出
        """
        import time
        start_time = time.time()

        try:
            logging.info(f"开始搜索: {query}, max_results={max_results}")

            # 执行搜索
            result = self.downloader.search_and_download(
                query=query,
                max_results=max_results,
                download_pdfs=False,
                classify_oa=False
            )

            search_results = result.get("search_results", {})
            pubmed_papers = search_results.get("pubmed", [])
            ss_papers = search_results.get("semantic_scholar", [])

            # 过滤源
            papers = []
            source_counts = {}

            if sources is None or "pubmed" in sources:
                papers.extend(pubmed_papers)
                source_counts["pubmed"] = len(pubmed_papers)

            if sources is None or "semantic_scholar" in sources:
                papers.extend(ss_papers)
                source_counts["semantic_scholar"] = len(ss_papers)

            search_time = time.time() - start_time

            return SearchResult(
                papers=papers,
                total_count=len(papers),
                success=True,
                search_time=search_time,
                sources=source_counts
            )

        except Exception as e:
            logging.error(f"搜索失败: {e}")
            return SearchResult(
                success=False,
                error=str(e),
                search_time=time.time() - start_time
            )

    def download_by_doi(self, doi: str) -> DownloadResult:
        """
        通过DOI下载PDF

        Args:
            doi: 文献DOI

        Returns:
            DownloadResult: 下载结果对象
        """
        return self._download_by_id(doi, "doi")

    def download_by_pmid(self, pmid: str) -> DownloadResult:
        """
        通过PMID下载PDF

        Args:
            pmid: PubMed ID

        Returns:
            DownloadResult: 下载结果对象
        """
        return self._download_by_id(pmid, "pmid")

    def _download_by_id(self, identifier: str, id_type: str) -> DownloadResult:
        """
        通过标识符下载PDF

        Args:
            identifier: 文献标识符
            id_type: 标识符类型 ('doi', 'pmid', 'ss_id')

        Returns:
            DownloadResult: 下载结果对象
        """
        import time
        start_time = time.time()

        try:
            logging.info(f"开始下载: {id_type}={identifier}")

            # 调用下载器的download_by_id方法
            success = self.downloader.download_by_id(identifier, id_type)

            download_time = time.time() - start_time

            if success:
                # 查找下载的文件
                download_dir = self.config["pdf_download_dir"]
                file_path = self._find_downloaded_file(identifier, download_dir)
                file_size = os.path.getsize(file_path) if file_path and os.path.exists(file_path) else 0

                return DownloadResult(
                    success=True,
                    file_path=file_path,
                    status="success",
                    download_time=download_time,
                    file_size=file_size
                )
            else:
                return DownloadResult(
                    success=False,
                    status="failed",
                    error="下载失败",
                    download_time=download_time
                )

        except Exception as e:
            logging.error(f"下载失败: {e}")
            return DownloadResult(
                success=False,
                status="failed",
                error=str(e),
                download_time=time.time() - start_time
            )

    def _find_downloaded_file(self, identifier: str, download_dir: str) -> Optional[str]:
        """查找下载的文件"""
        import re
        safe_id = re.sub(r'[^\w\-_.]', '_', identifier)

        for filename in os.listdir(download_dir):
            if safe_id in filename and filename.endswith('.pdf'):
                return os.path.join(download_dir, filename)

        return None

    def classify_oa(self, literature: Literature) -> OAStatus:
        """
        分类文献的OA状态

        Args:
            literature: 文献对象

        Returns:
            OAStatus: OA状态对象
        """
        try:
            status = self.downloader.classify_oa_status(literature, check_unpaywall=True)

            return OAStatus(
                is_open_access=(status == "open_access"),
                status=status,
                sources=literature.oa_sources if hasattr(literature, 'oa_sources') else [],
                pdf_url=literature.open_access_pdf_url if hasattr(literature, 'open_access_pdf_url') else None
            )

        except Exception as e:
            logging.error(f"OA分类失败: {e}")
            return OAStatus(
                is_open_access=False,
                status="unknown",
                sources=[]
            )

    def classify_oa_batch(self, papers: List[Literature]) -> List[OAStatus]:
        """
        批量分类文献的OA状态

        Args:
            papers: 文献列表

        Returns:
            List[OAStatus]: OA状态列表
        """
        results = []
        for paper in papers:
            result = self.classify_oa(paper)
            results.append(result)
        return results

    def get_statistics(self) -> Statistics:
        """
        获取下载统计信息

        Returns:
            Statistics: 统计信息对象
        """
        try:
            # 获取策略统计
            strategy_stats = self.downloader.get_success_statistics()

            # 获取下载统计
            download_stats = self.downloader.get_download_statistics()

            # 计算成功率
            total = download_stats.get("total_literature", 0)
            success = download_stats.get("successful_downloads", 0)
            failed = download_stats.get("failed_downloads", 0)
            skipped = download_stats.get("skipped_downloads", 0)
            success_rate = download_stats.get("download_success_rate", 0.0)

            # 获取网络质量
            network_quality = "unknown"
            if hasattr(self.downloader, 'network_monitor'):
                network_quality = self.downloader.network_monitor.get_quality_level()

            return Statistics(
                total_downloads=total,
                successful_downloads=success,
                failed_downloads=failed,
                skipped_downloads=skipped,
                success_rate=success_rate,
                network_quality=network_quality,
                strategy_stats=strategy_stats,
                download_stats=download_stats
            )

        except Exception as e:
            logging.error(f"获取统计信息失败: {e}")
            return Statistics()

    def batch_download(self, identifiers: List[Dict[str, str]]) -> List[DownloadResult]:
        """
        批量下载PDF

        Args:
            identifiers: 标识符列表，每个元素为 {"type": "doi/pmid", "id": "..."}

        Returns:
            List[DownloadResult]: 下载结果列表
        """
        results = []
        for item in identifiers:
            id_type = item.get("type", "doi")
            identifier = item.get("id", "")

            if not identifier:
                results.append(DownloadResult(
                    success=False,
                    status="skipped",
                    error="标识符为空"
                ))
                continue

            result = self._download_by_id(identifier, id_type)
            results.append(result)

        return results

    def search_and_download(self, query: str, max_results: int = 50,
                            download_oa_only: bool = True) -> Dict[str, Any]:
        """
        搜索并下载文献

        Args:
            query: 搜索关键词
            max_results: 最大返回结果数
            download_oa_only: 是否只下载OA文献

        Returns:
            Dict: 包含搜索结果、下载结果和统计信息的字典
        """
        try:
            logging.info(f"开始搜索并下载: {query}")

            result = self.downloader.search_and_download(
                query=query,
                max_results=max_results,
                download_pdfs=True,
                classify_oa=True
            )

            return {
                "success": result.get("success", False),
                "search_results": result.get("search_results", {}),
                "oa_statistics": result.get("oa_statistics", {}),
                "download_stats": result.get("download_stats", {}),
                "strategy_stats": result.get("strategy_stats", {}),
                "download_statistics": result.get("download_statistics", {})
            }

        except Exception as e:
            logging.error(f"搜索并下载失败: {e}")
            return {
                "success": False,
                "error": str(e)
            }

    def close(self):
        """关闭API，释放资源"""
        logging.info("PDFDownloaderAPI 关闭")


# ============== 异步API类 ==============

class AsyncPDFDownloaderAPI:
    """
    异步PDF下载器API

    提供异步操作支持，适用于高并发场景
    """

    def __init__(self, config: Dict[str, Any] = None, max_workers: int = 5):
        """
        初始化异步API

        Args:
            config: 配置字典
            max_workers: 最大工作线程数
        """
        self.api = PDFDownloaderAPI(config)
        self.executor = ThreadPoolExecutor(max_workers=max_workers)

    async def search(self, query: str, max_results: int = 50) -> SearchResult:
        """异步搜索文献"""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            self.executor,
            self.api.search,
            query,
            max_results
        )

    async def download_by_doi(self, doi: str) -> DownloadResult:
        """异步通过DOI下载"""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            self.executor,
            self.api.download_by_doi,
            doi
        )

    async def download_by_pmid(self, pmid: str) -> DownloadResult:
        """异步通过PMID下载"""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            self.executor,
            self.api.download_by_pmid,
            pmid
        )

    async def batch_download(self, identifiers: List[Dict[str, str]]) -> List[DownloadResult]:
        """异步批量下载"""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            self.executor,
            self.api.batch_download,
            identifiers
        )

    async def search_and_download(self, query: str, max_results: int = 50) -> Dict[str, Any]:
        """异步搜索并下载"""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            self.executor,
            self.api.search_and_download,
            query,
            max_results
        )

    def close(self):
        """关闭异步API"""
        self.executor.shutdown(wait=True)
        self.api.close()


# ============== 便捷函数 ==============

def create_api(config: Dict[str, Any] = None) -> PDFDownloaderAPI:
    """
    创建API实例的便捷函数

    Args:
        config: 配置字典

    Returns:
        PDFDownloaderAPI: API实例
    """
    return PDFDownloaderAPI(config)


def create_async_api(config: Dict[str, Any] = None, max_workers: int = 5) -> AsyncPDFDownloaderAPI:
    """
    创建异步API实例的便捷函数

    Args:
        config: 配置字典
        max_workers: 最大工作线程数

    Returns:
        AsyncPDFDownloaderAPI: 异步API实例
    """
    return AsyncPDFDownloaderAPI(config, max_workers)


# ============== 测试代码 ==============

if __name__ == "__main__":
    # 配置日志
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s'
    )

    # 测试配置
    config = {
        "pdf_download_dir": "api_test_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0,
        "timeout": 60
    }

    print("=" * 60)
    print("PDF下载器API测试")
    print("=" * 60)

    # 创建API实例
    api = PDFDownloaderAPI(config)

    # 测试搜索
    print("\n[测试1] 搜索文献...")
    search_result = api.search("pancreatic tumor", max_results=5)
    print(f"搜索成功: {search_result.success}")
    print(f"找到文献: {search_result.total_count} 篇")
    print(f"搜索耗时: {search_result.search_time:.2f}秒")
    print(f"来源统计: {search_result.sources}")

    # 测试OA分类
    if search_result.papers:
        print("\n[测试2] OA分类...")
        paper = search_result.papers[0]
        oa_status = api.classify_oa(paper)
        print(f"文献: {paper.title[:50]}...")
        print(f"OA状态: {oa_status.status}")
        print(f"OA来源: {oa_status.sources}")

    # 测试统计
    print("\n[测试3] 获取统计信息...")
    stats = api.get_statistics()
    print(f"总下载数: {stats.total_downloads}")
    print(f"成功下载: {stats.successful_downloads}")
    print(f"成功率: {stats.success_rate:.2%}")
    print(f"网络质量: {stats.network_quality}")

    print("\n" + "=" * 60)
    print("测试完成")
    print("=" * 60)

    # 关闭API
    api.close()
