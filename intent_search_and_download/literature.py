"""文献元数据。

意图搜索与 PDF 下载共用同一个 ``Literature`` 数据类，避免出现两份字段不一致
的实现。下载器只读取 ``pmid`` / ``doi`` / ``title`` 等少量字段；其余字段
仅在搜索响应里返回给调用方。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional


@dataclass
class Literature:
    title: str
    authors: list[str] = field(default_factory=list)
    abstract: str = ""
    publication_date: str = ""
    journal: str = ""
    doi: Optional[str] = None
    pmid: Optional[str] = None
    semantic_scholar_id: Optional[str] = None
    url: Optional[str] = None
    citation_count: Optional[int] = None
    source: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
