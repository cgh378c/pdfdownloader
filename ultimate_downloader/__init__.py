"""ultimate_downloader 包：文献检索 + PDF 下载工具。

显式声明为 regular package（而非 PEP 420 命名空间包），方便包级元信息、
``__all__`` 与外部 ``from ultimate_downloader import PDFDownloader`` 这种
顶层导入。
"""

from .literature_searcher import Literature, LiteratureSearcher
from .pdf_downloader import NCBIPMCBrowserDownloader, PDFDownloader

__all__ = [
    "Literature",
    "LiteratureSearcher",
    "NCBIPMCBrowserDownloader",
    "PDFDownloader",
]
