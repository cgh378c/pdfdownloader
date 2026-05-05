#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""意图搜索 + PDF 下载 一体化 API。

合并了原来的 ``intent_search_api`` 和 ``download_api``，所有 HTTP 路由集中在
本文件里：

- ``GET /health``                  健康检查
- ``POST /api/search``             意图搜索（LLM 生成 PubMed 检索句）
- ``POST /api/search/pmid``        通过 PMID 取单篇文献
- ``POST /api/search/doi``         通过 DOI（Crossref）取单篇文献
- ``POST /api/download/single``    下载单篇 PDF
- ``POST /api/download``           批量下载，可直接转发 ``/api/search`` 的响应
- ``GET /api/files/<filename>``    取回已生成的 PDF 文件
"""

from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

try:
    from .literature import Literature
    from .pdf_downloader import PDFDownloader
    from .searcher import IntentSearchService
except ImportError:  # 允许 ``python api.py`` 直接运行
    from literature import Literature  # type: ignore
    from pdf_downloader import PDFDownloader  # type: ignore
    from searcher import IntentSearchService  # type: ignore


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEFAULT_DOWNLOAD_DIR = os.environ.get("PDFDOWNLOADER_DOWNLOAD_DIR", "downloads")
DEFAULT_MAX_WORKERS = int(os.environ.get("PDFDOWNLOADER_MAX_WORKERS", "1") or 1)
MAX_ALLOWED_WORKERS = int(os.environ.get("PDFDOWNLOADER_MAX_WORKERS_LIMIT", "8") or 8)
MAX_SEARCH_RESULTS = int(os.environ.get("INTENT_SEARCH_MAX_RESULTS", "1000") or 1000)
DEFAULT_SEARCH_RESULTS = int(os.environ.get("INTENT_SEARCH_DEFAULT_RESULTS", "50") or 50)
SERVICE_PORT = int(os.environ.get("INTENT_SEARCH_PORT", "4399") or 4399)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("intent_search_and_download.api")


app = Flask(__name__)
CORS(app)

_download_dir: Path = Path(DEFAULT_DOWNLOAD_DIR).resolve()
_search_service: Optional[IntentSearchService] = None
_downloader: Optional[PDFDownloader] = None


# ---------------------------------------------------------------------------
# 单例工厂
# ---------------------------------------------------------------------------


def get_search_service() -> IntentSearchService:
    global _search_service
    if _search_service is None:
        _search_service = IntentSearchService()
        logger.info("IntentSearchService 初始化完成")
    return _search_service


def get_downloader() -> PDFDownloader:
    global _downloader
    if _downloader is None:
        _download_dir.mkdir(parents=True, exist_ok=True)
        _downloader = PDFDownloader(download_dir=str(_download_dir))
        logger.info("PDFDownloader 初始化完成: download_dir=%s", _download_dir)
    return _downloader


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _stripped(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _coerce_authors(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _build_literature(data: dict) -> Literature:
    """把意图搜索结果（dict）转回 ``Literature`` 对象。"""
    title = _stripped(data.get("title"))
    if not title:
        raise ValueError("title 不能为空")
    return Literature(
        title=title,
        authors=_coerce_authors(data.get("authors")),
        abstract=str(data.get("abstract") or ""),
        publication_date=str(data.get("publication_date") or ""),
        journal=str(data.get("journal") or ""),
        doi=_stripped(data.get("doi")),
        pmid=_stripped(data.get("pmid")),
        semantic_scholar_id=_stripped(data.get("semantic_scholar_id")),
        url=_stripped(data.get("url")),
        citation_count=data.get("citation_count"),
        source=_stripped(data.get("source")),
    )


def _expected_pdf_filename(literature: Literature) -> str:
    """复制 ``PDFDownloader._browser_pdf_filename`` 的命名规则，便于客户端取文件。"""
    safe_title = re.sub(r"[^\w\-_\. ]", "_", literature.title)[:50].strip() or "paper"
    identifier = literature.pmid or literature.doi or "unknown"
    return f"{safe_title}_{identifier}_browser.pdf"


def _serialize_outcome(literature: Literature, outcome: dict) -> dict:
    success = bool(outcome.get("success"))
    return {
        "pmid": literature.pmid,
        "doi": literature.doi,
        "title": literature.title,
        "success": success,
        "reason": outcome.get("reason"),
        "source": outcome.get("source"),
        "pmcid": outcome.get("pmcid"),
        "pdf_url": outcome.get("pdf_url"),
        "pdf_filename": _expected_pdf_filename(literature) if success else None,
        "detail": outcome.get("detail"),
    }


def _resolve_max_workers(value: Any) -> int:
    try:
        workers = int(value) if value is not None else DEFAULT_MAX_WORKERS
    except (TypeError, ValueError):
        workers = DEFAULT_MAX_WORKERS
    return max(1, min(workers, MAX_ALLOWED_WORKERS))


# ---------------------------------------------------------------------------
# 路由：通用
# ---------------------------------------------------------------------------


@app.route("/health", methods=["GET"])
def health_check():
    return jsonify({
        "status": "healthy",
        "service": "Intent Search & Download API",
        "version": "1.0.0",
        "download_dir": str(_download_dir),
        "default_max_workers": DEFAULT_MAX_WORKERS,
    })


# ---------------------------------------------------------------------------
# 路由：意图搜索
# ---------------------------------------------------------------------------


@app.route("/api/search", methods=["POST"])
def search_by_intent():
    """意图搜索：自然语言 → LLM 生成 PubMed 检索句 → 返回文献列表。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "请求体必须是 JSON 对象"}), 400

    intent = _stripped(data.get("intent"))
    if not intent:
        return jsonify({"success": False, "error": "intent 不能为空"}), 400

    max_results = data.get("max_results", DEFAULT_SEARCH_RESULTS)
    if not isinstance(max_results, int) or max_results <= 0:
        return jsonify({"success": False, "error": "max_results 必须是正整数"}), 400
    if max_results > MAX_SEARCH_RESULTS:
        return jsonify({
            "success": False,
            "error": f"max_results 不能超过 {MAX_SEARCH_RESULTS}",
        }), 400

    context = data.get("context") if isinstance(data.get("context"), dict) else None

    logger.info("意图搜索: intent=%r, max_results=%s", intent, max_results)
    try:
        result = get_search_service().search_by_intent(
            intent, context=context, max_results=max_results
        )
    except Exception as exc:
        logger.exception("意图搜索失败: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 500

    return jsonify({
        "success": True,
        "intent": result["intent"],
        "pubmed_query": result["pubmed_query"],
        "total_results": len(result["results"]),
        "results": [lit.to_dict() for lit in result["results"]],
    })


@app.route("/api/search/pmid", methods=["POST"])
def search_by_pmid():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "请求体必须是 JSON 对象"}), 400

    pmid = _stripped(data.get("pmid"))
    if not pmid:
        return jsonify({"success": False, "error": "pmid 不能为空"}), 400

    try:
        literature = get_search_service().search_by_pmid(pmid)
    except Exception as exc:
        logger.exception("PMID 检索失败: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 500

    if literature is None:
        return jsonify({"success": False, "error": f"未找到 PMID={pmid} 的文献"}), 404
    return jsonify({"success": True, "result": literature.to_dict()})


@app.route("/api/search/doi", methods=["POST"])
def search_by_doi():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "请求体必须是 JSON 对象"}), 400

    doi = _stripped(data.get("doi"))
    if not doi:
        return jsonify({"success": False, "error": "doi 不能为空"}), 400

    try:
        literature = get_search_service().search_by_doi(doi)
    except Exception as exc:
        logger.exception("DOI 检索失败: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 500

    if literature is None:
        return jsonify({"success": False, "error": f"未找到 DOI={doi} 的文献"}), 404
    return jsonify({"success": True, "result": literature.to_dict()})


# ---------------------------------------------------------------------------
# 路由：PDF 下载
# ---------------------------------------------------------------------------


@app.route("/api/download/single", methods=["POST"])
def download_single():
    """下载单篇文献。

    请求体可以是 ``/api/search`` 单条 ``result``，也可以是 ``{"literature": {...}}``。
    """
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "请求体必须是 JSON 对象"}), 400

    payload = data.get("literature") if "literature" in data else data
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "literature 必须是对象"}), 400

    try:
        literature = _build_literature(payload)
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400

    logger.info(
        "单篇下载: pmid=%s, doi=%s, title=%r",
        literature.pmid,
        literature.doi,
        literature.title[:60],
    )
    try:
        outcome = get_downloader().download_pdf_detailed(literature)
    except Exception as exc:
        logger.exception("单篇下载失败: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 500

    return jsonify({"success": True, "result": _serialize_outcome(literature, outcome)})


@app.route("/api/download", methods=["POST"])
def download_batch():
    """批量下载。

    请求体两种形态：
    - ``{"literatures": [...], "max_workers": 2}``  通用入口
    - ``/api/search`` 的整个响应（兼容 ``results`` 字段）
    """
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "请求体必须是 JSON 对象"}), 400

    raw_items = data.get("literatures")
    if raw_items is None:
        raw_items = data.get("results")
    if not isinstance(raw_items, list) or not raw_items:
        return jsonify({"success": False, "error": "literatures 必须是非空数组"}), 400

    max_workers = _resolve_max_workers(data.get("max_workers"))

    literatures: list[Literature] = []
    parse_errors: list[dict] = []
    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            parse_errors.append({"index": index, "error": "条目必须是对象"})
            continue
        try:
            literatures.append(_build_literature(item))
        except ValueError as exc:
            parse_errors.append({"index": index, "error": str(exc)})

    if not literatures:
        return jsonify({
            "success": False,
            "error": "没有可下载的文献",
            "parse_errors": parse_errors,
        }), 400

    downloader = get_downloader()
    results: list[Optional[dict]] = [None] * len(literatures)

    def _run(index: int) -> None:
        literature = literatures[index]
        try:
            outcome = downloader.download_pdf_detailed(literature)
        except Exception as exc:
            logger.exception(
                "下载异常: pmid=%s, title=%r, error=%s",
                literature.pmid,
                literature.title[:60],
                exc,
            )
            outcome = {
                "success": False,
                "reason": "exception",
                "source": None,
                "pmcid": None,
                "pdf_url": None,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        results[index] = _serialize_outcome(literature, outcome)

    logger.info(
        "批量下载: total=%s, workers=%s, parse_errors=%s",
        len(literatures),
        max_workers,
        len(parse_errors),
    )

    if max_workers == 1:
        for i in range(len(literatures)):
            _run(i)
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            list(pool.map(_run, range(len(literatures))))

    serialized = [r for r in results if r is not None]
    succeeded = sum(1 for r in serialized if r["success"])
    return jsonify({
        "success": True,
        "total": len(serialized),
        "succeeded": succeeded,
        "failed": len(serialized) - succeeded,
        "workers": max_workers,
        "parse_errors": parse_errors,
        "results": serialized,
    })


@app.route("/api/files/<path:filename>", methods=["GET"])
def serve_file(filename: str):
    """取回已生成的 PDF 文件，``send_from_directory`` 会拦截路径穿越。"""
    return send_from_directory(_download_dir, filename, as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=SERVICE_PORT, debug=False)
