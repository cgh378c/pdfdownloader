"""意图搜索 + PDF 下载 一体化服务。

公共入口：

- :class:`Literature` 共用的数据结构
- :class:`IntentSearchService` 意图搜索（LLM + PubMed + Crossref）
- :class:`PDFDownloader` Europe PMC / NCBI PMC 浏览器兜底下载
- :data:`app` Flask 应用，可被 gunicorn 等 WSGI 服务器启动
"""

from .literature import Literature
from .pdf_downloader import PDFDownloader
from .searcher import IntentSearchService, LiteratureSearchGenerator, PubMedSearcher

__all__ = [
    "IntentSearchService",
    "Literature",
    "LiteratureSearchGenerator",
    "PDFDownloader",
    "PubMedSearcher",
]
