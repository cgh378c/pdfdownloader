from __future__ import annotations

import argparse
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

try:
    from .literature_searcher import LiteratureSearcher
    from .pdf_downloader import PDFDownloader
except ImportError:
    from literature_searcher import LiteratureSearcher
    from pdf_downloader import PDFDownloader


DEFAULT_DOWNLOAD_WORKERS = 2


LOGGER_NAMESPACE = "ultimate_downloader"
logger = logging.getLogger(f"{LOGGER_NAMESPACE}.run_search")
LOG_FORMAT = "%(asctime)s - %(levelname)s - %(message)s"
MANAGED_HANDLER_ATTR = "_ultimate_search_handler"
ENV_PATH = Path(__file__).with_name(".env")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="独立文献检索工具")
    parser.add_argument("--query", required=True, help="检索意图或关键词")
    parser.add_argument("--max-results", type=int, default=10, help="每个平台最大结果数，默认 10")
    parser.add_argument(
        "--output",
        default="ultimate_search_results.json",
        help="输出 JSON 文件路径，默认 ultimate_search_results.json",
    )
    parser.add_argument(
        "--download-dir",
        default="pdf_downloads",
        help="PDF 下载目录，默认 pdf_downloads",
    )
    parser.add_argument(
        "--no-download-pdfs",
        action="store_true",
        help="只检索并写入结果，不启动 PDF 下载",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help=(
            "PDF 下载并发数，默认读取环境变量 PDFDOWNLOADER_MAX_WORKERS，"
            f"再退回到 {DEFAULT_DOWNLOAD_WORKERS}。Europe PMC 通道并发上限由"
            " PDFDownloader 配置项 europepmc_max_concurrency 控制。"
        ),
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    searcher_factory=LiteratureSearcher,
    downloader_factory=PDFDownloader,
) -> int:
    args = build_parser().parse_args(argv)
    output_path = Path(args.output)
    log_path = output_path.with_name("ultimate_search.log")
    _configure_logging(log_path)

    try:
        logger.info(
            "启动文献检索 CLI: query=%r, max_results=%s, output=%s",
            args.query,
            args.max_results,
            output_path,
        )
        _load_env_file(ENV_PATH)
        searcher = searcher_factory()
        result = searcher.search_by_intent(args.query, max_results=args.max_results)
        _deduplicate_search_results(result)
        download_stats = _download_search_results(
            result,
            download_dir=args.download_dir,
            enabled=not args.no_download_pdfs,
            downloader_factory=downloader_factory,
            max_workers=_resolve_max_workers(args.workers),
        )
        payload = _build_payload(args.query, result)
        payload["download_stats"] = download_stats

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        logger.info("检索结果已写入: %s", output_path)
        exit_code = _log_search_summary(result)
        print(f"检索结果已写入: {output_path}")
        print(f"PubMed: {len(result['pubmed'])}")
        print(f"Semantic Scholar: {len(result['semantic_scholar'])}")
        if download_stats["enabled"]:
            print(
                "PDF下载: "
                f"{download_stats['succeeded']}/{download_stats['attempted']} "
                f"({download_stats['success_rate']:.1f}%)"
            )
        return exit_code
    except Exception:
        logger.error("文献检索任务失败: query=%r, output=%s", args.query, output_path, exc_info=True)
        return 1
    finally:
        _close_managed_handlers(logging.getLogger(LOGGER_NAMESPACE))


def _build_payload(query: str, result: dict) -> dict:
    def serialize_paper(paper):
        return paper.to_dict() if hasattr(paper, "to_dict") else paper

    return {
        "query": query,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "pubmed_query": result.get("pubmed_query", ""),
        "semantic_scholar_query": result.get("semantic_scholar_query", ""),
        "pubmed": [serialize_paper(paper) for paper in result.get("pubmed", [])],
        "semantic_scholar": [serialize_paper(paper) for paper in result.get("semantic_scholar", [])],
        "pubmed_status": result.get("pubmed_status", "skipped"),
        "semantic_scholar_status": result.get("semantic_scholar_status", "skipped"),
        "pubmed_error": result.get("pubmed_error"),
        "semantic_scholar_error": result.get("semantic_scholar_error"),
    }


def _download_search_results(
    result: dict,
    *,
    download_dir: str,
    enabled: bool,
    downloader_factory=PDFDownloader,
    max_workers: int = DEFAULT_DOWNLOAD_WORKERS,
) -> dict:
    literature_list = _collect_literature_for_download(result)
    stats = {
        "enabled": enabled,
        "attempted": 0,
        "succeeded": 0,
        "failed": 0,
        "success_rate": 0.0,
        "buckets": {
            "success_europe_pmc": 0,
            "success_ncbi_pmc": 0,
            "no_pmid": 0,
            "no_pmcid": 0,
            "browser_failed": 0,
            "exception": 0,
        },
        "failures": [],
        "workers": max(1, int(max_workers or 1)),
    }

    if not enabled:
        logger.info("PDF下载已禁用: total_candidates=%s", len(literature_list))
        return stats

    if not literature_list:
        logger.info("没有可下载的文献，跳过 PDF 下载")
        return stats

    try:
        downloader = downloader_factory(download_dir=download_dir)
    except Exception:
        stats["attempted"] = len(literature_list)
        stats["failed"] = len(literature_list)
        stats["buckets"]["exception"] = len(literature_list)
        logger.error("PDF下载器初始化失败，跳过本轮下载", exc_info=True)
        _log_download_breakdown(stats)
        return stats

    use_concurrent = stats["workers"] > 1 and callable(
        getattr(downloader, "download_pdf_detailed", None)
    )

    logger.info(
        "启动PDF下载: candidates=%s, download_dir=%s, workers=%s, mode=%s",
        len(literature_list),
        download_dir,
        stats["workers"],
        "concurrent" if use_concurrent else "sequential",
    )

    stats_lock = threading.Lock()

    def _record_outcome(literature, outcome: dict, *, ok: bool) -> None:
        title_hint = _title_hint(literature)
        reason = outcome.get("reason") or ("success" if ok else "browser_failed")
        source = outcome.get("source") or ""
        pmcid = outcome.get("pmcid")
        pmid = getattr(literature, "pmid", None)
        doi = getattr(literature, "doi", None)
        with stats_lock:
            stats["attempted"] += 1
            if ok:
                stats["succeeded"] += 1
                bucket_key = f"success_{source}" if source else "success_unknown"
                stats["buckets"][bucket_key] = stats["buckets"].get(bucket_key, 0) + 1
            else:
                stats["failed"] += 1
                stats["buckets"][reason] = stats["buckets"].get(reason, 0) + 1
                stats["failures"].append(
                    {
                        "reason": reason,
                        "pmid": pmid,
                        "pmcid": pmcid,
                        "title": title_hint,
                        "doi": doi,
                    }
                )
        if ok:
            logger.info(
                "PDF下载成功: source=%s, pmid=%s, pmcid=%s, title=%r",
                source or "unknown",
                pmid,
                pmcid,
                title_hint,
            )
        else:
            logger.warning(
                "PDF下载失败: reason=%s, pmid=%s, pmcid=%s, doi=%s, title=%r",
                reason,
                pmid,
                pmcid,
                doi,
                title_hint,
            )

    def _record_exception(literature, exc: BaseException) -> None:
        title_hint = _title_hint(literature)
        pmid = getattr(literature, "pmid", None)
        with stats_lock:
            stats["attempted"] += 1
            stats["failed"] += 1
            stats["buckets"]["exception"] = stats["buckets"].get("exception", 0) + 1
            stats["failures"].append(
                {
                    "reason": "exception",
                    "pmid": pmid,
                    "title": title_hint,
                }
            )
        logger.error(
            "PDF下载异常: title=%r, pmid=%s, error=%s",
            title_hint,
            pmid,
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )

    if use_concurrent:
        # 推荐路径：每个 future 拿到自己的 outcome dict，避免 last_outcome 在多线程下竞态。
        worker_fn = downloader.download_pdf_detailed
        with ThreadPoolExecutor(
            max_workers=stats["workers"], thread_name_prefix="pdfdownload"
        ) as pool:
            future_to_lit = {
                pool.submit(worker_fn, literature): literature
                for literature in literature_list
            }
            for future in as_completed(future_to_lit):
                literature = future_to_lit[future]
                try:
                    outcome = future.result()
                except Exception as exc:
                    _record_exception(literature, exc)
                    continue
                ok = bool(outcome.get("success"))
                _record_outcome(literature, outcome, ok=ok)
    else:
        # 兼容路径：旧版 downloader 没有 download_pdf_detailed，或显式 workers=1。
        for literature in literature_list:
            try:
                ok = downloader.download_pdf(literature)
            except Exception as exc:
                _record_exception(literature, exc)
                continue
            outcome = getattr(downloader, "last_outcome", None) or {}
            if not outcome:
                outcome = {
                    "success": ok,
                    "reason": "success" if ok else "browser_failed",
                    "source": None,
                    "pmcid": None,
                }
            _record_outcome(literature, outcome, ok=ok)

    if stats["attempted"]:
        stats["success_rate"] = round(stats["succeeded"] / stats["attempted"] * 100, 1)

    _log_download_breakdown(stats)
    return stats


def _resolve_max_workers(cli_value: int | None) -> int:
    if cli_value is not None:
        return max(1, int(cli_value))
    env_value = os.environ.get("PDFDOWNLOADER_MAX_WORKERS")
    if env_value:
        try:
            return max(1, int(env_value))
        except ValueError:
            logger.warning(
                "PDFDOWNLOADER_MAX_WORKERS=%r 不是整数，回退默认值 %s",
                env_value,
                DEFAULT_DOWNLOAD_WORKERS,
            )
    return DEFAULT_DOWNLOAD_WORKERS


def _title_hint(literature) -> str:
    title = (getattr(literature, "title", "") or "").strip()
    if len(title) > 80:
        return title[:77] + "..."
    return title


def _log_download_breakdown(stats: dict) -> None:
    logger.info(
        "PDF下载完成: attempted=%s, succeeded=%s, failed=%s, success_rate=%.1f%%",
        stats["attempted"],
        stats["succeeded"],
        stats["failed"],
        stats["success_rate"],
    )
    buckets = stats.get("buckets", {})
    if buckets:
        breakdown = ", ".join(
            f"{name}={count}" for name, count in sorted(buckets.items()) if count
        )
        if breakdown:
            logger.info("PDF下载分桶: %s", breakdown)


def _collect_literature_for_download(result: dict) -> list:
    return [
        literature
        for source_name in ("pubmed", "semantic_scholar")
        for literature in result.get(source_name, [])
    ]


def _deduplicate_search_results(result: dict) -> None:
    seen_keys = set()
    total_before = 0
    total_after = 0

    for source_name in ("pubmed", "semantic_scholar"):
        unique_items = []
        for literature in result.get(source_name, []):
            total_before += 1
            dedupe_key = _literature_dedupe_key(literature)
            if dedupe_key in seen_keys:
                continue

            seen_keys.add(dedupe_key)
            unique_items.append(literature)

        result[source_name] = unique_items
        total_after += len(unique_items)

    removed = total_before - total_after
    if removed:
        logger.info(
            "文献去重完成: before=%s, after=%s, removed=%s",
            total_before,
            total_after,
            removed,
        )
    else:
        logger.info("文献去重完成: before=%s, after=%s, removed=0", total_before, total_after)


def _literature_dedupe_key(literature) -> tuple[str, str]:
    pmid = str(getattr(literature, "pmid", "") or "").strip().lower()
    if pmid:
        return ("pmid", pmid)

    doi = str(getattr(literature, "doi", "") or "").strip().lower()
    if doi:
        return ("doi", doi)

    semantic_id = str(getattr(literature, "semantic_scholar_id", "") or "").strip().lower()
    if semantic_id:
        return ("semantic_scholar_id", semantic_id)

    url = str(getattr(literature, "url", "") or "").strip().lower()
    if url:
        return ("url", url)

    title = " ".join(str(getattr(literature, "title", "") or "").lower().split())
    if not title:
        return ("object", str(id(literature)))
    return ("title", title)


def _load_env_file(env_path: Path) -> None:
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue

        os.environ[key] = value.strip().strip("\"'")


def _configure_logging(log_path: Path) -> logging.Logger:
    namespace_logger = logging.getLogger(LOGGER_NAMESPACE)
    namespace_logger.setLevel(logging.INFO)
    namespace_logger.propagate = False

    formatter = logging.Formatter(LOG_FORMAT)
    resolved_log_path = Path(log_path)
    resolved_log_path.parent.mkdir(parents=True, exist_ok=True)

    for handler in list(namespace_logger.handlers):
        if getattr(handler, MANAGED_HANDLER_ATTR, False):
            namespace_logger.removeHandler(handler)
            handler.close()

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    setattr(stream_handler, MANAGED_HANDLER_ATTR, True)

    file_handler = logging.FileHandler(resolved_log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    setattr(file_handler, MANAGED_HANDLER_ATTR, True)

    namespace_logger.addHandler(stream_handler)
    namespace_logger.addHandler(file_handler)
    return namespace_logger


def _close_managed_handlers(target_logger: logging.Logger) -> None:
    for handler in list(target_logger.handlers):
        if getattr(handler, MANAGED_HANDLER_ATTR, False):
            target_logger.removeHandler(handler)
            handler.close()


def _log_search_summary(result: dict) -> int:
    pubmed_count = len(result["pubmed"])
    semantic_count = len(result["semantic_scholar"])
    total = pubmed_count + semantic_count
    error_sources = [
        source_name
        for source_name in ("pubmed", "semantic_scholar")
        if result.get(f"{source_name}_status") == "error"
    ]

    if error_sources and total > 0:
        logger.warning(
            "文献检索任务部分成功: pubmed_count=%s, semantic_scholar_count=%s, total=%s, error_sources=%s",
            pubmed_count,
            semantic_count,
            total,
            ",".join(error_sources),
        )
        return 0

    if error_sources:
        logger.error(
            "文献检索任务失败: pubmed_count=%s, semantic_scholar_count=%s, total=%s, error_sources=%s",
            pubmed_count,
            semantic_count,
            total,
            ",".join(error_sources),
        )
        return 1

    logger.info(
        "文献检索任务完成: pubmed_count=%s, semantic_scholar_count=%s, total=%s",
        pubmed_count,
        semantic_count,
        total,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
