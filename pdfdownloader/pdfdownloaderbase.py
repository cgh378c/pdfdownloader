#!/usr/bin/env python
"""
肿瘤免疫指标数据库文献下载器 - 第一部分：检索句生成
根据用户给定的检索意图，利用LLM生成PubMed和Semantic Scholar检索句
"""

import os
import requests
import time
import random
from openai import AzureOpenAI
from typing import Dict, Tuple, List, Optional, Any
import json
import xml.etree.ElementTree as ET
from datetime import datetime
from dataclasses import dataclass
import logging
from time import sleep
import re
import hashlib
from urllib.parse import urlparse
import threading

# Azure OpenAI配置
AZURE_OPENAI_CONFIG = {
    "endpoint": "https://athena13.openai.azure.com/",
    "model_name": "gpt-5",
    "deployment": "gpt-5",
    "subscription_key": os.environ.get("AZURE_OPENAI_API_KEY", "As71bnQt4E6fzidPariVr5VcJkChJhYuTaQpq1R5Bg2qZUXMz9mGJQQJ99BHACHYHv6XJ3w3AAABACOGq2ud"),
    "api_version": "2024-12-01-preview"
}

# 添加配置验证
if not AZURE_OPENAI_CONFIG["subscription_key"]:
    logging.warning("Azure OpenAI API key未配置，将使用备用检索策略")
    # 可以在这里设置一个标志，避免重复调用失败的API

# 配置日志级别为DEBUG以查看详细日志
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),  # 输出到控制台
        logging.FileHandler('pdf_downloader_debug.log', encoding='utf-8')  # 输出到文件
    ]
)

# API配置
PUBMED_API_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
SEMANTIC_SCHOLAR_API_URL = os.getenv(
    "SEMANTICSCHOLAR_SEARCH_URL",
    "https://api.semanticscholar.org/graph/v1/paper/search"
)
SEMANTIC_SCHOLAR_API_KEY = os.getenv(
    "SEMANTICSCHOLAR_ACCESS_KEY",
    "mWYykOmadM3V4ojt2Fbh91nSlx1C5d9Z4mTTc6sB"
)

# Semantic Scholar API配置说明：
# 1. 注册API key：访问 https://www.semanticscholar.org/product/api
# 2. 选择适合的计划：
#    - 免费版：每月100次请求
#    - 专业版：每月10,000次请求
# 3. 获取API key后，可以通过以下方式配置：
#    - 环境变量：SEMANTICSCHOLAR_ACCESS_KEY
#    - 代码配置：在UnifiedLiteratureSearcher中传入semantic_scholar_api_key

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
            "pdf_path": self.pdf_path
        }

    @classmethod
    def from_dict(cls, data: Dict) -> 'Literature':
        """从字典创建Literature对象"""
        return cls(**data)


class BaseLiteratureSearcher:
    """文献检索基类"""

    def __init__(self, api_key: Optional[str] = None, rate_limit: float = 1.0, max_retries: int = 3):
        """
        初始化检索器

        Args:
            api_key: API密钥
            rate_limit: 请求间隔时间（秒）
            max_retries: 最大重试次数
        """
        self.api_key = api_key
        self.session = requests.Session()
        if api_key:
            self.session.headers.update({"Authorization": f"Bearer {api_key}"})
        self.rate_limit = rate_limit
        self.rate_limiter = RateLimiter(rate_limit)
        self.max_retries = max_retries
        self._last_request_time = 0

    def search(self, query: str, max_results: int = 50, **kwargs) -> List[Literature]:
        """
        执行文献检索

        Args:
            query: 检索句
            max_results: 最大返回结果数
            **kwargs: 其他检索参数

        Returns:
            Literature对象列表
        """
        raise NotImplementedError

    def _rate_limit_wait(self):
        """执行请求频率控制"""
        current_time = time.time()
        time_since_last_request = current_time - self._last_request_time
        if time_since_last_request < self.rate_limit:
            sleep_time = self.rate_limit - time_since_last_request
            sleep(sleep_time)
        self._last_request_time = time.time()

    def _make_request(self, url: str, params: Dict = None, headers: Dict = None,
                     retry_count: int = 0) -> Dict:
        """
        发送HTTP请求并处理错误和重试

        Args:
            url: 请求URL
            params: 请求参数
            headers: 请求头
            retry_count: 当前重试次数

        Returns:
            响应的JSON数据
        """
        # 执行频率控制
        self.rate_limiter.wait()

        try:
            response = self.session.get(url, params=params, headers=headers, timeout=30)

            # 处理速率限制（429错误）
            if response.status_code == 429:
                if retry_count < self.max_retries:
                    # 计算重试等待时间（指数退避）
                    wait_time = (2 ** retry_count) * self.rate_limit + random.uniform(0, 1)
                    logging.warning(f"触发速率限制，等待 {wait_time:.2f} 秒后重试...")
                    sleep(wait_time)
                    return self._make_request(url, params, headers, retry_count + 1)
                else:
                    logging.error(f"达到最大重试次数，请求失败: {url}")
                    return {}

            # 处理其他HTTP错误
            response.raise_for_status()
            return response.json()

        except requests.exceptions.HTTPError as e:
            if response.status_code == 401:
                logging.error(f"API认证失败: {str(e)}")
                return {}
            elif response.status_code == 403:
                if retry_count < self.max_retries:
                    wait_time = (2 ** retry_count) * self.rate_limit + random.uniform(0, 2)
                    logging.warning(f"403权限不足，等待 {wait_time:.2f} 秒后重试...")
                    sleep(wait_time)
                    return self._make_request(url, params, headers, retry_count + 1)
                else:
                    logging.error(f"403权限不足，达到最大重试次数: {str(e)}")
                    return {}
            elif response.status_code >= 500:
                # 服务器错误，可以重试
                if retry_count < self.max_retries:
                    wait_time = (2 ** retry_count) * self.rate_limit
                    logging.warning(f"服务器错误，等待 {wait_time:.2f} 秒后重试...")
                    sleep(wait_time)
                    return self._make_request(url, params, headers, retry_count + 1)
                else:
                    logging.error(f"服务器错误，达到最大重试次数: {str(e)}")
                    return {}
            else:
                logging.error(f"HTTP错误: {str(e)}")
                return {}

        except requests.exceptions.ConnectionError as e:
            if retry_count < self.max_retries:
                wait_time = (2 ** retry_count) * self.rate_limit
                logging.warning(f"连接错误，等待 {wait_time:.2f} 秒后重试...")
                sleep(wait_time)
                return self._make_request(url, params, headers, retry_count + 1)
            else:
                logging.error(f"连接错误，达到最大重试次数: {str(e)}")
                return {}

        except requests.exceptions.Timeout as e:
            if retry_count < self.max_retries:
                wait_time = (2 ** retry_count) * self.rate_limit
                logging.warning(f"请求超时，等待 {wait_time:.2f} 秒后重试...")
                sleep(wait_time)
                return self._make_request(url, params, headers, retry_count + 1)
            else:
                logging.error(f"请求超时，达到最大重试次数: {str(e)}")
                return {}

        except requests.exceptions.RequestException as e:
            logging.error(f"请求失败: {str(e)}")
            return {}
        except json.JSONDecodeError as e:
            logging.error(f"JSON解析失败: {str(e)}")
            return {}

    def _parse_literature(self, raw_data: Any) -> Literature:
        """将原始数据解析为Literature对象"""
        raise NotImplementedError


class PubMedSearcher(BaseLiteratureSearcher):
    """PubMed文献检索器"""

    def __init__(self, api_key: Optional[str] = None):
        # PubMed官方建议的请求频率：每秒3-4个请求（有API key）
        # 没有API key的情况下建议更保守的频率控制
        rate_limit = 0.5 if api_key else 1.0
        super().__init__(api_key, rate_limit=rate_limit)
        self.base_url = PUBMED_API_BASE
        # PubMed使用API key可以提高请求限制
        self.api_key = api_key or os.environ.get("NCBI_API_KEY","487487800074f514b0b023a362ba8caab408")

    def search(self, query: str, max_results: int = 50, **kwargs) -> List[Literature]:
        """
        在PubMed中检索文献

        Args:
            query: PubMed格式的检索句
            max_results: 最大返回结果数
            **kwargs: 其他检索参数（如retmax, sort等）

        Returns:
            Literature对象列表
        """
        # 首先获取PMID列表
        pmids = self._search_pmids(query, max_results, **kwargs)

        if not pmids:
            logging.warning(f"PubMed搜索未找到结果: {query}")
            return []

        # 然后获取详细信息
        literature_list = []
        for pmid_batch in self._batch_pmids(pmids, batch_size=20):
            batch_literatures = self._fetch_details(pmid_batch)
            literature_list.extend(batch_literatures)

        return literature_list[:max_results]

    def _search_pmids(self, query: str, max_results: int, **kwargs) -> List[str]:
        """搜索获取PMID列表"""
        params = {
            "db": "pubmed",
            "term": query,
            "retmode": "json",
            "retmax": min(max_results, 10000),  # PubMed单次最大返回10000
            "sort": kwargs.get("sort", "relevance")
        }

        if self.api_key:
            params["api_key"] = self.api_key

        # 添加日期范围过滤
        if "mindate" in kwargs:
            params["mindate"] = kwargs["mindate"]
        if "maxdate" in kwargs:
            params["maxdate"] = kwargs["maxdate"]

        response_data = self._make_request(
            f"{self.base_url}esearch.fcgi",
            params=params
        )

        idlist = response_data.get("esearchresult", {}).get("idlist", [])
        return [str(pmid) for pmid in idlist]

    def _fetch_details(self, pmids: List[str]) -> List[Literature]:
        """获取文献详细信息"""
        if not pmids:
            return []

        params = {
            "db": "pubmed",
            "id": ",".join(pmids),
            "retmode": "xml",
            "rettype": "abstract"
        }

        if self.api_key:
            params["api_key"] = self.api_key

        try:
            response = self.session.get(
                f"{self.base_url}efetch.fcgi",
                params=params,
                timeout=30
            )
            response.raise_for_status()

            # 解析XML
            root = ET.fromstring(response.content)
            literature_list = []

            for article in root.findall("PubmedArticle"):
                literature = self._parse_literature(article)
                if literature:
                    literature_list.append(literature)

            return literature_list

        except requests.exceptions.RequestException as e:
            logging.error(f"请求PubMed详情失败: {str(e)}")
            return []
        except ET.ParseError as e:
            logging.error(f"解析PubMed XML失败: {str(e)}")
            return []

    def _parse_literature(self, raw_data: ET.Element) -> Optional[Literature]:
        """将PubMed XML数据解析为Literature对象"""
        try:
            # raw_data 是 PubmedArticle Element
            medline_citation = raw_data.find("MedlineCitation")
            if medline_citation is None:
                return None

            article = medline_citation.find("Article")
            if article is None:
                return None

            # 提取标题
            title_elem = article.find("ArticleTitle")
            title = title_elem.text if title_elem is not None and title_elem.text else ""
            if not title:
                return None

            # 提取作者
            authors_list = []
            author_list = article.find("AuthorList")
            if author_list is not None:
                for author in author_list.findall("Author"):
                    last_name = ""
                    fore_name = ""

                    last_name_elem = author.find("LastName")
                    if last_name_elem is not None and last_name_elem.text:
                        last_name = last_name_elem.text

                    fore_name_elem = author.find("ForeName")
                    if fore_name_elem is not None and fore_name_elem.text:
                        fore_name = fore_name_elem.text

                    if last_name and fore_name:
                        authors_list.append(f"{last_name} {fore_name}")
                    elif last_name:
                        authors_list.append(last_name)

            # 提取摘要
            abstract = ""
            abstract_elem = article.find("Abstract")
            if abstract_elem is not None:
                abstract_text_parts = []
                for abstract_text in abstract_elem.findall("AbstractText"):
                    if abstract_text.text:
                        abstract_text_parts.append(abstract_text.text)
                abstract = " ".join(abstract_text_parts)

            # 提取期刊信息
            journal = ""
            journal_elem = article.find("Journal")
            if journal_elem is not None:
                title_elem = journal_elem.find("Title")
                if title_elem is not None and title_elem.text:
                    journal = title_elem.text

            # 提取日期
            publication_date = ""
            # 尝试从PubmedPubDate获取
            pub_date_elem = article.find("PubmedPubDate")
            if pub_date_elem is not None and pub_date_elem.text:
                publication_date = pub_date_elem.text
            else:
                # 尝试从JournalIssue获取
                journal_issue = article.find("JournalIssue")
                if journal_issue is not None:
                    pub_date = journal_issue.find("PubDate")
                    if pub_date is not None:
                        year_elem = pub_date.find("Year")
                        month_elem = pub_date.find("Month")

                        year = year_elem.text if year_elem is not None and year_elem.text else ""
                        month = month_elem.text if month_elem is not None and month_elem.text else ""

                        if year and month:
                            publication_date = f"{year}-{month}"
                        elif year:
                            publication_date = year

            # 提取DOI
            doi = ""
            article_ids = raw_data.find("PubmedData").find("ArticleIdList") if raw_data.find("PubmedData") is not None else None
            if article_ids is not None:
                for article_id in article_ids.findall("ArticleId"):
                    id_type = article_id.get("IdType", "")
                    if id_type.lower() == "doi" and article_id.text:
                        doi = article_id.text
                        break

            # 提取PMID
            pmid_elem = medline_citation.find("PMID")
            pmid = pmid_elem.text if pmid_elem is not None and pmid_elem.text else ""

            # 提取关键词
            keywords = []
            keyword_list = medline_citation.find("KeywordList")
            if keyword_list is not None:
                for keyword in keyword_list.findall("Keyword"):
                    if keyword.text:
                        keywords.append(keyword.text)

            return Literature(
                title=title,
                authors=authors_list,
                abstract=abstract,
                publication_date=publication_date,
                journal=journal,
                doi=doi if doi else None,
                pmid=pmid if pmid else None,
                keywords=keywords if keywords else None,
                source="PubMed"
            )

        except Exception as e:
            logging.error(f"解析PubMed XML文献数据失败: {str(e)}")
            return None

    def _batch_pmids(self, pmids: List[str], batch_size: int = 20) -> List[List[str]]:
        """将PMID列表分批"""
        batches = []
        for i in range(0, len(pmids), batch_size):
            batches.append(pmids[i:i + batch_size])
        return batches

    def search_by_pmid(self, pmid: str) -> Optional[Literature]:
        """
        通过PMID直接检索单篇文献

        Args:
            pmid: PubMed文献ID

        Returns:
            Literature对象或None
        """
        if not pmid or not pmid.strip():
            logging.warning("PMID为空，无法检索")
            return None

        pmid = pmid.strip()
        logging.info(f"通过PMID检索文献: {pmid}")

        try:
            # 使用efetch获取文献详情
            params = {
                "db": "pubmed",
                "id": pmid,
                "retmode": "xml",
                "rettype": "abstract"
            }

            if self.api_key:
                params["api_key"] = self.api_key

            response = self.session.get(
                f"{self.base_url}efetch.fcgi",
                params=params,
                timeout=30
            )
            response.raise_for_status()

            # 解析XML
            root = ET.fromstring(response.content)

            # 解析第一篇文献（应该只有一篇）
            for article in root.findall("PubmedArticle"):
                literature = self._parse_literature(article)
                if literature:
                    logging.info(f"成功通过PMID检索到文献: {literature.title[:50]}...")
                    return literature

            logging.warning(f"未找到PMID对应的文献: {pmid}")
            return None

        except requests.exceptions.RequestException as e:
            logging.error(f"通过PMID检索文献失败 - PMID: {pmid}, 错误: {str(e)}")
            return None
        except ET.ParseError as e:
            logging.error(f"解析PubMed XML失败 - PMID: {pmid}, 错误: {str(e)}")
            return None
        except Exception as e:
            logging.error(f"通过PMID检索文献时发生意外错误 - PMID: {pmid}, 错误: {str(e)}")
            return None


class SemanticScholarSearcher(BaseLiteratureSearcher):
    """Semantic Scholar文献检索器"""

    def __init__(self, api_key: Optional[str] = None):
        # Semantic Scholar官方建议的请求频率：每秒1个请求
        # 没有API key的情况下限制更严格，需要更保守的频率控制
        rate_limit = 3.0 if not api_key else 1.5  # 进一步降低频率
        super().__init__(api_key, rate_limit=rate_limit, max_retries=5)  # 增加重试次数
        self.base_url = SEMANTIC_SCHOLAR_API_URL
        # 根据test.ipynb，使用x-api-key头部
        ss_api_key = api_key or SEMANTIC_SCHOLAR_API_KEY
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
            "x-api-key": ss_api_key if ss_api_key else ""
        })
        self._consecutive_failures = 0  # 连续失败计数

    def _make_request(self, url: str, params: Dict = None, headers: Dict = None,
                     retry_count: int = 0) -> Dict:
        """
        发送HTTP请求并处理错误和重试，针对Semantic Scholar进行特殊处理

        Args:
            url: 请求URL
            params: 请求参数
            headers: 请求头
            retry_count: 当前重试次数

        Returns:
            响应的JSON数据
        """
        # 执行频率控制
        self.rate_limiter.wait()

        # 如果连续失败次数较多，增加等待时间
        if self._consecutive_failures > 2:
            additional_wait = self._consecutive_failures * 2
            logging.warning(f"连续 {self._consecutive_failures} 次失败，额外等待 {additional_wait} 秒...")
            sleep(additional_wait)

        try:
            response = self.session.get(url, params=params, headers=headers, timeout=30)

            # 处理速率限制（429错误）
            if response.status_code == 429:
                self._consecutive_failures += 1
                if retry_count < self.max_retries:
                    # 获取Retry-After头部信息（如果提供）
                    retry_after = response.headers.get('Retry-After')
                    if retry_after:
                        try:
                            wait_time = float(retry_after) + random.uniform(0, 1)
                        except ValueError:
                            wait_time = (2 ** retry_count) * self.rate_limit + random.uniform(0, 1)
                    else:
                        # 指数退避 + 随机抖动
                        wait_time = (2 ** retry_count) * self.rate_limit + random.uniform(0, 2)

                    logging.warning(f"触发速率限制，等待 {wait_time:.2f} 秒后重试...")
                    sleep(wait_time)
                    return self._make_request(url, params, headers, retry_count + 1)
                else:
                    logging.error(f"达到最大重试次数，请求失败: {url}")
                    return {}

            # 处理成功响应
            if response.status_code == 200:
                self._consecutive_failures = 0  # 重置连续失败计数
                return response.json()

            # 处理其他HTTP错误
            response.raise_for_status()
            return response.json()

        except requests.exceptions.HTTPError as e:
            self._consecutive_failures += 1
            if response.status_code == 401:
                logging.error(f"API认证失败: {str(e)}")
                return {}
            elif response.status_code == 403:
                if retry_count < self.max_retries:
                    wait_time = (2 ** retry_count) * self.rate_limit + random.uniform(0, 2)
                    logging.warning(f"403权限不足，等待 {wait_time:.2f} 秒后重试...")
                    sleep(wait_time)
                    return self._make_request(url, params, headers, retry_count + 1)
                else:
                    logging.error(f"403权限不足，达到最大重试次数: {str(e)}")
                    return {}
            elif response.status_code >= 500:
                # 服务器错误，可以重试
                if retry_count < self.max_retries:
                    wait_time = (2 ** retry_count) * self.rate_limit + random.uniform(0, 1)
                    logging.warning(f"服务器错误，等待 {wait_time:.2f} 秒后重试...")
                    sleep(wait_time)
                    return self._make_request(url, params, headers, retry_count + 1)
                else:
                    logging.error(f"服务器错误，达到最大重试次数: {str(e)}")
                    return {}
            else:
                logging.error(f"HTTP错误: {str(e)}")
                return {}

        except requests.exceptions.ConnectionError as e:
            self._consecutive_failures += 1
            if retry_count < self.max_retries:
                wait_time = (2 ** retry_count) * self.rate_limit + random.uniform(0, 1)
                logging.warning(f"连接错误，等待 {wait_time:.2f} 秒后重试...")
                sleep(wait_time)
                return self._make_request(url, params, headers, retry_count + 1)
            else:
                logging.error(f"连接错误，达到最大重试次数: {str(e)}")
                return {}

        except requests.exceptions.Timeout as e:
            self._consecutive_failures += 1
            if retry_count < self.max_retries:
                wait_time = (2 ** retry_count) * self.rate_limit + random.uniform(0, 1)
                logging.warning(f"请求超时，等待 {wait_time:.2f} 秒后重试...")
                sleep(wait_time)
                return self._make_request(url, params, headers, retry_count + 1)
            else:
                logging.error(f"请求超时，达到最大重试次数: {str(e)}")
                return {}

        except requests.exceptions.RequestException as e:
            self._consecutive_failures += 1
            logging.error(f"请求失败: {str(e)}")
            return {}
        except json.JSONDecodeError as e:
            logging.error(f"JSON解析失败: {str(e)}")
            return {}

    def search(self, query: str, max_results: int = 50, **kwargs) -> List[Literature]:
        """
        在Semantic Scholar中检索文献

        Args:
            query: Semantic Scholar格式的检索句
            max_results: 最大返回结果数
            **kwargs: 其他检索参数

        Returns:
            Literature对象列表
        """
        # 清理和编码查询参数 - 保留高级搜索语法
        # 只进行基本的清理，保留高级搜索语法
        # 1. 移除多余的空格
        clean_query = ' '.join(query.split()).strip()
        # 2. 如果查询为空或太短，使用默认关键词
        if not clean_query or len(clean_query) < 3:
            clean_query = "tumor microenvironment immune checkpoint inhibitors"

        params = {
            "query": clean_query,
            "limit": min(max_results, 100),  # Semantic Scholar单次最大返回100
            "fields": "title,authors,year,venue,abstract,url,externalIds,publicationDate,isOpenAccess,openAccessPdf",
            "offset": 0  # 从第0条开始，避免跳过相关结果
        }

        # 添加额外的过滤条件
        # 注意：year参数应该作为URL参数，不是查询字符串的一部分
        if "year" in kwargs:
            params["year"] = kwargs["year"]
        if "venue" in kwargs:
            params["venue"] = kwargs["venue"]

        response_data = self._make_request(
            self.base_url,
            params=params,
            headers={"x-api-key": self.session.headers.get("x-api-key", "")}
        )

        literature_list = []
        papers = response_data.get("data", [])

        for paper in papers[:max_results]:
            literature = self._parse_literature(paper)
            if literature:
                literature_list.append(literature)

        return literature_list

    def search_by_paper_id(self, paper_id: str) -> Optional[Literature]:
        """
        通过Semantic Scholar论文ID直接检索单篇文献

        Args:
            paper_id: Semantic Scholar论文ID

        Returns:
            Literature对象或None
        """
        if not paper_id or not paper_id.strip():
            logging.warning("Semantic Scholar ID为空，无法检索")
            return None

        paper_id = paper_id.strip()
        logging.info(f"通过Semantic Scholar ID检索文献: {paper_id}")

        try:
            url = f"https://api.semanticscholar.org/graph/v1/paper/{paper_id}"
            params = {
                "fields": "title,authors,year,venue,abstract,url,externalIds,publicationDate,citationCount,isOpenAccess,openAccessPdf"
            }

            headers = {}
            if SEMANTIC_SCHOLAR_API_KEY:
                headers["x-api-key"] = SEMANTIC_SCHOLAR_API_KEY

            self.rate_limiter.wait()
            response = self.session.get(url, params=params, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            # 解析文献数据
            literature = self._parse_literature(data)
            if literature:
                # 补充Open Access信息
                if data.get('isOpenAccess'):
                    literature.is_open_access = True
                    literature.oa_status = "open_access"
                    if data.get('openAccessPdf') and data['openAccessPdf'].get('url'):
                        literature.open_access_pdf_url = data['openAccessPdf']['url']

                logging.info(f"成功通过Semantic Scholar ID检索到文献: {literature.title[:50]}...")
                return literature

            logging.warning(f"未找到Semantic Scholar ID对应的文献: {paper_id}")
            return None

        except requests.exceptions.RequestException as e:
            logging.error(f"通过Semantic Scholar ID检索文献失败 - ID: {paper_id}, 错误: {str(e)}")
            return None
        except Exception as e:
            logging.error(f"通过Semantic Scholar ID检索文献时发生意外错误 - ID: {paper_id}, 错误: {str(e)}")
            return None

    def _parse_literature(self, raw_data: Dict) -> Optional[Literature]:
        """将Semantic Scholar原始数据解析为Literature对象"""
        try:
            if not raw_data:
                return None

            title = raw_data.get("title", "")
            if not title:
                return None

            # 提取作者
            authors_list = []
            authors = raw_data.get("authors", [])
            for author in authors:
                if isinstance(author, dict):
                    name = author.get("name", "")
                    if name:
                        authors_list.append(name)

            abstract = raw_data.get("abstract", "")
            publication_date = raw_data.get("publicationDate", "")
            journal = raw_data.get("venue", "")

            # 提取DOI（优先从 externalIds.DOI 读取，兼容顶层 doi 字段）
            external_ids = raw_data.get("externalIds") or {}
            doi = (
                external_ids.get("DOI")
                or external_ids.get("doi")
                or raw_data.get("doi")
                or ""
            )

            pmid = (
                external_ids.get("PubMed")
                or external_ids.get("pubmed")
                or external_ids.get("PMID")
                or external_ids.get("pmid")
                or ""
            )

            # 提取Semantic Scholar ID
            ss_id = raw_data.get("paperId", "")

            # 提取引用数
            citation_count = raw_data.get("citationCount", 0)

            # 提取URL
            url = raw_data.get("url", "")

            # 提取开放获取PDF链接
            open_access_pdf = raw_data.get("openAccessPdf", {})
            open_access_pdf_url = open_access_pdf.get("url") if open_access_pdf else None

            return Literature(
                title=title,
                authors=authors_list,
                abstract=abstract,
                publication_date=publication_date,
                journal=journal,
                doi=doi if doi else None,
                pmid=str(pmid).strip() if pmid else None,
                semantic_scholar_id=ss_id if ss_id else None,
                url=url if url else None,
                open_access_pdf_url=open_access_pdf_url,
                citation_count=citation_count,
                source="Semantic Scholar"
            )

        except Exception as e:
            logging.error(f"解析Semantic Scholar文献数据失败: {str(e)}")
            return None


class PDFDownloader:
    """PDF下载器，处理三种情况：
    1. 文献本身有PDF链接
    2. 文献间接有PDF链接（通过DOI等）
    3. 文献没有PDF链接，需要借助开源工具
    """

    def __init__(self, download_dir: str = "pdf_downloads", rate_limit: float = 2.0):
        """
        初始化PDF下载器

        Args:
            download_dir: 下载目录
            rate_limit: 请求频率限制（秒）
        """
        # 初始化缓存管理器
        self.cache_file = os.path.join(download_dir, "pdf_url_cache.json")
        self._url_cache = {}
        self._cache_lock = threading.Lock()
        self._load_cache()

        self.download_dir = download_dir
        self.rate_limiter = RateLimiter(rate_limit)
        self.session = requests.Session()

        # 优化连接池设置
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=20,  # 增加连接池大小
            pool_maxsize=20,      # 最大连接数
            max_retries=3,        # 连接失败重试次数
            pool_block=False      # 不阻塞等待可用连接
        )
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
            "Accept": "application/pdf,application/json,*/*",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1"
        })

        # 下载性能配置
        self.chunk_size = 16384  # 16KB chunk size for faster downloads
        self.max_timeout = 30    # 减少超时时间，快速失败

        # 创建下载目录
        if not os.path.exists(download_dir):
            os.makedirs(download_dir)

        # 下载时间追踪
        self.download_times = []  # 存储每次成功下载的时间（秒）

        # 期刊网站URL模式映射（延迟初始化，避免方法未定义错误）
        self.journal_extractors = None

    def _init_journal_extractors(self):
        """延迟初始化期刊提取器，确保所有方法都已定义"""
        if self.journal_extractors is None:
            self.journal_extractors = {
                'sciencedirect.com': self._extract_pdf_from_sciencedirect,
                'nature.com': self._extract_pdf_from_nature,
                'springer': self._extract_pdf_from_springer,
                'wiley.com': self._extract_pdf_from_wiley,
                'oup.com': self._extract_pdf_from_oxford,
                'cambridge.org': self._extract_pdf_from_cambridge,
                'ieeexplore.ieee.org': self._extract_pdf_from_ieee,
                'academic.oup.com': self._extract_pdf_from_oxford,
                'journals.sagepub.com': self._extract_pdf_from_sage,
                'journals.plos.org': self._extract_pdf_from_plos,
                'frontiersin.org': self._extract_pdf_from_frontiers,
                'mdpi.com': self._extract_pdf_from_mdpi,
                'hindawi.com': self._extract_pdf_from_hindawi,
                'bmj.com': self._extract_pdf_from_bmj,
                'jamanetwork.com': self._extract_pdf_from_jama,
                'thelancet.com': self._extract_pdf_from_lancet,
                'nejm.org': self._extract_pdf_from_nejm,
                'science.org': self._extract_pdf_from_science,
                'proceedings.natl.acad.sci': self._extract_pdf_from_pnas,
                'cell.com': self._extract_pdf_from_cell,
            }

        # 初始化下载方法映射
        self.pdf_find_methods = [
            ("缓存检查", self._get_cached_pdf_url),
            ("Semantic Scholar OA", self._semantic_scholar_oa_pdf),
            ("直接PDF链接", self._direct_pdf_link),
            ("PubMed Central", self._pmc_pdf),
            ("DOI查找", self._find_pdf_via_doi),
            ("Unpaywall OA", self._find_pdf_via_unpaywall),
            ("Semantic Scholar搜索", self._find_pdf_via_search),
            ("期刊网站提取", self._extract_pdf_from_journal_url),
            ("Google Scholar", self._find_pdf_via_google_scholar),
        ]

    def _semantic_scholar_oa_pdf(self, literature: Literature) -> Optional[str]:
        """获取Semantic Scholar开放获取PDF链接"""
        if literature.open_access_pdf_url:
            return literature.open_access_pdf_url
        return None

    def _direct_pdf_link(self, literature: Literature) -> Optional[str]:
        """获取直接PDF链接"""
        if literature.url and literature.url.endswith('.pdf'):
            return literature.url
        return None

    def _pmc_pdf(self, literature: Literature) -> Optional[str]:
        """从PubMed Central获取PDF链接"""
        if literature.pmid and literature.source == "PubMed":
            return None  # 实际下载逻辑在download_pdf中处理
        return None

    def _extract_pdf_from_journal_url(self, literature: Literature) -> Optional[str]:
        """从期刊网站URL提取PDF"""
        if literature.url:
            return None  # 实际提取逻辑在download_pdf中处理
        return None

    def _load_cache(self):
        """加载PDF URL缓存"""
        try:
            if os.path.exists(self.cache_file):
                with open(self.cache_file, 'r', encoding='utf-8') as f:
                    self._url_cache = json.load(f)
        except Exception as e:
            logging.error(f"加载PDF URL缓存失败: {str(e)}")
            self._url_cache = {}

    def _save_cache(self):
        """保存PDF URL缓存"""
        try:
            with self._cache_lock:
                with open(self.cache_file, 'w', encoding='utf-8') as f:
                    json.dump(self._url_cache, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logging.error(f"保存PDF URL缓存失败: {str(e)}")

    def _get_cache_key(self, literature: Literature) -> str:
        """生成缓存键，优先使用DOI，其次是PMID，最后是URL的MD5"""
        if literature.doi:
            return f"doi:{literature.doi}"
        if literature.pmid:
            return f"pmid:{literature.pmid}"
        if literature.url:
            return f"url:{hashlib.md5(literature.url.encode()).hexdigest()}"
        return ""

    def _get_cached_pdf_url(self, literature: Literature) -> Optional[str]:
        """从缓存获取PDF URL"""
        cache_key = self._get_cache_key(literature)
        if cache_key and cache_key in self._url_cache:
            cached_data = self._url_cache[cache_key]
            # 检查缓存是否过期（30天）
            if time.time() - cached_data.get('timestamp', 0) < 2592000:
                return cached_data.get('pdf_url')
            else:
                del self._url_cache[cache_key]
        return None

    def _cache_pdf_url(self, literature: Literature, pdf_url: str):
        """缓存PDF URL"""
        cache_key = self._get_cache_key(literature)
        if cache_key:
            self._url_cache[cache_key] = {
                'pdf_url': pdf_url,
                'timestamp': time.time(),
                'title': literature.title[:100]  # 保存标题用于调试
            }
            self._save_cache()

    def _remove_cached_url(self, literature: Literature, pdf_url: str):
        """移除缓存的PDF URL（当缓存失效时调用）"""
        cache_key = self._get_cache_key(literature)
        if cache_key and cache_key in self._url_cache:
            removed_url = self._url_cache[cache_key]['pdf_url']
            del self._url_cache[cache_key]
            self._save_cache()
            logging.debug(f"移除失效缓存 - 文献ID: {literature.pmid or literature.doi or 'unknown'}, 标题: {literature.title[:30] if literature.title else '无标题'}, 移除的URL: {removed_url}")
            return True
        return False

    def _generate_filename(self, literature: Literature) -> str:
        """生成PDF文件名，使用简化逻辑"""
        title_hash = hashlib.md5(literature.title.encode('utf-8')).hexdigest()[:8]
        year = literature.publication_date.split('-')[0] if literature.publication_date else "unknown"
        source_id = literature.pmid or literature.semantic_scholar_id or literature.doi or "unknown"
        first_author = literature.authors[0].split()[0] if literature.authors else 'Unknown'

        filename = f"{first_author}_{year}_{title_hash}_{source_id}.pdf"
        # 清理非法字符
        filename = re.sub(r'[<>:"/\\|?*]', '_', filename)
        return filename


class RateLimiter:
    """共享的频率限制器，避免代码重复"""

    def __init__(self, rate_limit: float = 1.0):
        """
        初始化频率限制器

        Args:
            rate_limit: 请求间隔时间（秒）
        """
        self.rate_limit = rate_limit
        self._last_request_time = 0
        self._lock = threading.Lock()

    def wait(self):
        """执行频率控制等待"""
        with self._lock:
            current_time = time.time()
            time_since_last_request = current_time - self._last_request_time
            if time_since_last_request < self.rate_limit:
                sleep_time = self.rate_limit - time_since_last_request
                sleep(sleep_time)
            self._last_request_time = time.time()


class AdaptiveRateLimiter(RateLimiter):
    """自适应速率限制器，根据错误率动态调整"""

    def __init__(self, rate_limit: float = 1.0):
        super().__init__(rate_limit)
        self.original_rate_limit = rate_limit
        self.error_count = 0
        self.request_count = 0
        self.error_rate_threshold = 0.3  # 错误率超过30%时增加延迟
        self.success_rate_threshold = 0.1  # 错误率低于10%时逐步恢复

    def wait(self):
        """执行频率控制等待，根据错误率自适应调整"""
        # 计算当前错误率
        if self.request_count > 5:  # 减少样本要求，更快响应
            current_error_rate = self.error_count / self.request_count
            if current_error_rate > self.error_rate_threshold:
                # 错误率过高，临时增加速率限制
                self.rate_limit = min(self.original_rate_limit * 2, 5.0)  # 降低最大延迟
                logging.info(f"错误率过高({current_error_rate:.1%})，增加速率限制到 {self.rate_limit:.1f}秒")
            elif current_error_rate < self.success_rate_threshold and self.request_count > 10:
                # 错误率很低，逐步恢复原始速率
                self.rate_limit = max(self.rate_limit * 0.9, self.original_rate_limit)
                if abs(self.rate_limit - self.original_rate_limit) < 0.05:
                    self.rate_limit = self.original_rate_limit
                    logging.info("恢复原始速率限制")

        super().wait()
        self.request_count += 1

    def report_error(self):
        """报告错误，用于自适应调整"""
        self.error_count += 1

    def report_success(self):
        """报告成功"""
        # 可以在这里添加更复杂的逻辑，比如根据成功次数逐步降低延迟


class OxfordPDFExtractor:
    """从Oxford Academic提取PDF的专用类"""

    def __init__(self, rate_limiter: RateLimiter, session: requests.Session, download_dir: str):
        self.rate_limiter = rate_limiter
        self.session = session
        self.download_dir = download_dir

    def extract(self, url: str, literature: Literature) -> bool:
        """从Oxford Academic提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # Oxford Academic的PDF链接模式
            pdf_patterns = [
                r'href="(/article[^"]*pdf[^"]*)"',  # 相对路径PDF
                r'"pdfUrl":"([^"]+)"',  # JSON格式
                r'<a[^>]*title="[^"]*PDF[^"]*"[^>]*href="([^"]+)"',  # PDF标题链接
            ]

            for pattern in pdf_patterns:
                matches = re.findall(pattern, response.text)
                for pdf_url in matches[:3]:
                    if pdf_url:
                        if not pdf_url.startswith('http'):
                            pdf_url = 'https://academic.oup.com' + pdf_url
                        if self._download_direct_pdf(pdf_url, literature):
                            return True

            logging.info(f"无法从Oxford Academic提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从Oxford Academic提取PDF失败: {str(e)}")
            return False

    def _download_direct_pdf(self, pdf_url: str, literature: Literature) -> bool:
        """直接下载PDF文件"""
        try:
            self.rate_limiter.wait()

            # 发送HEAD请求检查文件信息
            head_response = self.session.head(pdf_url, allow_redirects=True, timeout=10)

            # 检查内容类型
            content_type = head_response.headers.get('content-type', '').lower()
            if 'application/pdf' not in content_type and '.pdf' not in pdf_url:
                logging.warning(f"URL可能不是PDF文件: {pdf_url}, content-type: {content_type}")
                return False

            # 获取文件名
            filename = self._generate_filename(literature, 'oxford')
            filepath = os.path.join(self.download_dir, filename)

            # 下载文件
            response = self.session.get(pdf_url, stream=True, timeout=30)
            response.raise_for_status()

            with open(filepath, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)

            # 验证文件
            if os.path.exists(filepath) and os.path.getsize(filepath) > 1024:
                logging.info(f"成功下载Oxford Academic PDF: {filename}")
                return True
            else:
                logging.warning(f"下载的Oxford Academic PDF文件无效: {filename}")
                if os.path.exists(filepath):
                    os.remove(filepath)
                return False

        except Exception as e:
            logging.error(f"下载Oxford Academic PDF失败 {pdf_url}: {str(e)}")
            return False

    def _generate_filename(self, literature: Literature, source: str) -> str:
        """生成PDF文件名"""
        if literature.title:
            title_hash = hashlib.md5(literature.title.encode()).hexdigest()[:8]
        else:
            title_hash = "notitle"

        first_author = literature.authors[0].split(',')[0] if literature.authors else "unknown"
        year = literature.year if literature.year else "noyear"

        filename = f"{first_author}_{year}_{title_hash}_{source}.pdf"
        # 清理非法字符
        filename = re.sub(r'[<>:"/\\|?*]', '_', filename)
        return filename

    def _extract_pdf_from_sage(self, url: str, literature: Literature) -> bool:
        """从SAGE Journals提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # 查找PDF下载链接
            pdf_pattern = r'<a[^>]*class="[^"]*pdf[^"]*"[^>]*href="([^"]+\.pdf)"'
            match = re.search(pdf_pattern, response.text)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = 'https://journals.sagepub.com' + pdf_url
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从SAGE Journals提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从SAGE Journals提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_plos(self, url: str, literature: Literature) -> bool:
        """从PLOS提取PDF链接"""
        try:
            # PLOS通常有直接的PDF链接
            if '/article/' in url and not url.endswith('.pdf'):
                pdf_url = url + '.pdf'
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从PLOS提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从PLOS提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_frontiers(self, url: str, literature: Literature) -> bool:
        """从Frontiers提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # 查找PDF链接
            pdf_pattern = r'<a[^>]*href="([^"]+\.pdf[^"]*)"[^>]*class="[^"]*pdf[^"]*"'
            match = re.search(pdf_pattern, response.text)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = 'https://www.frontiersin.org' + pdf_url
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从Frontiers提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从Frontiers提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_mdpi(self, url: str, literature: Literature) -> bool:
        """从MDPI提取PDF链接"""
        try:
            # MDPI通常有标准的PDF链接格式
            if '/article/' in url and not url.endswith('.pdf'):
                # 尝试标准PDF链接格式
                pdf_url = url.replace('/article/', '/pdf/') + '.pdf'
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从MDPI提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从MDPI提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_hindawi(self, url: str, literature: Literature) -> bool:
        """从Hindawi提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # 查找PDF下载链接
            pdf_pattern = r'<a[^>]*class="[^"]*download-pdf[^"]*"[^>]*href="([^"]+)"'
            match = re.search(pdf_pattern, response.text)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = 'https://www.hindawi.com' + pdf_url
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从Hindawi提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从Hindawi提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_bmj(self, url: str, literature: Literature) -> bool:
        """从BMJ提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # 查找PDF链接
            pdf_pattern = r'href="([^"]+\.pdf[^"]*)"[^>]*title="[^"]*Download PDF[^"]*"'
            match = re.search(pdf_pattern, response.text)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = 'https://www.bmj.com' + pdf_url
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从BMJ提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从BMJ提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_jama(self, url: str, literature: Literature) -> bool:
        """从JAMA Network提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # 查找PDF下载链接
            pdf_pattern = r'<a[^>]*class="[^"]*pdf-link[^"]*"[^>]*href="([^"]+)"'
            match = re.search(pdf_pattern, response.text)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = 'https://jamanetwork.com' + pdf_url
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从JAMA Network提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从JAMA Network提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_lancet(self, url: str, literature: Literature) -> bool:
        """从The Lancet提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # 查找PDF链接
            pdf_pattern = r'data-pdf-url="([^"]+)"'
            match = re.search(pdf_pattern, response.text)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = 'https://www.thelancet.com' + pdf_url
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从The Lancet提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从The Lancet提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_nejm(self, url: str, literature: Literature) -> bool:
        """从NEJM提取PDF链接"""
        try:
            # NEJM通常有标准的PDF链接格式
            if '/article/' in url and not url.endswith('.pdf'):
                pdf_url = url + '.pdf'
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从NEJM提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从NEJM提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_science(self, url: str, literature: Literature) -> bool:
        """从Science提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # 查找PDF链接
            pdf_pattern = r'<a[^>]*class="[^"]*download-pdf[^"]*"[^>]*href="([^"]+)"'
            match = re.search(pdf_pattern, response.text)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = 'https://www.science.org' + pdf_url
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从Science提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从Science提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_pnas(self, url: str, literature: Literature) -> bool:
        """从PNAS提取PDF链接"""
        try:
            # PNAS通常有标准的PDF链接格式
            if '/content/' in url and not url.endswith('.pdf'):
                # 尝试标准PDF链接格式
                pdf_url = url.replace('/content/', '/content/pdf/') + '.pdf'
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从PNAS提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从PNAS提取PDF失败: {str(e)}")
            return False

    def _extract_pdf_from_cell(self, url: str, literature: Literature) -> bool:
        """从Cell提取PDF链接"""
        try:
            self.rate_limiter.wait()
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # 查找PDF下载链接
            pdf_pattern = r'<a[^>]*data-download-type="pdf"[^>]*href="([^"]+)"'
            match = re.search(pdf_pattern, response.text)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = 'https://www.cell.com' + pdf_url
                return self._download_direct_pdf(pdf_url, literature)

            logging.info(f"无法从Cell提取PDF: {url}")
            return False
        except Exception as e:
            logging.error(f"从Cell提取PDF失败: {str(e)}")
            return False

    def classify_oa_status(self, literature: Literature, check_unpaywall: bool = True) -> str:
        """
        分类文献的OA状态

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
                pmc_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{literature.pmid}/"
                self.rate_limiter.wait()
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
                oa_location = self._find_oa_via_unpaywall(literature.doi)
                if oa_location:
                    literature.is_open_access = True
                    literature.oa_status = "open_access"
                    oa_sources.append("unpaywall")
                    literature.open_access_pdf_url = oa_location
                    literature.oa_sources = oa_sources
                    return "open_access"
            except:
                pass

        # 方法4：标记为付费墙或未知
        if literature.url:
            # 检查是否为常见的付费墙网站
            paywall_indicators = self._is_paywalled_content(literature.url)
            if paywall_indicators:
                literature.oa_status = "paywalled"
            else:
                literature.oa_status = "unknown"
        else:
            literature.oa_status = "unknown"

        literature.oa_sources = oa_sources
        return literature.oa_status

    def _find_oa_via_unpaywall(self, doi: str) -> Optional[str]:
        """
        通过Unpaywall API查找开放获取PDF链接

        Args:
            doi: 文献DOI

        Returns:
            PDF链接或None
        """
        try:
            if not self._is_valid_doi(doi):
                return None

            unpaywall_url = f"https://api.unpaywall.org/v2/{doi}"
            headers = {
                "User-Agent": "Academic-Paper-Downloader/1.0 (mailto:your@email.com)"
            }

            self.rate_limiter.wait()
            response = self.session.get(unpaywall_url, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            # 检查是否有开放获取版本
            if data.get('is_oa') and data.get('best_oa_location'):
                oa_location = data['best_oa_location']
                if oa_location.get('url'):
                    return oa_location['url']

            # 尝试查看所有OA位置
            oa_locations = data.get('oa_locations', [])
            for location in oa_locations:
                if location.get('url'):
                    return location['url']

            return None
        except Exception as e:
            logging.debug(f"通过Unpaywall查找OA失败 - DOI: {doi}, 错误: {str(e)}")
            return None

    def _extract_pdf_from_pmc(self, literature: Literature) -> bool:
        """
        从PubMed Central提取PDF链接

        Args:
            literature: 文献对象

        Returns:
            是否成功提取并下载PDF
        """
        try:
            if not literature.pmid:
                logging.debug("无法从PMC提取PDF - 缺少PMID")
                return False

            logging.debug(f"开始PMC提取 - PMID: {literature.pmid}")

            # 检查是否在PMC中有免费全文
            pmc_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{literature.pmid}/"
            logging.debug(f"PMC检查URL: {pmc_url}")
            self.rate_limiter.wait()
            response = self.session.head(pmc_url, timeout=30, allow_redirects=True)
            logging.debug(f"PMC检查响应 - 状态码: {response.status_code}, 最终URL: {response.url}")

            # 如果成功重定向到PMC文章页面
            if response.status_code == 200 and 'pmc/articles' in response.url:
                # 尝试直接下载PDF
                pdf_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{literature.pmid}/pdf/nihms{literature.pmid}.pdf"
                logging.debug(f"尝试直接PDF下载 - URL: {pdf_url}")
                if self._download_direct_pdf(pdf_url, literature):
                    logging.debug(f"直接PDF下载成功 - PMID: {literature.pmid}")
                    return True

                # 或者从文章页面提取PDF链接
                logging.debug(f"尝试从文章页面提取PDF链接 - URL: {response.url}")
                self.rate_limiter.wait()
                page_response = self.session.get(response.url, timeout=30)
                logging.debug(f"文章页面响应 - 状态码: {page_response.status_code}, 内容长度: {len(page_response.text)}")
                page_response.raise_for_status()

                # 查找PDF下载链接
                pdf_pattern = r'href="(/pmc/articles/PMC[^"]+/pdf/[^"]+\.pdf)"'
                logging.debug(f"应用PDF链接提取模式: {pdf_pattern}")
                match = re.search(pdf_pattern, page_response.text)
                if match:
                    pdf_url = f"https://www.ncbi.nlm.nih.gov{match.group(1)}"
                    logging.debug(f"找到PDF链接: {pdf_url}")
                    return self._download_direct_pdf(pdf_url, literature)

                logging.debug(f"未找到PDF链接 - 页面文本前200字符: {page_response.text[:200]}")
            else:
                logging.debug(f"PMC检查失败 - 状态码: {response.status_code}, URL: {response.url}")

            logging.info(f"无法从PMC提取PDF: PMC{literature.pmid}")
            return False
        except requests.exceptions.HTTPError as e:
            logging.error(f"PMC提取HTTP错误 - PMID: {literature.pmid}, 状态码: {e.response.status_code if e.response else 'unknown'}, 错误: {str(e)}")
            return False
        except Exception as e:
            logging.error(f"从PMC提取PDF失败 - PMID: {literature.pmid}, 错误类型: {type(e).__name__}, 错误: {str(e)}")
            import traceback
            logging.debug(f"PMC提取详细错误追踪: {traceback.format_exc()}")
            return False

    def _find_pdf_via_search(self, literature: Literature) -> bool:
        """
        情况3：通过Semantic Scholar API查找PDF

        Args:
            literature: 文献对象

        Returns:
            是否成功找到并下载PDF
        """
        try:
            # 构建搜索查询
            query_parts = []
            if literature.title:
                query_parts.append(literature.title)
            if literature.authors:
                query_parts.append(literature.authors[0])
            if literature.doi:
                query_parts.append(literature.doi)

            search_query = " ".join(query_parts)

            # 使用Semantic Scholar API搜索
            # API文档: https://api.semanticscholar.org/graph/v1/paper/search
            semantic_scholar_url = "https://api.semanticscholar.org/graph/v1/paper/search"
            # 简化查询，避免过长的查询导致API错误
            simplified_query = search_query[:100] if len(search_query) > 100 else search_query
            params = {
                "query": simplified_query,
                "limit": 3,
                "fields": "paperId,title,authors,year,venue,abstract,url,externalIds"
            }

            self.rate_limiter.wait()
            headers = {}
            if SEMANTIC_SCHOLAR_API_KEY:
                headers["x-api-key"] = SEMANTIC_SCHOLAR_API_KEY

            response = self.session.get(semantic_scholar_url, params=params, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            # 尝试从Semantic Scholar结果中找到匹配的论文和PDF
            for paper in data.get('results', []):
                paper_id = paper.get('paperId')
                if paper_id:
                    # 获取论文详细信息，包括PDF链接
                    pdf_url = self._get_semantic_scholar_pdf(paper_id)
                    if pdf_url and self._download_direct_pdf(pdf_url, literature):
                        return True

            # 如果没有找到，尝试通过论文的externalIds（如DOI、PMID）查找
            if literature.doi or literature.pmid:
                external_id = literature.doi or literature.pmid
                pdf_url = self._get_semantic_scholar_pdf_by_id(external_id)
                if pdf_url and self._download_direct_pdf(pdf_url, literature):
                    return True

            logging.info(f"无法通过Semantic Scholar找到PDF: {search_query}")
            return False

        except Exception as e:
            logging.error(f"通过Semantic Scholar查找PDF失败: {str(e)}")
            return False

    def _get_semantic_scholar_pdf(self, paper_id: str) -> Optional[str]:
        """
        通过Semantic Scholar API获取论文的PDF链接

        Args:
            paper_id: Semantic Scholar论文ID

        Returns:
            PDF链接或None
        """
        try:
            url = f"https://api.semanticscholar.org/graph/v1/paper/{paper_id}"
            params = {
                "fields": "paperId,title,authors,year,venue,abstract,url,externalIds,isOpenAccess,openAccessPdf"
            }

            self.rate_limiter.wait()
            headers = {}
            if SEMANTIC_SCHOLAR_API_KEY:
                headers["x-api-key"] = SEMANTIC_SCHOLAR_API_KEY

            response = self.session.get(url, params=params, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            # 检查是否有开放获取的PDF
            if data.get('isOpenAccess') and data.get('openAccessPdf'):
                return data['openAccessPdf'].get('url')

            # 检查是否有官方URL
            if data.get('url'):
                return data['url']

            return None

        except Exception as e:
            logging.error(f"获取Semantic Scholar PDF链接失败 - Paper ID: {paper_id}, 错误: {str(e)}")
            return None

    def _get_semantic_scholar_pdf_by_id(self, external_id: str) -> Optional[str]:
        """
        通过DOI或PMID在Semantic Scholar中查找论文PDF

        Args:
            external_id: DOI或PMID

        Returns:
            PDF链接或None
        """
        try:
            # 构建查询：使用DOI或PMID搜索
            query = f'"{external_id}"'
            url = "https://api.semanticscholar.org/graph/v1/paper/search"
            params = {
                "query": query,
                "limit": 3,
                "fields": "paperId,title,authors,year,isOpenAccess,openAccessPdf,url"
            }

            self.rate_limiter.wait()
            headers = {}
            if SEMANTIC_SCHOLAR_API_KEY:
                headers["x-api-key"] = SEMANTIC_SCHOLAR_API_KEY

            response = self.session.get(url, params=params, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            # 查找匹配的论文
            for paper in data.get('results', []):
                if paper.get('isOpenAccess') and paper.get('openAccessPdf'):
                    return paper['openAccessPdf'].get('url')
                if paper.get('url'):
                    return paper['url']

            return None

        except Exception as e:
            logging.error(f"通过ID查找Semantic Scholar PDF失败 - ID: {external_id}, 错误: {str(e)}")
            return None

    def _is_valid_doi(self, doi: str) -> bool:
        """
        验证DOI格式是否有效

        Args:
            doi: DOI字符串（可以是原始DOI或https://doi.org/URL格式）

        Returns:
            是否有效
        """
        if not doi:
            return False

        # 首先清理DOI：移除可能的URL前缀
        clean_doi = doi.strip()
        if clean_doi.startswith('https://doi.org/'):
            clean_doi = clean_doi.replace('https://doi.org/', '')
        elif clean_doi.startswith('http://dx.doi.org/'):
            clean_doi = clean_doi.replace('http://dx.doi.org/', '')
        elif clean_doi.startswith('doi:'):
            clean_doi = clean_doi.replace('doi:', '')

        # DOI格式验证：通常格式为 10.xxxx/xxxxx，需要至少11个字符的suffix
        # 有效的DOI应该包含足够的suffix字符来保证唯一性
        doi_pattern = r'^10\.\d{4,}\/.{11,}'
        if not re.match(doi_pattern, clean_doi):
            return False

        # 检查是否包含空格或其他无效字符
        if ' ' in clean_doi or '\n' in clean_doi:
            return False

        return True

    def _find_pdf_via_unpaywall(self, literature: Literature) -> bool:
        """
        通过Unpaywall API查找开放获取PDF

        Args:
            literature: 文献对象

        Returns:
            是否成功找到并下载PDF
        """
        try:
            if not literature.doi:
                logging.debug("无法使用Unpaywall - 缺少DOI")
                return False

            logging.info(f"尝试通过Unpaywall查找PDF: {literature.doi}")

            # Unpaywall API endpoint
            unpaywall_url = f"https://api.unpaywall.org/v2/{literature.doi}"
            headers = {
                "User-Agent": "Academic-Paper-Downloader/1.0 (mailto:your@email.com)"
            }

            self.rate_limiter.wait()
            response = self.session.get(unpaywall_url, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            # 检查是否有开放获取版本
            if data.get('is_oa') and data.get('best_oa_location'):
                oa_location = data['best_oa_location']
                if oa_location.get('url'):
                    pdf_url = oa_location['url']
                    logging.info(f"Unpaywall找到开放获取PDF: {pdf_url}")
                    if self._download_direct_pdf(pdf_url, literature):
                        self._cache_pdf_url(literature, pdf_url)
                        return True

            # 尝试查看所有OA位置
            oa_locations = data.get('oa_locations', [])
            for location in oa_locations:
                if location.get('url'):
                    pdf_url = location['url']
                    logging.debug(f"尝试Unpaywall OA位置: {pdf_url}")
                    if self._download_direct_pdf(pdf_url, literature):
                        self._cache_pdf_url(literature, pdf_url)
                        return True

            logging.info(f"Unpaywall未找到开放获取PDF: {literature.doi}")
            return False
        except Exception as e:
            logging.error(f"通过Unpaywall查找PDF失败: {str(e)}")
            return False

    def _find_pdf_via_google_scholar(self, literature: Literature) -> bool:
        """
        通过Google Scholar搜索查找PDF（作为最后手段）

        Args:
            literature: 文献对象

        Returns:
            是否成功找到并下载PDF
        """
        try:
            # 构建搜索查询
            query_parts = []
            if literature.title:
                query_parts.append(literature.title)
            if literature.authors:
                query_parts.append(" ".join(literature.authors[:2]))
            if literature.publication_date:
                query_parts.append(literature.publication_date.split('-')[0])

            search_query = " ".join(query_parts)
            if not search_query:
                logging.debug("无法使用Google Scholar - 缺少搜索信息")
                return False

            logging.info(f"尝试通过Google Scholar搜索PDF: {search_query[:50]}...")

            # Google Scholar搜索URL
            search_url = f"https://scholar.google.com/scholar?q={requests.utils.quote(search_query)}"
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
            }

            self.rate_limiter.wait()
            response = self.session.get(search_url, headers=headers, timeout=30)
            response.raise_for_status()

            # 查找PDF链接
            pdf_patterns = [
                r'href="([^"]+\.pdf[^"]*)"[^>]*class="[^"]*gs_or_ggsm[^"]*"',
                r'href="([^"]+\.pdf[^"]*)"[^>]*id="gs_or[^"]*"',
            ]

            for pattern in pdf_patterns:
                matches = re.findall(pattern, response.text)
                for pdf_url in matches[:5]:  # 尝试前5个结果
                    if pdf_url and self._download_direct_pdf(pdf_url, literature):
                        self._cache_pdf_url(literature, pdf_url)
                        return True

            logging.info(f"Google Scholar未找到PDF: {search_query[:50]}...")
            return False
        except Exception as e:
            logging.error(f"通过Google Scholar查找PDF失败: {str(e)}")
            return False

    def download_pdf(self, literature: Literature) -> bool:
        """
        主下载方法，按顺序尝试多种下载方式

        Args:
            literature: 文献对象

        Returns:
            是否下载成功
        """
        logging.debug(f"开始下载PDF - 文献ID: {literature.pmid or literature.doi or 'unknown'}, 标题: {literature.title[:30] if literature.title else '无标题'}")

        # 先检查缓存
        cached_url = self._get_cached_pdf_url(literature)
        if cached_url:
            logging.info(f"使用缓存的PDF链接: {cached_url}")
            if self._download_direct_pdf(cached_url, literature):
                return True
            else:
                logging.warning(f"缓存下载失败 - 移除缓存: {cached_url}")
                # 缓存失效，移除无效链接
                self._remove_cached_url(literature, cached_url)

        # 情况0：Semantic Scholar开放获取PDF链接（优先级最高）
        if literature.open_access_pdf_url:
            logging.info(f"尝试使用Semantic Scholar开放获取PDF链接: {literature.open_access_pdf_url}")
            if self._download_direct_pdf(literature.open_access_pdf_url, literature):
                self._cache_pdf_url(literature, literature.open_access_pdf_url)
                return True

        # 情况1：直接PDF链接
        if literature.url and literature.url.endswith('.pdf'):
            logging.info(f"尝试使用直接PDF链接: {literature.url}")
            if self._download_direct_pdf(literature.url, literature):
                self._cache_pdf_url(literature, literature.url)
                return True
        else:
            logging.debug(f"无直接PDF链接 - URL: {literature.url}, 是否PDF: {literature.url.endswith('.pdf') if literature.url else False}")

        # 情况2：PMC/PubMed Central PDF（针对PubMed文献）
        if literature.pmid and literature.source == "PubMed":
            logging.info(f"尝试从PMC提取PDF: PMC{literature.pmid}")
            if self._extract_pdf_from_pmc(literature):
                if literature.pdf_url:
                    self._cache_pdf_url(literature, literature.pdf_url)
                return True
        else:
            logging.debug(f"无PMC PDF - PMID: {literature.pmid}, 来源: {getattr(literature, 'source', 'unknown')}")

        # 情况3：通过DOI查找
        if literature.doi:
            logging.info(f"尝试通过DOI查找PDF: {literature.doi}")
            if self._find_pdf_via_doi(literature):
                if literature.pdf_url:
                    self._cache_pdf_url(literature, literature.pdf_url)
                return True
        else:
            logging.debug(f"无DOI PDF - DOI: {literature.doi}")

        # 情况4：通过DOI的Unpaywall开放获取查找（新增）
        if literature.doi:
            logging.info(f"尝试通过Unpaywall查找开放获取PDF: {literature.doi}")
            if self._find_pdf_via_unpaywall(literature):
                return True
        else:
            logging.debug(f"无DOI用于Unpaywall查找 - DOI: {literature.doi}")

        # 情况5：搜索查找
        logging.info(f"尝试通过搜索查找PDF")
        if self._find_pdf_via_search(literature):
            if literature.pdf_url:
                self._cache_pdf_url(literature, literature.pdf_url)
            return True

        # 情况6：尝试更多期刊网站提取
        if literature.url:
            logging.info(f"尝试从期刊网站提取PDF: {literature.url}")
            if self._extract_pdf_from_journal(literature.url, literature):
                if literature.pdf_url:
                    self._cache_pdf_url(literature, literature.pdf_url)
                return True
        else:
            logging.debug(f"无期刊网站PDF - URL: {literature.url}")

        # 情况7：Google Scholar搜索（最后手段）
        logging.info(f"尝试通过Google Scholar搜索PDF")
        if self._find_pdf_via_google_scholar(literature):
            return True

        logging.warning(f"所有下载方法都失败，无法下载PDF - 文献ID: {literature.pmid or literature.doi or 'unknown'}, 标题: {literature.title[:50] if literature.title else '无标题'}...")
        return False


class UnifiedLiteratureSearcher:
    """统一文献检索接口"""

    def __init__(self, config: Dict = None):
        """初始化检索器"""
        self.config = config or {}
        self.pubmed_searcher = PubMedSearcher(
            api_key=self.config.get("ncbi_api_key")
        )
        self.semantic_scholar_searcher = SemanticScholarSearcher(
            api_key=self.config.get("semantic_scholar_api_key")
        )
        self.query_generator = LiteratureSearchGenerator()
        self.pdf_downloader = PDFDownloader(
            download_dir=self.config.get("pdf_download_dir", "pdf_downloads"),
            rate_limit=self.config.get("pdf_download_rate_limit", 2.0)
        )

    def search_by_intent(self, intent: str, context: Dict = None, max_results: int = 50) -> Dict[str, List[Literature]]:
        """
        根据检索意图搜索文献

        Args:
            intent: 用户检索意图描述
            context: 额外的上下文信息
            max_results: 每个平台的最大返回结果数

        Returns:
            包含PubMed和Semantic Scholar检索结果的字典
        """
        # 生成检索句
        self.query_generator.last_intent = intent
        queries = self.query_generator.generate_both_queries(intent, context)

        # 执行检索
        results = {}

        # PubMed检索
        if queries[0]:
            try:
                pubmed_results = self.pubmed_searcher.search(
                    queries[0],
                    max_results=max_results,
                    **self._extract_pubmed_params(context)
                )
                results["pubmed"] = pubmed_results
                results["pubmed_query"] = queries[0]
            except Exception as e:
                logging.error(f"PubMed检索失败: {str(e)}")
                results["pubmed"] = []
                results["pubmed_error"] = str(e)
        else:
            results["pubmed"] = []
            results["pubmed_error"] = "检索句生成失败"

        # Semantic Scholar检索
        if queries[1]:
            try:
                ss_results = self.semantic_scholar_searcher.search(
                    queries[1],
                    max_results=max_results,
                    **self._extract_semantic_scholar_params(context)
                )
                results["semantic_scholar"] = ss_results
                results["semantic_scholar_query"] = queries[1]
            except Exception as e:
                logging.error(f"Semantic Scholar检索失败: {str(e)}")
                results["semantic_scholar"] = []
                results["semantic_scholar_error"] = str(e)
        else:
            results["semantic_scholar"] = []
            results["semantic_scholar_error"] = "检索句生成失败"

        return results

    def search_by_query(self, pubmed_query: str = None, semantic_scholar_query: str = None,
                       max_results: int = 50) -> Dict[str, List[Literature]]:
        """
        根据检索句搜索文献

        Args:
            pubmed_query: PubMed检索句
            semantic_scholar_query: Semantic Scholar检索句
            max_results: 每个平台的最大返回结果数

        Returns:
            包含PubMed和Semantic Scholar检索结果的字典
        """
        results = {}

        # PubMed检索
        if pubmed_query:
            try:
                pubmed_results = self.pubmed_searcher.search(
                    pubmed_query,
                    max_results=max_results
                )
                results["pubmed"] = pubmed_results
                results["pubmed_query"] = pubmed_query
            except Exception as e:
                logging.error(f"PubMed检索失败: {str(e)}")
                results["pubmed"] = []
                results["pubmed_error"] = str(e)

        # Semantic Scholar检索
        if semantic_scholar_query:
            try:
                ss_results = self.semantic_scholar_searcher.search(
                    semantic_scholar_query,
                    max_results=max_results
                )
                results["semantic_scholar"] = ss_results
                results["semantic_scholar_query"] = semantic_scholar_query
            except Exception as e:
                logging.error(f"Semantic Scholar检索失败: {str(e)}")
                results["semantic_scholar"] = []
                results["semantic_scholar_error"] = str(e)

        return results

    def download_pdfs(self, results: Dict, max_downloads: int = 10) -> Dict:
        """
        为检索结果下载PDF

        Args:
            results: 检索结果字典
            max_downloads: 最大下载数量

        Returns:
            下载结果的统计信息
        """
        download_stats = {
            "total": 0,
            "success": 0,
            "failed": 0,
            "skipped": 0,
            "pubmed": {"success": 0, "failed": 0},
            "semantic_scholar": {"success": 0, "failed": 0},
            "timing": {
                "total_download_time": 0.0,
                "average_download_time": 0.0,
                "download_times": []
            }
        }

        # 下载PubMed文献的PDF
        pubmed_results = results.get("pubmed", [])
        for i, literature in enumerate(pubmed_results):
            if i >= max_downloads:
                break

            download_stats["total"] += 1
            try:
                if self.pdf_downloader.download_pdf(literature):
                    download_stats["success"] += 1
                    download_stats["pubmed"]["success"] += 1
                    logging.info(f"成功下载第 {i+1} 篇PubMed文献的PDF")
                else:
                    download_stats["failed"] += 1
                    download_stats["pubmed"]["failed"] += 1
                    logging.warning(f"无法下载第 {i+1} 篇PubMed文献的PDF")
            except Exception as e:
                download_stats["failed"] += 1
                download_stats["pubmed"]["failed"] += 1
                logging.error(f"下载第 {i+1} 篇PubMed文献PDF失败: {str(e)}")

        # 下载Semantic Scholar文献的PDF
        ss_results = results.get("semantic_scholar", [])
        for i, literature in enumerate(ss_results):
            if i >= max_downloads:
                break

            download_stats["total"] += 1
            try:
                if self.pdf_downloader.download_pdf(literature):
                    download_stats["success"] += 1
                    download_stats["semantic_scholar"]["success"] += 1
                    logging.info(f"成功下载第 {i+1} 篇Semantic Scholar文献的PDF")
                else:
                    download_stats["failed"] += 1
                    download_stats["semantic_scholar"]["failed"] += 1
                    logging.warning(f"无法下载第 {i+1} 篇Semantic Scholar文献的PDF")
            except Exception as e:
                download_stats["failed"] += 1
                download_stats["semantic_scholar"]["failed"] += 1
                logging.error(f"下载第 {i+1} 篇Semantic Scholar文献PDF失败: {str(e)}")

        # Calculate download timing statistics
        download_times = self.pdf_downloader.download_times
        if download_times:
            download_stats["timing"]["download_times"] = download_times
            download_stats["timing"]["total_download_time"] = sum(download_times)
            download_stats["timing"]["average_download_time"] = sum(download_times) / len(download_times)
            logging.info(f"下载完成统计 - 总下载时间: {download_stats['timing']['total_download_time']:.2f}秒, "
                        f"平均下载时间: {download_stats['timing']['average_download_time']:.2f}秒, "
                        f"成功下载数量: {len(download_times)}")
        else:
            logging.info("没有成功下载的PDF文件，无法计算下载时间统计")

        return download_stats

    def save_search_results(self, results: Dict, output_dir: str = "search_results") -> str:
        """
        保存检索结果到文件

        Args:
            results: 检索结果字典
            output_dir: 输出目录

        Returns:
            保存的文件路径
        """
        if not os.path.exists(output_dir):
            os.makedirs(output_dir)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_file = os.path.join(output_dir, f"literature_search_{timestamp}.json")

        # 转换结果为可序列化的格式
        serializable_results = {
            "timestamp": datetime.now().isoformat(),
            "pubmed": {
                "results": [lit.to_dict() for lit in results.get("pubmed", [])],
                "query": results.get("pubmed_query", ""),
                "error": results.get("pubmed_error", None)
            },
            "semantic_scholar": {
                "results": [lit.to_dict() for lit in results.get("semantic_scholar", [])],
                "query": results.get("semantic_scholar_query", ""),
                "error": results.get("semantic_scholar_error", None)
            }
        }

        try:
            with open(output_file, 'w', encoding='utf-8') as f:
                json.dump(serializable_results, f, ensure_ascii=False, indent=2)
            logging.info(f"检索结果已保存至: {output_file}")
            return output_file
        except Exception as e:
            logging.error(f"保存检索结果失败: {str(e)}")
            return ""

    def _extract_pubmed_params(self, context: Dict) -> Dict:
        """从上下文中提取PubMed特定参数"""
        if not context:
            return {}

        params = {}
        if "year_range" in context:
            year_range = context["year_range"]
            if isinstance(year_range, str) and "-" in year_range:
                start_year, end_year = year_range.split("-")
                params["mindate"] = start_year
                params["maxdate"] = end_year

        if "sort" in context:
            params["sort"] = context["sort"]

        return params

    def _extract_semantic_scholar_params(self, context: Dict) -> Dict:
        """从上下文中提取Semantic Scholar特定参数"""
        if not context:
            return {}

        params = {}
        if "year" in context:
            params["year"] = context["year"]

        if "venue" in context:
            params["venue"] = context["venue"]

        return params

    def classify_literature_oa(self, results: Dict, check_unpaywall: bool = True) -> Dict:
        """
        对检索结果进行OA分类

        Args:
            results: 检索结果字典
            check_unpaywall: 是否通过Unpaywall API检查

        Returns:
            包含OA分类统计和标记结果的字典
        """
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
            oa_status = self.pdf_downloader.classify_oa_status(literature, check_unpaywall)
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
            oa_status = self.pdf_downloader.classify_oa_status(literature, check_unpaywall)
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

        return classification_stats

    def search_by_identifier(self, identifier: str, id_type: str = "auto") -> Optional[Literature]:
        """
        通过标识符检索文献

        Args:
            identifier: PMID、Semantic Scholar ID或DOI
            id_type: "pmid", "semantic_scholar", "doi", 或"auto"自动检测

        Returns:
            Literature对象或None
        """
        if not identifier or not identifier.strip():
            logging.warning("标识符为空，无法检索")
            return None

        identifier = identifier.strip()
        logging.info(f"通过标识符检索文献 - ID: {identifier}, 类型: {id_type}")

        # 自动检测ID类型
        if id_type == "auto":
            id_type = self._detect_id_type(identifier)

        try:
            if id_type == "pmid":
                return self.pubmed_searcher.search_by_pmid(identifier)
            elif id_type == "semantic_scholar":
                return self.semantic_scholar_searcher.search_by_paper_id(identifier)
            elif id_type == "doi":
                # 通过Semantic Scholar或Crossref查找DOI
                return self._search_by_doi(identifier)
            else:
                logging.error(f"不支持的ID类型: {id_type}")
                return None
        except Exception as e:
            logging.error(f"通过标识符检索文献失败 - ID: {identifier}, 错误: {str(e)}")
            return None

    def _detect_id_type(self, identifier: str) -> str:
        """
        自动检测标识符类型

        Args:
            identifier: 标识符字符串

        Returns:
            "pmid", "semantic_scholar", 或"doi"
        """
        # PMID检测：纯数字，通常8位
        if identifier.isdigit() and len(identifier) <= 8:
            return "pmid"

        # DOI检测：包含"10."前缀或"/"符号
        if identifier.startswith("10.") or "/" in identifier or identifier.startswith("doi:"):
            return "doi"

        # 默认假设为Semantic Scholar ID（通常是字母数字组合）
        return "semantic_scholar"

    def _search_by_doi(self, doi: str) -> Optional[Literature]:
        """
        通过DOI检索文献

        Args:
            doi: 文献DOI

        Returns:
            Literature对象或None
        """
        # 方法1：使用Semantic Scholar API
        try:
            ss_results = self.semantic_scholar_searcher.search(f'"{doi}"', max_results=3)
            if ss_results:
                # 查找DOI匹配的文献
                for literature in ss_results:
                    if literature.doi and literature.doi.lower() == doi.lower():
                        return literature
        except:
            pass

        # 方法2：使用Crossref API
        try:
            crossref_url = f"https://api.crossref.org/works/{doi}"
            self.pdf_downloader.rate_limiter.wait()
            response = self.pdf_downloader.session.get(crossref_url, timeout=30)
            response.raise_for_status()
            data = response.json()
            message = data.get('message', {})

            # 提取文献信息
            title = message.get('title', [''])[0] if message.get('title') else ""
            if not title:
                return None

            authors = []
            author_data = message.get('author', [])
            for author in author_data[:5]:  # 限制作者数量
                if isinstance(author, dict):
                    name = author.get('name', '')
                    if name:
                        authors.append(name)

            literature = Literature(
                title=title,
                authors=authors,
                abstract="",
                publication_date=str(message.get('created', {}).get('date-parts', [[None]])[0][0]) if message.get('created') else "",
                journal=message.get('container-title', [''])[0] if message.get('container-title') else "",
                doi=doi,
                source="Crossref"
            )
            return literature
        except:
            pass

        return None

    def download_by_identifier(self, identifier: str, id_type: str = "auto") -> bool:
        """
        通过标识符直接下载文献PDF

        Args:
            identifier: PMID、Semantic Scholar ID或DOI
            id_type: "pmid", "semantic_scholar", "doi", 或"auto"自动检测

        Returns:
            是否下载成功
        """
        literature = self.search_by_identifier(identifier, id_type)
        if not literature:
            logging.error(f"无法找到标识符对应的文献: {identifier}")
            return False

        # 先进行OA分类
        self.pdf_downloader.classify_oa_status(literature)

        # 尝试下载PDF
        success = self.pdf_downloader.download_pdf(literature)
        if success:
            logging.info(f"成功下载标识符对应的PDF - ID: {identifier}, 标题: {literature.title[:50]}...")
        else:
            logging.warning(f"无法下载标识符对应的PDF - ID: {identifier}, 标题: {literature.title[:50]}..., OA状态: {literature.oa_status}")

        return success


class LiteratureSearchGenerator:
    """文献检索句生成器"""

    def __init__(self, config: Dict = AZURE_OPENAI_CONFIG):
        """初始化LLM客户端"""
        self.client = None
        self.model = config["deployment"]

        # 只有当API key存在时才初始化客户端
        if config.get("subscription_key"):
            try:
                self.client = AzureOpenAI(
                    azure_endpoint=config["endpoint"],
                    api_key=config["subscription_key"],
                    api_version=config["api_version"]
                )
                logging.info("Azure OpenAI客户端初始化成功")
            except Exception as e:
                logging.error(f"Azure OpenAI客户端初始化失败: {str(e)}")
                self.client = None
        else:
            logging.warning("未提供Azure OpenAI API key，将使用手动生成的检索句")

    def _generate_manual_pubmed_query(self, intent: str, context: Dict = None) -> str:
        """
        手动生成PubMed检索句（当LLM不可用时）

        Args:
            intent: 用户检索意图描述
            context: 额外的上下文信息

        Returns:
            PubMed格式的检索句
        """
        # 简单的关键词提取和组合
        intent_lower = intent.lower()

        # 肿瘤相关关键词
        tumor_keywords = ["tumor", "cancer", "carcinoma", "neoplasm", "tumour", "malignant"]

        # 免疫相关关键词
        immune_keywords = ["immune", "immunotherapy", "checkpoint", "pd-1", "pd-l1", "ctla-4"]

        # 从意图中提取关键信息
        query_parts = []

        # 添加肿瘤相关词
        for keyword in tumor_keywords:
            if keyword in intent_lower:
                query_parts.append(f'"{keyword}"[TIAB]')

        # 添加免疫相关词
        for keyword in immune_keywords:
            if keyword in intent_lower:
                query_parts.append(f'"{keyword}"[TIAB]')

        # 如果没找到特定关键词，使用意图中的主要名词
        if not query_parts:
            words = intent.split()
            for word in words[:3]:  # 取前3个词
                if len(word) > 3:  # 忽略太短的词
                    query_parts.append(f'"{word}"[TIAB]')

        # 组合查询
        if len(query_parts) > 1:
            query = " AND ".join(query_parts)
        elif query_parts:
            query = query_parts[0]
        else:
            query = intent  # 备选方案

        # 添加时间范围（如果提供了）
        if context and "year_range" in context:
            year_range = context["year_range"]
            if "-" in year_range:
                start, end = year_range.split("-")
                query += f" AND ({start}[PDAT] : {end}[PDAT])"

        return query

    def _generate_manual_semantic_scholar_query(self, intent: str, context: Dict = None) -> str:
        """
        手动生成Semantic Scholar检索句（当LLM不可用时）

        Args:
            intent: 用户检索意图描述
            context: 额外的上下文信息

        Returns:
            Semantic Scholar格式的检索句
        """
        # 简单的关键词提取和组合
        intent_lower = intent.lower()

        # 肿瘤相关关键词
        tumor_keywords = ["tumor", "cancer", "carcinoma", "neoplasm", "tumour", "malignant"]

        # 免疫相关关键词
        immune_keywords = ["immune", "immunotherapy", "checkpoint", "pd-1", "pd-l1", "ctla-4"]

        # 从意图中提取关键信息
        query_parts = []

        # 添加肿瘤相关词
        for keyword in tumor_keywords:
            if keyword in intent_lower:
                query_parts.append(f'"{keyword}"')

        # 添加免疫相关词
        for keyword in immune_keywords:
            if keyword in intent_lower:
                query_parts.append(f'"{keyword}"')

        # 如果没找到特定关键词，使用意图中的主要名词
        if not query_parts:
            words = intent.split()
            for word in words[:3]:  # 取前3个词
                if len(word) > 3:  # 忽略太短的词
                    query_parts.append(f'"{word}"')

        # 组合查询（Semantic Scholar使用OR连接更合适）
        if len(query_parts) > 1:
            query = " OR ".join(query_parts)
        elif query_parts:
            query = query_parts[0]
        else:
            query = intent  # 备选方案

        return query
    """文献检索句生成器"""

    def __init__(self, config: Dict = AZURE_OPENAI_CONFIG):
        """初始化LLM客户端"""
        self.client = None
        self.model = config["deployment"]

        # 只有当API key存在时才初始化客户端
        if config.get("subscription_key"):
            try:
                self.client = AzureOpenAI(
                    azure_endpoint=config["endpoint"],
                    api_key=config["subscription_key"],
                    api_version=config["api_version"]
                )
                logging.info("Azure OpenAI客户端初始化成功")
            except Exception as e:
                logging.error(f"Azure OpenAI客户端初始化失败: {str(e)}")
                self.client = None
        else:
            logging.warning("未提供Azure OpenAI API key，将使用手动生成的检索句")

    def generate_pubmed_query(self, intent: str, context: Dict = None) -> str:
        """
        生成PubMed检索句

        Args:
            intent: 用户检索意图描述
            context: 额外的上下文信息

        Returns:
            PubMed格式的检索句
        """
        # 如果客户端未初始化，使用手动生成的检索句
        if self.client is None:
            logging.warning("Azure OpenAI客户端未初始化，使用手动生成的检索句")
            return self._generate_manual_pubmed_query(intent, context)

        prompt = self._construct_pubmed_prompt(intent, context)

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "system",
                        "content": """你是一个专业的医学文献检索专家，擅长生成PubMed检索句。
根据用户的检索意图，生成符合PubMed语法的精确检索句。需要考虑：
1. 使用正确的PubMed字段标签（[TIAB], [MeSH], [AU]等）
2. 合理使用布尔运算符（AND, OR, NOT）
3. 考虑同义词和近义词
4. 处理肿瘤免疫相关术语
5. 返回只包含检索句，不要额外解释"""
                    },
                    {"role": "user", "content": prompt}
                ],
                max_completion_tokens=20000
            )

            return response.choices[0].message.content.strip()

        except Exception as e:
            logging.error(f"生成PubMed检索句失败: {str(e)}")
            # 失败时使用手动生成的检索句作为备选
            return self._generate_manual_pubmed_query(intent, context)

    def generate_semantic_scholar_query(self, intent: str, context: Dict = None) -> str:
        """
        生成Semantic Scholar检索句

        Args:
            intent: 用户检索意图描述
            context: 额外的上下文信息

        Returns:
            Semantic Scholar格式的检索句
        """
        # 如果客户端未初始化，使用手动生成的检索句
        if self.client is None:
            logging.warning("Azure OpenAI客户端未初始化，使用手动生成的检索句")
            return self._generate_manual_semantic_scholar_query(intent, context)

        prompt = self._construct_semantic_scholar_prompt(intent, context)

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "system",
                        "content": """你是一个专业的学术文献检索专家，擅长生成Semantic Scholar检索句。
根据用户的检索意图，生成符合Semantic Scholar搜索语法的检索句。需要考虑：

IMPORTANT - Semantic Scholar API语法限制：
1. 不支持嵌套的field:(...)语法，例如：author:(name:"John" AND affiliation:"Harvard")
2. 对复杂查询有长度限制，保持查询简洁
3. year参数应该作为URL参数，而不是查询字符串的一部分（不要在查询中使用year:）
4. 不支持venue:和author:等字段的复杂组合，避免使用这些字段的高级语法
5. 避免使用过于复杂的布尔逻辑嵌套
6. title:、abstract:等字段搜索要简洁，避免过多嵌套
7. 返回只包含检索句，不要额外解释"""
                    },
                    {"role": "user", "content": prompt}
                ],
                max_completion_tokens=20000
            )

            query = response.choices[0].message.content.strip()

            # 后处理：移除不符合API语法的部分
            query = self._clean_semantic_scholar_query(query)

            return query

        except Exception as e:
            logging.error(f"生成Semantic Scholar检索句失败: {str(e)}")
            # 失败时使用手动生成的检索句作为备选
            return self._generate_manual_semantic_scholar_query(intent, context)

    def _construct_pubmed_prompt(self, intent: str, context: Dict) -> str:
        """构建PubMed提示词"""
        base_prompt = f"""
用户检索意图：{intent}

请生成PubMed检索句，要求：
1. 使用标准的PubMed语法
2. 包含肿瘤和免疫相关术语的MeSH词和自由词
3. 考虑同义词和近义词的组合
4. 合理使用字段标签如[TIAB]、[MeSH]、[AU]等
5. 可以包含时间范围、文献类型等限制条件
"""
        if context:
            base_prompt += f"\n额外上下文：{json.dumps(context, ensure_ascii=False)}"

        return base_prompt

    def _construct_semantic_scholar_prompt(self, intent: str, context: Dict) -> str:
        """构建Semantic Scholar提示词"""
        base_prompt = f"""
用户检索意图：{intent}

请生成Semantic Scholar检索句，要求：
1. 使用简单的关键词搜索，避免复杂的嵌套field语法
2. 考虑肿瘤免疫学的专业术语和关键词
3. 合理使用引号和布尔运算符（AND, OR）
4. 年份作为过滤条件处理，不要在查询中使用year:字段
5. venue/journal名称可以作为简单关键词搜索，避免使用venue:字段
6. 避免使用author:字段的复杂组合
"""
        if context:
            base_prompt += f"\n额外上下文：{json.dumps(context, ensure_ascii=False)}"

        return base_prompt

    def _clean_semantic_scholar_query(self, query: str) -> str:
        """
        清理Semantic Scholar查询，移除不符合API语法的部分

        Args:
            query: 原始查询

        Returns:
            清理后的查询
        """
        if not query:
            return ""

        import re

        # 1. 移除嵌套的field语法（如 author:(name:"John" AND ...)）
        nested_pattern = r'\w+:\(\s*(?:"[^"]*"|\'[^\']*\'|[^\(\)]+)\s*(?:\s+(?:AND|OR)\s+(?:"[^"]*"|\'[^\']*\'|[^\(\)]+))*\s*\)'
        query = re.sub(nested_pattern, '', query)

        # 2. 移除year:字段（年份应作为URL参数）
        query = re.sub(r'year:\s*\d{4}(?:\s*-\s*\d{4})?', '', query)

        # 3. 移除field:语法前缀，转换为简单关键词
        query = re.sub(r'\b(title|abstract|venue|journal|author|abstract):\s*', '', query)

        # 4. 简化复杂的布尔逻辑
        # 计算OR/AND的数量，如果太多则简化查询
        or_count = len(re.findall(r'\bOR\b', query))
        and_count = len(re.findall(r'\bAND\b', query))

        # 如果查询太复杂（超过3个OR或2个AND），则提取核心关键词
        if or_count > 3 or and_count > 2:
            # 提取引号内的短语和主要关键词
            quoted_phrases = re.findall(r'"([^"]*)"', query)
            main_keywords = []

            # 提取主要概念（前3个重要术语）
            if 'tumor microenvironment' in query.lower() or 'tme' in query.lower():
                main_keywords.append('tumor microenvironment')
            if 'immune checkpoint' in query.lower() or 'ici' in query.lower():
                main_keywords.append('immune checkpoint inhibitors')
            if 'pd-1' in query.lower() or 'pd-l1' in query.lower():
                main_keywords.append('PD-1')
            if 'treg' in query.lower() or 'regulatory t' in query.lower():
                main_keywords.append('Treg')
            if 'non-small cell lung cancer' in query.lower() or 'nsclc' in query.lower():
                main_keywords.append('NSCLC')
            if 'adverse event' in query.lower() or 'irae' in query.lower():
                main_keywords.append('adverse events')

            # 如果有引号短语，优先使用
            if quoted_phrases:
                query = ' '.join(quoted_phrases[:2])  # 只保留前2个短语
            elif main_keywords:
                query = ' '.join(main_keywords[:2])  # 只保留前2个关键词
            else:
                query = "tumor microenvironment immune checkpoint inhibitors"

            return query

        # 5. 修复多余的AND/OR
        query = re.sub(r'\b(AND|OR)\b\s+\b(AND|OR)\b', r'\1', query)
        query = re.sub(r'^\s*(AND|OR)\s+', '', query)
        query = re.sub(r'\s+(AND|OR)\s*$', '', query)

        # 6. 清理空括号和多余空格
        query = re.sub(r'\(\s*\)', '', query)
        query = re.sub(r'\s+', ' ', query)
        query = query.strip()

        # 7. 如果查询仍然太长（超过200字符），截断
        if len(query) > 200:
            # 保留前200字符，但确保在单词边界
            query = query[:200]
            last_space = query.rfind(' ')
            if last_space > 150:  # 确保不会太短
                query = query[:last_space]

        # 8. 如果查询为空或太短，使用默认关键词
        if not query or len(query) < 3:
            query = "tumor microenvironment immune checkpoint inhibitors"

        return query

    def generate_both_queries(self, intent: str, context: Dict = None) -> Tuple[str, str]:
        """
        同时生成PubMed和Semantic Scholar检索句

        Args:
            intent: 用户检索意图描述
            context: 额外的上下文信息

        Returns:
            tuple: (pubmed_query, semantic_scholar_query)
        """
        pubmed_query = self.generate_pubmed_query(intent, context)
        semantic_scholar_query = self.generate_semantic_scholar_query(intent, context)

        return pubmed_query, semantic_scholar_query

    def save_queries(self, queries: Tuple[str, str], output_file: str = None):
        """
        保存生成的检索句到文件

        Args:
            queries: (pubmed_query, semantic_scholar_query) 元组
            output_file: 输出文件路径，如果为None则使用默认路径
        """
        if output_file is None:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_file = f"queries_{timestamp}.json"

        query_data = {
            "pubmed_query": queries[0],
            "semantic_scholar_query": queries[1],
            "timestamp": datetime.now().isoformat(),
            "intent": getattr(self, 'last_intent', 'Unknown')
        }

        try:
            with open(output_file, 'w', encoding='utf-8') as f:
                json.dump(query_data, f, ensure_ascii=False, indent=2)
            print(f"检索句已保存至: {output_file}")
        except Exception as e:
            print(f"保存检索句失败: {str(e)}")


class UnifiedPDFDownloader(PDFDownloader):
    """统一PDF下载器 - 整合PDF下载和文献检索功能

    这个类继承自PDFDownloader，增加了文献检索能力：
    1. 用户输入意图，利用LLM生成检索句，检索和下载文献
    2. 用户输入PubMed id、Semantic Scholar id或DOI直接检索下载
    3. 检索到的文献分为OA和非OA
    """

    def __init__(self, config: Dict = None):
        """
        初始化统一PDF下载器

        Args:
            config: 配置字典，包含以下可选参数：
                - ncbi_api_key: PubMed API密钥
                - semantic_scholar_api_key: Semantic Scholar API密钥
                - pdf_download_dir: PDF下载目录
                - pdf_download_rate_limit: PDF下载频率限制
        """
        # 先初始化PDFDownloader基类
        pdf_download_dir = config.get("pdf_download_dir", "pdf_downloads") if config else "pdf_downloads"
        rate_limit = config.get("pdf_download_rate_limit", 2.0) if config else 2.0
        super().__init__(download_dir=pdf_download_dir, rate_limit=rate_limit)

        # 初始化文献检索器
        self.searcher = UnifiedLiteratureSearcher(config)
        self.config = config or {}

        # 初始化查询生成器
        self.query_generator = LiteratureSearchGenerator()

        logging.info("统一PDF下载器初始化完成")

    def download_pdf(self, literature: Literature, force: bool = False) -> bool:
        """
        下载单篇文献的PDF（重写父类方法以支持force参数）

        Args:
            literature: 文献对象
            force: 是否强制重新下载（忽略缓存）

        Returns:
            是否下载成功
        """
        # 如果强制下载，需要先清除缓存
        if force:
            cache_key = self._get_cache_key(literature)
            if cache_key and cache_key in self._url_cache:
                del self._url_cache[cache_key]
                self._save_cache()

        # 进行OA分类
        self.classify_oa_status(literature)

        # 调用父类的下载方法
        return super().download_pdf(literature)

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
        # 生成检索句
        self.query_generator.last_intent = intent
        queries = self.query_generator.generate_both_queries(intent, context)

        # 执行检索
        return self.searcher.search_by_query(
            pubmed_query=queries[0],
            semantic_scholar_query=queries[1],
            max_results=max_results
        )

    def search_by_id(self, identifier: str, id_type: str = "auto") -> Optional[Literature]:
        """
        通过标识符检索文献（PMID、DOI、Semantic Scholar ID）

        Args:
            identifier: PMID、Semantic Scholar ID或DOI
            id_type: "pmid"、"semantic_scholar"、"doi" 或 "auto" 自动检测

        Returns:
            Literature对象或None
        """
        return self.searcher.search_by_identifier(identifier, id_type)

    def download_by_id(self, identifier: str, id_type: str = "auto") -> bool:
        """
        通过标识符直接下载文献PDF

        Args:
            identifier: PMID、Semantic Scholar ID或DOI
            id_type: "pmid"、"semantic_scholar"、"doi" 或 "auto" 自动检测

        Returns:
            是否下载成功
        """
        return self.searcher.download_by_identifier(identifier, id_type)

    def classify_literature_oa(self, results: Dict, check_unpaywall: bool = True) -> Dict:
        """
        对检索结果进行OA分类

        Args:
            results: 检索结果字典
            check_unpaywall: 是否通过Unpaywall API检查

        Returns:
            包含OA分类统计和标记结果的字典
        """
        return self.searcher.classify_literature_oa(results, check_unpaywall)

    def filter_open_access(self, results: Dict) -> Dict[str, List[Literature]]:
        """
        从检索结果中过滤出开放获取文献

        Args:
            results: 检索结果字典

        Returns:
            仅包含开放获取文献的字典
        """
        return self.searcher.filter_open_access(results)


class LiteratureDownloader:
    """文献下载器高级API，提供简洁的调用接口
    注意：这个类现在只是UnifiedPDFDownloader的轻量级包装器，用于向后兼容
    """

    def __init__(self, config: Dict = None):
        """
        初始化文献下载器

        Args:
            config: 配置字典，包含以下可选参数：
                - ncbi_api_key: PubMed API密钥
                - semantic_scholar_api_key: Semantic Scholar API密钥
                - pdf_download_dir: PDF下载目录
                - pdf_download_rate_limit: PDF下载频率限制
        """
        self.downloader = UnifiedPDFDownloader(config)
        self.config = config or {}
        logging.info("文献下载器API初始化完成")

    def search_and_download(self, query: str, max_results: int = 10,
                           download_pdfs: bool = True, classify_oa: bool = True) -> Dict:
        """
        搜索并下载文献的一键方法

        Args:
            query: 检索意图或关键词
            max_results: 每个平台的最大检索结果数
            download_pdfs: 是否自动下载PDF
            classify_oa: 是否自动进行OA分类

        Returns:
            包含检索结果、下载统计和OA分类的字典
        """
        result = {
            "search_results": None,
            "download_stats": None,
            "oa_statistics": None,
            "success": False,
            "error": None
        }

        try:
            # 步骤1：执行检索
            logging.info(f"开始检索文献 - 查询: {query}")
            search_results = self.downloader.search_by_intent(
                query, max_results=max_results
            )
            result["search_results"] = search_results

            # 步骤2：OA分类
            if classify_oa:
                logging.info("开始OA分类")
                oa_stats = self.downloader.classify_literature_oa(search_results)
                result["oa_statistics"] = oa_stats
                logging.info(f"OA分类完成 - 开放获取: {oa_stats['open_access']}/{oa_stats['total']} ({oa_stats['oa_percentage']}%)")

            # 步骤3：下载PDF
            if download_pdfs:
                logging.info("开始下载PDF")
                download_stats = self.downloader.download_pdfs(search_results, max_downloads=max_results)
                result["download_stats"] = download_stats
                logging.info(f"PDF下载完成 - 成功: {download_stats['success']}, 失败: {download_stats['failed']}")

            result["success"] = True
            logging.info("文献搜索下载流程完成")

        except Exception as e:
            error_msg = f"搜索下载流程失败: {str(e)}"
            logging.error(error_msg)
            result["error"] = error_msg
            result["success"] = False

        return result

    def get_literature_by_id(self, identifier: str, id_type: str = "auto") -> Optional[Literature]:
        """
        通过ID获取文献信息

        Args:
            identifier: PMID、Semantic Scholar ID或DOI
            id_type: "pmid", "semantic_scholar", "doi", 或"auto"自动检测

        Returns:
            Literature对象或None
        """
        return self.downloader.search_by_id(identifier, id_type)

    def download_pdf(self, literature: Literature, force: bool = False) -> bool:
        """
        下载单篇文献的PDF

        Args:
            literature: 文献对象
            force: 是否强制重新下载（忽略缓存）

        Returns:
            是否下载成功
        """
        return self.downloader.download_pdf(literature, force)

    def get_oa_statistics(self, results: Dict) -> Dict:
        """
        获取OA统计信息

        Args:
            results: 检索结果字典

        Returns:
            OA统计字典
        """
        return self.downloader.classify_literature_oa(results)

    def filter_open_access(self, results: Dict) -> Dict[str, List[Literature]]:
        """
        过滤出开放获取文献

        Args:
            results: 检索结果字典

        Returns:
            仅包含开放获取文献的字典
        """
        return self.downloader.filter_open_access(results)

    def download_by_identifier(self, identifier: str, id_type: str = "auto") -> bool:
        """
        通过标识符直接下载文献PDF

        Args:
            identifier: PMID、Semantic Scholar ID或DOI
            id_type: "pmid", "semantic_scholar", "doi", 或"auto"自动检测

        Returns:
            是否下载成功
        """
        return self.downloader.download_by_id(identifier, id_type)

    def save_results(self, results: Dict, output_dir: str = None, prefix: str = "literature") -> str:
        """
        保存检索结果到文件

        Args:
            results: 检索结果字典
            output_dir: 输出目录
            prefix: 文件名前缀

        Returns:
            保存的文件路径
        """
        if output_dir is None:
            output_dir = self.config.get("output_dir", "search_results")

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_file = os.path.join(output_dir, f"{prefix}_{timestamp}.json")

        try:
            # 确保输出目录存在
            if not os.path.exists(output_dir):
                os.makedirs(output_dir)

            # 转换结果为可序列化的格式
            serializable_results = {
                "timestamp": datetime.now().isoformat(),
                "config": self.config,
                "pubmed": {
                    "results": [lit.to_dict() for lit in results.get("pubmed", [])],
                    "query": results.get("pubmed_query", ""),
                    "error": results.get("pubmed_error", None)
                },
                "semantic_scholar": {
                    "results": [lit.to_dict() for lit in results.get("semantic_scholar", [])],
                    "query": results.get("semantic_scholar_query", ""),
                    "error": results.get("semantic_scholar_error", None)
                }
            }

            # 添加OA统计信息
            if results.get("oa_statistics"):
                serializable_results["oa_statistics"] = results["oa_statistics"]

            # 添加下载统计信息
            if results.get("download_stats"):
                serializable_results["download_stats"] = results["download_stats"]

            with open(output_file, 'w', encoding='utf-8') as f:
                json.dump(serializable_results, f, ensure_ascii=False, indent=2)

            logging.info(f"结果已保存至: {output_file}")
            return output_file

        except Exception as e:
            logging.error(f"保存结果失败: {str(e)}")
            return ""