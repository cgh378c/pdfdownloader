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

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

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
        """
        self.config = config or {}

        # 初始化搜索组件
        self._init_search_components()

        # 初始化PDF下载组件
        self._init_pdf_components()

        logging.info("健壮版统一PDF下载器初始化完成")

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
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
            "Accept": "application/pdf,application/json,*/*",
        })

        # 加载PDF下载方法
        self._init_pdf_methods()

    def _init_pdf_methods(self):
        """初始化PDF下载方法，从原PDFDownloader复制关键逻辑"""
        # 缓存管理
        self.cache_file = os.path.join(self.download_dir, "pdf_url_cache.json")
        self._url_cache = {}
        self._load_cache()

        # 简单的速率限制
        self.rate_limit = self.config.get("rate_limit", 2.0)
        self._last_request_time = 0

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

    def _rate_limit_wait(self):
        """简单的速率限制"""
        current_time = time.time()
        time_diff = current_time - self._last_request_time
        if time_diff < self.rate_limit:
            sleep(self.rate_limit - time_diff)
        self._last_request_time = time.time()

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

        try:
            # 进行OA分类
            self.classify_oa_status(literature)

            # 如果是OA文献，尝试下载
            if literature.is_open_access and literature.open_access_pdf_url:
                return self._download_direct_pdf(literature.open_access_pdf_url, literature)
            else:
                logging.warning(f"非OA文献或缺少PDF链接，下载失败: {literature.title[:50]}...")
                return False

        except Exception as e:
            logging.error(f"PDF下载出错: {e}")
            return False

    def _download_direct_pdf(self, pdf_url: str, literature: Literature) -> bool:
        """
        直接下载PDF文件

        Args:
            pdf_url: PDF URL
            literature: 文献对象

        Returns:
            是否下载成功
        """
        try:
            self._rate_limit_wait()

            # 创建安全的文件名
            safe_title = re.sub(r'[^\w\-_\. ]', '_', literature.title)
            safe_title = safe_title[:50]  # 限制文件名长度
            pdf_filename = f"{safe_title}_{literature.pmid or literature.doi or 'unknown'}.pdf"
            pdf_path = os.path.join(self.download_dir, pdf_filename)

            response = self.session.get(pdf_url, timeout=30, stream=True)
            if response.status_code == 200:
                with open(pdf_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        f.write(chunk)

                literature.pdf_downloaded = True
                literature.pdf_path = pdf_path
                literature.pdf_url = pdf_url

                # 保存到缓存
                cache_key = f"{literature.pmid or literature.doi or literature.title}"
                self._url_cache[cache_key] = pdf_url
                self._save_cache()

                logging.info(f"PDF下载成功: {pdf_path}")
                return True
            else:
                logging.warning(f"PDF下载失败，状态码: {response.status_code}")
                return False

        except Exception as e:
            logging.error(f"PDF下载失败: {e}")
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
            # 步骤1：执行检索
            search_results = self.search_by_intent(query, max_results=max_results)
            result["search_results"] = search_results

            # 步骤2：OA分类
            if classify_oa:
                oa_stats = self.classify_literature_oa(search_results)
                result["oa_statistics"] = oa_stats

            # 步骤3：下载PDF
            if download_pdfs:
                download_stats = {"success": 0, "failed": 0}

                # 获取所有文献
                all_papers = search_results.get("pubmed", []) + search_results.get("semantic_scholar", [])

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

        return result