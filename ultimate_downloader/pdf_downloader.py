from __future__ import annotations

import json
import logging
import os
import queue
import random
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import requests
except ImportError:  # pragma: no cover - requests is expected in normal runtime.
    requests = None

try:
    from .literature_searcher import Literature
    from .find_pmcid import (
        NCBI_IDCONV_URL as PMC_IDCONV_URL,
        PMCIDResolver,
        normalize_pmcid as _module_normalize_pmcid,
        strip_pmc_prefix as _module_strip_pmc_prefix,
    )
except ImportError:
    from literature_searcher import Literature  # type: ignore
    from find_pmcid import (  # type: ignore
        NCBI_IDCONV_URL as PMC_IDCONV_URL,
        PMCIDResolver,
        normalize_pmcid as _module_normalize_pmcid,
        strip_pmc_prefix as _module_strip_pmc_prefix,
    )


logger = logging.getLogger("ultimate_downloader.pdf_downloader")
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class PDFDownloader:
    """PDF 下载器，优先使用 Europe PMC，失败后回退到 NCBI PMC 页面下载。"""

    def __init__(
        self,
        *,
        download_dir: str | os.PathLike[str] = "pdf_downloads",
        config: Optional[dict[str, Any]] = None,
        session: Optional[Any] = None,
        playwright_factory: Optional[Callable[[], Any]] = None,
        sleep_func: Callable[[float], None] = time.sleep,
        time_func: Callable[[], float] = time.time,
    ):
        self.config = config or {}
        self.download_dir = Path(download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.session = session or self._build_session()
        self._playwright_factory = playwright_factory
        self._sleep_func = sleep_func
        self._time_func = time_func
        # PMID/DOI -> PMCID 的多通道解析器。注意：缓存挂在 resolver 内部，
        # 进程级共享、线程安全；不再单独维护 _pmcid_cache 字段。
        self._pmcid_resolver = PMCIDResolver(
            session=self.session,
            contact_email=self._contact_email(),
            tool_name=self.config.get("pmc_tool_name", "pdfdownloader"),
            rate_limit_wait=self._rate_limit_wait,
            timeout=float(self.config.get("pmcid_resolve_timeout", 15.0)),
            strategies=self.config.get("pmcid_resolve_strategies"),
            cache_negative=bool(self.config.get("pmcid_cache_negative", True)),
            log=logger,
        )

        # 浏览器并发：两条通道各自独立的信号量与 worker_id 池。
        # 默认全部串行（max=1）；如需放开并发把对应配置项调到 >1 即可。
        europe_max = max(1, int(self.config.get("europepmc_max_concurrency", 1)))
        ncbi_max = max(1, int(self.config.get("ncbi_pmc_max_concurrency", 1)))
        self._europepmc_semaphore = threading.Semaphore(europe_max)
        self._ncbi_pmc_semaphore = threading.Semaphore(ncbi_max)
        self._europepmc_worker_pool = self._build_worker_pool(europe_max)
        self._ncbi_pmc_worker_pool = self._build_worker_pool(ncbi_max)

        # 节奏限速按 source 分桶；锁仅保护 dict 自身，避免单 source 卡住所有 source。
        self._browser_fallback_lock = threading.Lock()
        self._last_browser_fallback_times: dict[str, float] = {}

        self._ncbi_pmc_browser_downloader = NCBIPMCBrowserDownloader(self)
        # 由 download_pdf 在每次调用结束后写入。
        # 注意：并发场景下该字段会被多个 worker 互相覆盖，
        # 调用方在并发时务必使用 ``download_pdf_detailed`` 拿到的返回 dict，
        # 不要读 ``last_outcome``。
        self.last_outcome: dict[str, Any] = {}

    @staticmethod
    def _build_worker_pool(size: int) -> "queue.Queue[int]":
        """生成一个 worker_id token 池，每个 token 对应一个独立 profile 目录。"""
        pool: "queue.Queue[int]" = queue.Queue()
        for worker_id in range(max(1, size)):
            pool.put(worker_id)
        return pool

    # ------- public API -------

    def download_pdf(self, literature: Literature, force: bool = False) -> bool:
        """下载 PDF：先尝试 Europe PMC，失败后回退到 NCBI PMC 页面。

        返回 bool 仅表示成败；详情请通过 ``download_pdf_detailed`` 拿到的 dict
        获取（包括 ``reason`` / ``source`` / ``pmcid`` / ``pdf_url`` 等）。
        ``self.last_outcome`` 在串行场景下也会被同步更新，但**并发场景下**
        会被多个 worker 互相覆盖，请改用 ``download_pdf_detailed``。
        """
        del force
        return bool(self.download_pdf_detailed(literature).get("success"))

    def download_pdf_detailed(self, literature: Literature) -> dict[str, Any]:
        """与 :meth:`download_pdf` 相同流程，但直接返回 outcome dict。

        并发安全：每次调用产生一份独立的返回值；调用方应直接消费返回值，
        不要依赖 ``self.last_outcome``（在并发下会被覆盖）。
        """
        outcome = self._download_with_outcome(literature)
        self.last_outcome = outcome
        return outcome

    def _download_with_outcome(self, literature: Literature) -> dict[str, Any]:
        title_hint = self._title_hint(literature)
        pmid = (literature.pmid or "").strip() if literature.pmid else ""

        if not pmid:
            logger.info(
                "下载跳过(no_pmid): title=%r, doi=%s",
                title_hint,
                literature.doi or "",
            )
            return {
                "success": False,
                "reason": "no_pmid",
                "source": None,
                "pmcid": None,
                "pdf_url": None,
                "detail": "literature has no PMID",
            }

        doi = (getattr(literature, "doi", None) or "").strip() or None
        pmcid = self._pmcid_resolver.resolve(pmid=pmid, doi=doi)
        if not pmcid:
            logger.info(
                "下载跳过(no_pmcid): pmid=%s, doi=%s, title=%r",
                pmid,
                doi,
                title_hint,
            )
            return {
                "success": False,
                "reason": "no_pmcid",
                "source": None,
                "pmcid": None,
                "pdf_url": None,
                "detail": "PMCID could not be resolved (paper likely not in PMC)",
            }

        if self._download_europepmc_browser_fallback(literature, pmcid_hint=pmcid):
            return {
                "success": True,
                "reason": "success",
                "source": "europe_pmc",
                "pmcid": pmcid,
                "pdf_url": getattr(literature, "pdf_url", None),
                "detail": "",
            }

        if self._ncbi_pmc_browser_downloader.download_pdf(literature, pmcid_hint=pmcid):
            return {
                "success": True,
                "reason": "success",
                "source": "ncbi_pmc",
                "pmcid": pmcid,
                "pdf_url": getattr(literature, "pdf_url", None),
                "detail": "",
            }

        logger.warning(
            "下载失败(browser_failed): pmid=%s, pmcid=%s, title=%r — Europe PMC 与 NCBI PMC 通道都未能拿到 PDF",
            pmid,
            pmcid,
            title_hint,
        )
        return {
            "success": False,
            "reason": "browser_failed",
            "source": None,
            "pmcid": pmcid,
            "pdf_url": None,
            "detail": "both Europe PMC and NCBI PMC fallbacks failed",
        }

    @staticmethod
    def _title_hint(literature: Literature) -> str:
        title = (getattr(literature, "title", "") or "").strip()
        if len(title) > 80:
            return title[:77] + "..."
        return title

    def _resolve_pmcid(
        self,
        pmid: str | None,
        *,
        doi: Optional[str] = None,
    ) -> Optional[str]:
        """通过 :class:`find_pmcid.PMCIDResolver` 把 PMID/DOI 解析成 PMCID 数字部分。

        与旧实现的接口差异：
        - 现在接受可选 ``doi`` kwarg；老调用 ``self._resolve_pmcid(pmid)`` 仍然成立。
        - 返回数字部分（如 ``'1234567'``），与旧实现一致；上层若需 ``PMC1234567``
          请用 :meth:`_normalize_pmcid` 包一层。
        """
        normalized = self._pmcid_resolver.resolve(pmid=pmid, doi=doi)
        if not normalized:
            return None
        return _module_strip_pmc_prefix(normalized)

    def _get_pmc_article_url(self, literature: Literature) -> Optional[str]:
        """为文献生成 NCBI PMC HTML 文章页 URL。"""
        pmcid = self._pmcid_resolver.resolve(
            pmid=literature.pmid,
            doi=getattr(literature, "doi", None),
        )
        if not pmcid:
            return None
        return f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"

    def _download_europepmc_browser_fallback(
        self,
        literature: Literature,
        *,
        pmcid_hint: Optional[str] = None,
    ) -> bool:
        """
        使用 Playwright 进入 Europe PMC 文章页并点击 Open PDF 下载。

        这条路径模拟真实浏览器行为，适合 requests 直连 PDF 不稳定或页面需要
        前端交互触发下载的场景。``pmcid_hint`` 为已经解析好的 ``PMCxxxx``，
        用于避免重复请求 idconv API。
        """
        if not self.config.get("enable_browser_fallback", True):
            return False

        if pmcid_hint:
            pmcid = self._normalize_pmcid(pmcid_hint)
        else:
            doi = (getattr(literature, "doi", None) or "").strip() or None
            if not literature.pmid and not doi:
                logger.info(
                    "Europe PMC 跳过：文献无 PMID 也无 DOI — title=%r",
                    self._title_hint(literature),
                )
                return False

            pmcid = self._pmcid_resolver.resolve(pmid=literature.pmid, doi=doi)
            if not pmcid:
                logger.info(
                    "Europe PMC 跳过：无法解析 PMCID — PMID=%s, doi=%s, title=%r",
                    literature.pmid,
                    doi,
                    self._title_hint(literature),
                )
                return False

        article_url = self._build_europepmc_article_url(pmcid)
        if not article_url:
            return False

        playwright_factory, timeout_error = self._get_playwright_factory()
        if playwright_factory is None:
            return False

        acquire_timeout = float(self.config.get("browser_fallback_acquire_timeout", 5))
        worker_id = self._acquire_browser_slot(source="Europe PMC", timeout=acquire_timeout)
        if worker_id is None:
            logger.warning("Europe PMC 浏览器保底并发槽位忙，跳过本次尝试")
            return False

        stage = "初始化"
        started_at = time.time()
        try:
            self._wait_for_browser_fallback_interval("Europe PMC")
            pdf_path = self.download_dir / self._browser_pdf_filename(literature)
            timeout_ms = int(
                self.config.get(
                    "europepmc_browser_timeout_ms",
                    self.config.get("browser_fallback_timeout_ms", 60000),
                )
            )
            headless = self._browser_headless()
            user_agent = self.config.get("browser_fallback_user_agent", DEFAULT_USER_AGENT)

            self._rate_limit_wait()
            logger.info(
                "Europe PMC 下载使用 PMCID: %s (worker=%s)", pmcid, worker_id
            )
            logger.info("尝试 Europe PMC 下载: %s", article_url)

            with playwright_factory() as playwright:
                browser, context = self._create_browser_context(
                    playwright,
                    headless=headless,
                    user_agent=user_agent,
                    source_name="Europe PMC",
                    worker_id=worker_id,
                )
                page = context.new_page()

                try:
                    stage = "打开文章页"
                    response = page.goto(article_url, timeout=timeout_ms, wait_until="domcontentloaded")
                    status = response.status if response is not None else "unknown"
                    logger.info(
                        "Europe PMC 页面 DOM 加载完成: url=%s, status=%s, elapsed=%.1fs",
                        page.url,
                        status,
                        time.time() - started_at,
                    )

                    stage = "等待网络空闲"
                    try:
                        page.wait_for_load_state("networkidle", timeout=timeout_ms)
                    except timeout_error as exc:
                        logger.warning(
                            "Europe PMC 等待 networkidle 超时，继续查找 Open PDF: url=%s, elapsed=%.1fs, error=%s",
                            page.url,
                            time.time() - started_at,
                            exc,
                        )

                    stage = "定位Open PDF按钮"
                    pdf_link = page.get_by_role("link", name=re.compile("open pdf", re.I))
                    if pdf_link.count() == 0:
                        pdf_link = page.locator("text=/open pdf/i")

                    if pdf_link.count() == 0:
                        logger.warning(
                            "Europe PMC 页面未找到 Open PDF 按钮: article_url=%s, current_url=%s, title=%r",
                            article_url,
                            page.url,
                            self._safe_page_title(page),
                        )
                        return False

                    stage = "解析Open PDF链接"
                    pdf_url = self._find_europepmc_pdf_url(page, pdf_link)
                    if pdf_url and self._download_pdf_with_playwright_request(context, pdf_url, pdf_path, timeout_ms):
                        logger.info("Europe PMC 通过 Open PDF 链接直接下载成功: %s", pdf_url)
                    elif self._click_europepmc_pdf_and_capture(page, pdf_link, context, pdf_path, timeout_ms):
                        logger.info("Europe PMC 点击 Open PDF 后捕获 PDF 成功")
                    else:
                        logger.warning(
                            "Europe PMC Open PDF 未能触发下载或PDF页面: article_url=%s, current_url=%s, title=%r",
                            article_url,
                            page.url,
                            self._safe_page_title(page),
                        )
                        return False
                finally:
                    self._close_browser_context(browser, context)

            return self._finalize_downloaded_pdf(
                pdf_path,
                literature,
                article_url,
                f"Europe PMC 下载成功: {pdf_path}",
            )
        except timeout_error:
            logger.warning(
                "Europe PMC 超时: stage=%s, url=%s, elapsed=%.1fs",
                stage,
                article_url,
                time.time() - started_at,
                exc_info=True,
            )
            return False
        except Exception as exc:
            logger.warning(
                "Europe PMC 失败: stage=%s, url=%s, elapsed=%.1fs, error=%s",
                stage,
                article_url,
                time.time() - started_at,
                exc,
                exc_info=True,
            )
            return False
        finally:
            self._release_browser_slot(source="Europe PMC", worker_id=worker_id)

    @staticmethod
    def _normalize_pmcid(pmcid: Optional[str]) -> Optional[str]:
        """规范化 PMCID，统一返回 ``'PMC1234567'``；非法 / 空值返回 ``None``。"""
        return _module_normalize_pmcid(pmcid)

    @staticmethod
    def _build_europepmc_article_url(pmcid: Optional[str]) -> Optional[str]:
        """根据 PMCID 构造 Europe PMC 文章页 URL。"""
        normalized = _module_normalize_pmcid(pmcid)
        if not normalized:
            return None
        return f"https://europepmc.org/articles/{normalized}"

    @staticmethod
    def _strip_pmc_prefix(pmcid: Any) -> Optional[str]:
        return _module_strip_pmc_prefix(pmcid)

    def _download_pdf_with_playwright_request(self, context, pdf_url: str, pdf_path: Path, timeout_ms: int) -> bool:
        try:
            logger.info("尝试 Playwright request 下载 PDF: %s", pdf_url)
            response = context.request.get(
                pdf_url,
                timeout=timeout_ms,
                headers={"Accept": "application/pdf,*/*;q=0.9"},
            )
            logger.info(
                "Playwright request PDF 响应: status=%s, content_type=%s, size=%s, final_url=%s",
                response.status,
                response.headers.get("content-type", ""),
                response.headers.get("content-length", ""),
                response.url,
            )
            if not response.ok:
                return False

            self.download_dir.mkdir(parents=True, exist_ok=True)
            if pdf_path.exists():
                pdf_path.unlink()
            pdf_path.write_bytes(response.body())

            if self._is_valid_downloaded_pdf(pdf_path):
                return True

            sample = self._read_file_sample(pdf_path)
            logger.info("Playwright request 下载结果不是有效PDF，删除: url=%s, sample=%r", pdf_url, sample)
            try:
                pdf_path.unlink()
            except OSError:
                pass
            return False
        except Exception as exc:
            logger.info("Playwright request 下载 PDF 失败: url=%s, error=%s", pdf_url, exc)
            return False

    # ---------------- PDF link classification ----------------

    # NCBI / Europe PMC 经常会把"补充材料 / SI / appendix / multimedia component"
    # 也以 .pdf 形式给出，这些模式下 .first 抓到的不是主文。下面的分类器把这两类
    # 区分开来，下载流程优先取 main，只剩 supplement 时整篇当作"未拿到主文"处理。
    _SUPPLEMENT_URL_PATTERNS = (
        re.compile(r"supplement", re.I),
        re.compile(r"/bin/.+\.pdf", re.I),  # NCBI PMC 补充材料统一放在 /bin/ 下
        re.compile(r"/instance/\d+/", re.I),
        re.compile(r"\bmmc\d+\.pdf", re.I),  # Cell Press multimedia component
        re.compile(r"\bsapp\b", re.I),  # PNAS supporting appendix
        re.compile(r"_MOESM\d+_", re.I),  # Springer/Nature electronic supplementary material
        re.compile(r"_ESM(?:_|\.pdf)", re.I),
        re.compile(r"-supplement(?:al|ary)?[-_.]", re.I),
        re.compile(r"\bsuppl(?:ement(?:al|ary)?)?[_-]", re.I),  # 涵盖 Suppl_*, Supplemental_*, Supplementary_*
        re.compile(r"_supporting", re.I),
        re.compile(r"_appendix", re.I),
        re.compile(r"_supplemental", re.I),
        re.compile(r"online[_-]?material", re.I),
        re.compile(r"\bsupp(?:lementary|orting)?[_-]?(?:fig|table|material|info)\b", re.I),
        re.compile(r"\bfig[s_-]?\d+\.pdf$", re.I),
        re.compile(r"\btable[s_-]?\d+\.pdf$", re.I),
    )
    _SUPPLEMENT_TEXT_PATTERNS = (
        re.compile(r"supplement(?:al|ary)?", re.I),
        re.compile(r"supporting\s+information", re.I),
        re.compile(r"\bappendix\b", re.I),
        re.compile(r"online\s+material", re.I),
        re.compile(r"\bmultimedia\s+component", re.I),
        # 链接文本若是 "Figure S1" / "Table S2" / "Fig. S3" 这种，多半指向补充图表
        re.compile(r"\b(?:figure|fig\.?|table|tbl\.?)\s*s\d+\b", re.I),
    )
    _MAIN_URL_PATTERNS = (
        # NCBI 主 PDF 标准路径（注意 instance/.../bin 不会命中）
        re.compile(r"/articles/PMC\d+/pdf/[^/]+\.pdf", re.I),
        re.compile(r"/track/pdf/", re.I),
        re.compile(r"/content/pdf/", re.I),
        re.compile(r"/article/[^/]+/pdf(?:$|\?)", re.I),
        re.compile(r"fulltext\.pdf", re.I),
        re.compile(r"/pdf/main\.pdf", re.I),
        re.compile(r"/pdf/article(?:\.pdf)?", re.I),
    )
    _MAIN_TEXT_PATTERNS = (
        re.compile(r"\bdownload\s+(?:full[\s-]?text\s+)?pdf\b", re.I),
        re.compile(r"\bview\s+pdf\b", re.I),
        re.compile(r"\bopen\s+pdf\b", re.I),
        re.compile(r"\bfull[\s-]?text\s+pdf\b", re.I),
        re.compile(r"\barticle\s+pdf\b", re.I),
        re.compile(r"\bpdf\s+\(\s*full\b", re.I),
    )

    @classmethod
    def _classify_pdf_url(cls, url: Optional[str], text: str = "") -> str:
        """将一个 PDF 链接归类为 ``main`` / ``supplement`` / ``unknown``。"""
        if not url:
            return "unknown"

        url_str = url.strip()
        text_str = (text or "").strip()

        for pattern in cls._SUPPLEMENT_URL_PATTERNS:
            if pattern.search(url_str):
                return "supplement"
        for pattern in cls._SUPPLEMENT_TEXT_PATTERNS:
            if pattern.search(text_str):
                return "supplement"

        for pattern in cls._MAIN_URL_PATTERNS:
            if pattern.search(url_str):
                return "main"
        for pattern in cls._MAIN_TEXT_PATTERNS:
            if pattern.search(text_str):
                return "main"

        return "unknown"

    @classmethod
    def _select_best_pdf_anchor(
        cls, anchors: list[dict[str, str]], page_url: str
    ) -> tuple[Optional[str], str]:
        """从 anchor 列表中按 main > unknown 的优先级挑选，supplement 直接丢弃。

        返回 (resolved_url, classification)；如果没有候选返回 (None, "none")。
        """
        main_pick: Optional[str] = None
        unknown_pick: Optional[str] = None
        seen_supplement = False

        for anchor in anchors:
            href = (anchor.get("href") or "").strip()
            if not href:
                continue
            text = " ".join(
                [
                    anchor.get("text") or "",
                    anchor.get("aria") or "",
                    anchor.get("title") or "",
                ]
            )
            kind = cls._classify_pdf_url(href, text)
            resolved = urllib.parse.urljoin(page_url, href)
            if kind == "main" and main_pick is None:
                main_pick = resolved
            elif kind == "unknown" and unknown_pick is None:
                # 仅在 anchor 看起来像个 PDF 链接时才算候选
                lowered = href.lower()
                if (
                    ".pdf" in lowered
                    or "/pdf" in lowered
                    or re.search(r"\bpdf\b", text, re.I)
                ):
                    unknown_pick = resolved
            elif kind == "supplement":
                seen_supplement = True

        if main_pick:
            return main_pick, "main"
        if unknown_pick:
            return unknown_pick, "unknown"
        if seen_supplement:
            return None, "only_supplement"
        return None, "none"

    @staticmethod
    def _find_europepmc_pdf_url(page, pdf_link) -> Optional[str]:
        # 先收集页面上所有 anchor，再统一让分类器挑出最像主文 PDF 的链接。
        # 不再依赖原 "Open PDF" 按钮的 href，因为该按钮在很多 PMC 页面会
        # 直接指向补充材料（mmc/sapp/MOESM/NIHMS-supplement 等）。
        try:
            anchors = page.evaluate(
                """() => Array.from(document.querySelectorAll('a')).map((anchor) => ({
                    href: anchor.href || '',
                    text: anchor.textContent || '',
                    aria: anchor.getAttribute('aria-label') || '',
                    title: anchor.getAttribute('title') || ''
                }))"""
            )
        except Exception:
            anchors = []

        if not isinstance(anchors, list):
            anchors = []

        url, kind = PDFDownloader._select_best_pdf_anchor(anchors, page.url)
        if url:
            logger.info("Europe PMC 选定 PDF 链接(kind=%s): %s", kind, url)
            return url

        # 若所有 PDF 链接都被分类成 supplement，告诉调用方"主文不存在"，
        # 避免下成补充材料还被记成 success。
        if kind == "only_supplement":
            logger.info(
                "Europe PMC 仅找到补充材料 PDF，跳过下载: page_url=%s", page.url
            )
            return None

        # 完全没有 anchor 命中：兜底回到原 "Open PDF" 按钮的 href。
        # 这种情况下我们也用分类器筛一下；若仍然是 supplement 则放弃。
        try:
            href = pdf_link.first.get_attribute("href")
        except Exception:
            href = None
        if href:
            resolved = urllib.parse.urljoin(page.url, href)
            kind = PDFDownloader._classify_pdf_url(resolved, "open pdf")
            if kind == "supplement":
                logger.info(
                    "Europe PMC Open PDF 按钮指向补充材料，跳过: %s", resolved
                )
                return None
            return resolved

        return None

    def _click_europepmc_pdf_and_capture(self, page, pdf_link, context, pdf_path: Path, timeout_ms: int) -> bool:
        short_timeout = min(timeout_ms, int(self.config.get("europepmc_click_capture_timeout_ms", 30000)))

        try:
            with page.expect_download(timeout=short_timeout) as download_info:
                pdf_link.first.click()
            self.download_dir.mkdir(parents=True, exist_ok=True)
            if pdf_path.exists():
                pdf_path.unlink()
            download_info.value.save_as(str(pdf_path))
            if self._is_valid_downloaded_pdf(pdf_path):
                return True

            sample = self._read_file_sample(pdf_path)
            logger.info("Europe PMC download 事件保存结果不是有效PDF，删除: path=%s, sample=%r", pdf_path, sample)
            try:
                pdf_path.unlink()
            except OSError:
                pass
            return False
        except Exception as exc:
            logger.info("Europe PMC 点击后未捕获 download 事件，尝试捕获页面跳转: %s", exc)

        try:
            with page.expect_popup(timeout=short_timeout) as popup_info:
                pdf_link.first.click()
            popup = popup_info.value
            popup_url = self._wait_for_page_url(popup, timeout_ms=short_timeout)
            if popup_url:
                logger.info("Europe PMC Open PDF 打开新页面: %s", popup_url)
                return self._download_pdf_with_playwright_request(context, popup_url, pdf_path, timeout_ms)
            logger.info("Europe PMC Open PDF 新页面未在超时内产生有效URL")
        except Exception as exc:
            logger.info("Europe PMC 点击后未捕获 popup，尝试当前页跳转: %s", exc)

        try:
            before_url = page.url
            pdf_link.first.click()
            page_url = self._wait_for_page_url(page, timeout_ms=short_timeout, previous_url=before_url)
            if page_url:
                logger.info("Europe PMC Open PDF 当前页跳转: %s", page_url)
                return self._download_pdf_with_playwright_request(context, page_url, pdf_path, timeout_ms)
        except Exception as exc:
            logger.info("Europe PMC 当前页跳转捕获失败: %s", exc)

        return False

    def _wait_for_page_url(self, page, *, timeout_ms: int, previous_url: Optional[str] = None) -> Optional[str]:
        deadline = self._time_func() + (timeout_ms / 1000)
        while self._time_func() < deadline:
            current_url = getattr(page, "url", "") or ""
            if current_url and current_url != "about:blank" and current_url != previous_url:
                return current_url
            self._sleep_func(0.2)
        return None

    @staticmethod
    def _browser_headers(accept: str) -> dict[str, str]:
        return {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
        }

    @staticmethod
    def _read_file_sample(path: Path, limit: int = 200) -> bytes:
        try:
            return path.read_bytes()[:limit]
        except OSError:
            return b""

    def _build_session(self) -> Any:
        if requests is None:
            raise RuntimeError("requests 未安装，无法初始化 PDFDownloader")

        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "application/pdf,application/json,*/*",
                "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
                "Connection": "keep-alive",
            }
        )
        return session

    def _contact_email(self) -> str:
        return (
            self.config.get("contact_email")
            or self.config.get("email")
            or os.environ.get("PMC_IDCONV_EMAIL")
            or os.environ.get("UNPAYWALL_EMAIL")
            or "zhangqi01@dp.tech"
        )

    def _rate_limit_wait(self) -> None:
        wait_seconds = float(self.config.get("rate_limit_seconds", 0))
        if wait_seconds > 0:
            self._sleep_func(wait_seconds)

    def _wait_for_browser_fallback_interval(self, source_name: str = "Europe PMC") -> None:
        min_interval = float(self.config.get("browser_fallback_min_interval", 5.0))
        if min_interval <= 0:
            return
        source_key = source_name.strip().lower() or "default"
        # 锁住 dict 读改写一段，sleep 也在锁内 —— 这样可以保证同一 source 的两次
        # 浏览器启动至少间隔 min_interval；不同 source 互不阻塞。
        with self._browser_fallback_lock:
            last = self._last_browser_fallback_times.get(source_key, 0.0)
            elapsed = self._time_func() - last
            wait_time = max(0.0, min_interval - elapsed)
            if wait_time > 0:
                logger.info("%s 浏览器下载限频等待: %.2f 秒", source_name, wait_time)
                self._sleep_func(wait_time)
            self._last_browser_fallback_times[source_key] = self._time_func()

    # ---------------- 并发槽位 / worker_id 管理 ----------------

    def _acquire_browser_slot(
        self,
        *,
        source: str,
        timeout: float,
    ) -> Optional[int]:
        """取一个浏览器 worker_id；返回 None 表示槽位忙，由调用方降级处理。

        Europe PMC 与 NCBI PMC 各自独立的 Semaphore + worker_id Queue，
        worker_id 用来给 ``_playwright_profile_dir`` 选互不冲突的 profile 目录。
        """
        semaphore, pool = self._semaphore_and_pool_for(source)
        if not semaphore.acquire(timeout=timeout):
            return None
        try:
            worker_id = pool.get(timeout=timeout)
        except queue.Empty:
            semaphore.release()
            return None
        return worker_id

    def _release_browser_slot(self, *, source: str, worker_id: int) -> None:
        semaphore, pool = self._semaphore_and_pool_for(source)
        try:
            pool.put_nowait(worker_id)
        finally:
            semaphore.release()

    def _semaphore_and_pool_for(self, source: str) -> tuple[threading.Semaphore, "queue.Queue[int]"]:
        key = source.strip().lower()
        if key in {"ncbi pmc", "ncbi_pmc", "ncbi"}:
            return self._ncbi_pmc_semaphore, self._ncbi_pmc_worker_pool
        return self._europepmc_semaphore, self._europepmc_worker_pool

    def _get_playwright_factory(self) -> tuple[Optional[Callable[[], Any]], type[Exception]]:
        if self._playwright_factory is not None:
            return self._playwright_factory, TimeoutError

        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            logger.warning("Playwright 不可用，跳过 Europe PMC 浏览器保底: %s", exc)
            return None, TimeoutError

        return sync_playwright, PlaywrightTimeoutError

    def _create_browser_context(
        self,
        playwright,
        *,
        headless: bool,
        user_agent: str,
        source_name: str,
        worker_id: int = 0,
        extra_launch_args: Optional[list[str]] = None,
        ignore_default_args: Optional[list[str]] = None,
        extra_context_options: Optional[dict[str, Any]] = None,
    ):
        context_options: dict[str, Any] = {
            "user_agent": user_agent,
            "accept_downloads": True,
            "viewport": self.config.get("browser_fallback_viewport", {"width": 1440, "height": 1000}),
            "locale": self.config.get("browser_fallback_locale", "en-US"),
            "timezone_id": self.config.get("browser_fallback_timezone_id", "America/New_York"),
            "extra_http_headers": {
                "Accept-Language": "en-US,en;q=0.9",
                "Upgrade-Insecure-Requests": "1",
            },
        }

        if extra_context_options:
            extras = dict(extra_context_options)
            extra_headers = extras.pop("extra_http_headers", None) or {}
            merged_headers = dict(context_options["extra_http_headers"])
            merged_headers.update(extra_headers)
            context_options.update(extras)
            context_options["extra_http_headers"] = merged_headers

        launch_options: dict[str, Any] = {"headless": headless}
        if extra_launch_args:
            launch_options["args"] = list(extra_launch_args)
        if ignore_default_args:
            launch_options["ignore_default_args"] = list(ignore_default_args)

        if self.config.get("browser_fallback_persistent_context", True):
            profile_dir = self._playwright_profile_dir(source_name, worker_id=worker_id)
            try:
                logger.info(
                    "%s 使用持久化 Playwright profile: %s (worker=%s)",
                    source_name,
                    profile_dir,
                    worker_id,
                )
                context = playwright.chromium.launch_persistent_context(
                    str(profile_dir),
                    **launch_options,
                    **context_options,
                )
                return None, context
            except Exception as exc:
                logger.warning(
                    "%s 持久化 Playwright context 启动失败，回退到临时 context: %s",
                    source_name,
                    exc,
                )

        browser = playwright.chromium.launch(**launch_options)
        context = browser.new_context(**context_options)
        return browser, context

    def _playwright_profile_dir(self, source_name: str, worker_id: int = 0) -> Path:
        configured = self.config.get("browser_fallback_user_data_dir") or os.environ.get(
            "PDFDOWNLOADER_PLAYWRIGHT_PROFILE_DIR"
        )
        base_dir = Path(configured) if configured else self.download_dir / ".playwright_profile"
        safe_source = re.sub(r"[^a-zA-Z0-9_-]+", "_", source_name.strip().lower()) or "default"
        # worker_id=0 沿用旧路径 europe_pmc / ncbi_pmc，避免老用户的持久化 profile 失效；
        # worker_id>=1 才挂后缀 _w1 / _w2 ...
        if worker_id > 0:
            safe_source = f"{safe_source}_w{worker_id}"
        profile_dir = base_dir / safe_source
        profile_dir.mkdir(parents=True, exist_ok=True)
        return profile_dir

    def _browser_headless(self) -> bool:
        configured = self.config.get("browser_fallback_headless")
        if configured is not None:
            return self._to_bool(configured)

        env_value = os.environ.get("PDFDOWNLOADER_BROWSER_HEADLESS")
        if env_value is not None:
            return self._to_bool(env_value)

        return True

    @staticmethod
    def _to_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() not in {"0", "false", "no", "off"}

    @staticmethod
    def _close_browser_context(browser, context) -> None:
        try:
            context.close()
        finally:
            if browser is not None:
                browser.close()

    @staticmethod
    def _browser_pdf_filename(literature: Literature) -> str:
        safe_title = re.sub(r"[^\w\-_\. ]", "_", literature.title)[:50].strip()
        if not safe_title:
            safe_title = "paper"
        identifier = literature.pmid or literature.doi or "unknown"
        return f"{safe_title}_{identifier}_browser.pdf"

    @staticmethod
    def _safe_page_title(page) -> str:
        try:
            return page.title()
        except Exception:
            return ""

    def _finalize_downloaded_pdf(
        self,
        pdf_path: str | os.PathLike[str],
        literature: Literature,
        pdf_url: str,
        success_message: str,
    ) -> bool:
        path = Path(pdf_path)
        if not self._is_valid_downloaded_pdf(path):
            file_size = path.stat().st_size if path.exists() else 0
            logger.warning("下载文件校验失败，疑似非PDF或残缺文件: %s (%s bytes)", path, file_size)
            if path.exists():
                try:
                    path.unlink()
                except Exception as exc:
                    logger.debug("删除无效PDF失败 %s: %s", path, exc)

            literature.pdf_downloaded = False
            literature.pdf_path = None
            literature.pdf_url = None
            return False

        literature.pdf_downloaded = True
        literature.pdf_path = str(path)
        literature.pdf_url = pdf_url
        logger.info(success_message)
        return True

    @staticmethod
    def _is_valid_downloaded_pdf(pdf_path: str | os.PathLike[str]) -> bool:
        path = Path(pdf_path)
        try:
            if not path.exists() or path.stat().st_size <= 0:
                return False

            with path.open("rb") as file:
                header = file.read(5)
                if header != b"%PDF-":
                    return False

                file_size = path.stat().st_size
                tail_size = min(file_size, 2048)
                if file_size > tail_size:
                    file.seek(-tail_size, os.SEEK_END)
                else:
                    file.seek(0)
                tail = file.read()

            return b"%%EOF" in tail
        except Exception as exc:
            logger.debug("PDF文件校验失败 %s: %s", path, exc)
            return False


class NCBIPMCBrowserDownloader:
    """通过 NCBI PMC 文章页进行浏览器兜底下载，强化反检测与真人行为模拟。"""

    SOURCE_NAME = "NCBI PMC"

    _SAME_DOMAIN_HOSTS = (
        "pmc.ncbi.nlm.nih.gov",
        "www.ncbi.nlm.nih.gov",
        "ncbi.nlm.nih.gov",
        "pubmed.ncbi.nlm.nih.gov",
    )
    _DEFAULT_REFERERS = (
        "https://pubmed.ncbi.nlm.nih.gov/",
        "https://www.ncbi.nlm.nih.gov/",
    )
    # 关键 Chromium 反自动化开关；ignore_default_args 用来去掉
    # Playwright 默认会注入的 --enable-automation。
    _DEFAULT_LAUNCH_ARGS = (
        "--disable-blink-features=AutomationControlled",
        "--disable-features=IsolateOrigins,site-per-process,AutomationControlled",
    )
    _IGNORE_DEFAULT_LAUNCH_ARGS = ("--enable-automation",)
    # 命中挑战后的指数退避档位，最后一档表示连续多次后冷却 1 小时。
    _CHALLENGE_BACKOFF_SCHEDULE = (60.0, 300.0, 900.0, 3600.0)
    _CHALLENGE_PATTERN = re.compile(
        r"captcha|recaptcha|robot|verify you are human|unusual traffic|access denied"
        r"|are you a human|please complete the security check|cf-chl-bypass|cloudflare",
        re.I,
    )

    def __init__(self, owner: PDFDownloader):
        self.owner = owner
        self._cooldown_lock = threading.Lock()
        self._cooldown_until = 0.0
        self._consecutive_challenges = 0
        self._cooldown_state_path = self._resolve_cooldown_path()
        self._load_cooldown_state()

    # ---------------- cooldown / backoff ----------------

    def _resolve_cooldown_path(self) -> Path:
        configured = self.owner.config.get("ncbi_pmc_cooldown_state_path") or os.environ.get(
            "PDFDOWNLOADER_NCBI_PMC_COOLDOWN_PATH"
        )
        path = Path(configured) if configured else self.owner.download_dir / ".ncbi_pmc_cooldown.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _load_cooldown_state(self) -> None:
        try:
            payload = json.loads(self._cooldown_state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:
            logger.debug("NCBI PMC 冷却状态加载失败 %s: %s", self._cooldown_state_path, exc)
            return

        try:
            self._cooldown_until = float(payload.get("cooldown_until_ts", 0.0) or 0.0)
            self._consecutive_challenges = int(payload.get("consecutive_challenges", 0) or 0)
        except (TypeError, ValueError) as exc:
            logger.debug("NCBI PMC 冷却状态字段非法 %s: %s", self._cooldown_state_path, exc)
            self._cooldown_until = 0.0
            self._consecutive_challenges = 0

    def _persist_cooldown_state(self) -> None:
        payload = {
            "cooldown_until_ts": self._cooldown_until,
            "consecutive_challenges": self._consecutive_challenges,
            "updated_at": time.time(),
        }
        try:
            self._cooldown_state_path.write_text(
                json.dumps(payload, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("NCBI PMC 冷却状态写入失败 %s: %s", self._cooldown_state_path, exc)

    def _cooldown_remaining(self) -> float:
        with self._cooldown_lock:
            return max(0.0, self._cooldown_until - self.owner._time_func())

    def _record_challenge(self) -> None:
        with self._cooldown_lock:
            self._consecutive_challenges = min(
                self._consecutive_challenges + 1,
                len(self._CHALLENGE_BACKOFF_SCHEDULE),
            )
            base = self._CHALLENGE_BACKOFF_SCHEDULE[self._consecutive_challenges - 1]
            backoff = base * random.uniform(0.85, 1.25)
            self._cooldown_until = self.owner._time_func() + backoff
            self._persist_cooldown_state()
            consecutive = self._consecutive_challenges
        logger.warning(
            "NCBI PMC 触发访问校验，进入冷却 %.0f 秒（连续 %s 次）",
            backoff,
            consecutive,
        )

    def _record_success(self) -> None:
        with self._cooldown_lock:
            if self._consecutive_challenges == 0 and self._cooldown_until == 0.0:
                return
            self._consecutive_challenges = 0
            self._cooldown_until = 0.0
            self._persist_cooldown_state()

    # ---------------- human-like helpers ----------------

    def _human_dwell(
        self,
        mean_seconds: float,
        *,
        jitter: float = 0.4,
        min_seconds: float = 0.0,
        description: str = "",
    ) -> None:
        if mean_seconds <= 0:
            return
        spread = max(0.0, mean_seconds * jitter)
        seconds = random.gauss(mean_seconds, spread) if spread > 0 else mean_seconds
        seconds = max(min_seconds, seconds)
        seconds = min(seconds, mean_seconds + spread * 3)
        if description:
            logger.debug("NCBI PMC %s: %.2f 秒", description, seconds)
        self.owner._sleep_func(seconds)

    def _human_mouse_meander(self, page, *, steps_range: tuple[int, int] = (2, 4)) -> None:
        try:
            box = page.viewport_size or {"width": 1280, "height": 800}
            width = max(120, int(box.get("width", 1280)))
            height = max(120, int(box.get("height", 800)))
            steps = random.randint(*steps_range)
            for _ in range(steps):
                x = random.randint(40, width - 40)
                y = random.randint(80, height - 80)
                page.mouse.move(x, y, steps=random.randint(8, 18))
                self._human_dwell(random.uniform(0.08, 0.22))
        except Exception as exc:
            logger.debug("NCBI PMC 鼠标漫游失败（忽略）: %s", exc)

    def _human_scroll(self, page) -> None:
        try:
            for _ in range(random.randint(1, 3)):
                offset = random.randint(180, 520)
                page.mouse.wheel(0, offset)
                self._human_dwell(random.uniform(0.18, 0.45))
        except Exception as exc:
            logger.debug("NCBI PMC 模拟滚动失败（忽略）: %s", exc)

    def _human_click(self, page, locator) -> None:
        try:
            locator.scroll_into_view_if_needed(timeout=5000)
        except Exception as exc:
            logger.debug("NCBI PMC scroll_into_view 失败（忽略）: %s", exc)

        try:
            locator.hover(timeout=5000)
        except Exception as exc:
            logger.debug("NCBI PMC hover 失败（忽略）: %s", exc)

        self._human_dwell(
            random.uniform(0.25, 0.55),
            jitter=0.3,
            min_seconds=0.12,
            description="hover 后停顿",
        )

        try:
            locator.click(delay=random.randint(40, 140))
        except Exception:
            try:
                locator.click()
            except Exception as exc:
                logger.debug("NCBI PMC 点击失败: %s", exc)
                raise

    # ---------------- stealth context ----------------

    @staticmethod
    def _build_stealth_init_script() -> str:
        # 兜底 init script：playwright-stealth 缺席时也能修补主要指纹。
        # 使用原型 setter 避免被 Object.getOwnPropertyDescriptor 直接识破。
        return r"""
(() => {
  try {
    const proto = Object.getPrototypeOf(navigator);
    Object.defineProperty(proto, 'webdriver', { get: () => undefined });
  } catch (_) {}
  try {
    if (!window.chrome) {
      window.chrome = { runtime: {}, app: { isInstalled: false } };
    }
  } catch (_) {}
  try {
    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
  } catch (_) {}
  try {
    const orig = navigator.permissions && navigator.permissions.query;
    if (orig) {
      navigator.permissions.query = (params) =>
        params && params.name === 'notifications'
          ? Promise.resolve({ state: Notification.permission })
          : orig(params);
    }
  } catch (_) {}
  try {
    Object.defineProperty(navigator, 'plugins', {
      get: () => [
        { name: 'PDF Viewer', filename: 'internal-pdf-viewer' },
        { name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer' },
        { name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer' },
        { name: 'Microsoft Edge PDF Viewer', filename: 'internal-pdf-viewer' },
        { name: 'WebKit built-in PDF', filename: 'internal-pdf-viewer' },
      ],
    });
  } catch (_) {}
  try {
    Object.defineProperty(navigator, 'mimeTypes', {
      get: () => [{ type: 'application/pdf' }, { type: 'text/pdf' }],
    });
  } catch (_) {}
  try {
    const getParameter = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function (parameter) {
      if (parameter === 37445) { return 'Apple Inc.'; }
      if (parameter === 37446) { return 'Apple M1'; }
      return getParameter.call(this, parameter);
    };
  } catch (_) {}
})();
"""

    def _apply_stealth_to_context(self, context) -> None:
        try:
            from playwright_stealth import Stealth
        except Exception as exc:
            logger.info(
                "NCBI PMC 未启用 playwright-stealth（未安装），仅使用内置 init script: %s",
                exc,
            )
            return

        try:
            stealth = Stealth(
                navigator_platform_override="MacIntel",
                navigator_languages_override=("en-US", "en"),
                init_scripts_only=True,
            )
            stealth.apply_stealth_sync(context)
            logger.debug("NCBI PMC 已应用 playwright-stealth 指纹修补")
        except Exception as exc:
            logger.warning(
                "NCBI PMC playwright-stealth 应用失败，回退仅自带 init script: %s",
                exc,
            )

    def _create_stealth_context(self, playwright, *, worker_id: int = 0):
        headless = self.owner._browser_headless()
        user_agent = self.owner.config.get("browser_fallback_user_agent", DEFAULT_USER_AGENT)

        extra_launch_args = list(self._DEFAULT_LAUNCH_ARGS) + list(
            self.owner.config.get("ncbi_pmc_extra_launch_args", []) or []
        )
        ignore_default_args = list(self._IGNORE_DEFAULT_LAUNCH_ARGS) + list(
            self.owner.config.get("ncbi_pmc_ignore_default_args", []) or []
        )

        extra_context_options: dict[str, Any] = {
            "color_scheme": "light",
            "reduced_motion": "no-preference",
            "extra_http_headers": {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-User": "?1",
                "Sec-Fetch-Dest": "document",
                "Sec-CH-UA": '"Chromium";v="124", "Not.A/Brand";v="24", "Google Chrome";v="124"',
                "Sec-CH-UA-Mobile": "?0",
                "Sec-CH-UA-Platform": '"macOS"',
            },
        }

        browser, context = self.owner._create_browser_context(
            playwright,
            headless=headless,
            user_agent=user_agent,
            source_name=self.SOURCE_NAME,
            worker_id=worker_id,
            extra_launch_args=extra_launch_args,
            ignore_default_args=ignore_default_args,
            extra_context_options=extra_context_options,
        )

        try:
            context.add_init_script(self._build_stealth_init_script())
        except Exception as exc:
            logger.debug("NCBI PMC add_init_script 失败（忽略）: %s", exc)

        self._apply_stealth_to_context(context)
        return browser, context

    # ---------------- fetch strategy helpers ----------------

    @classmethod
    def _is_internal_url(cls, url: Optional[str]) -> bool:
        if not url:
            return False
        try:
            host = (urllib.parse.urlparse(url).hostname or "").lower()
        except Exception:
            return False
        if not host:
            return False
        return any(host == h or host.endswith("." + h) for h in cls._SAME_DOMAIN_HOSTS)

    def _pick_referer(self) -> str:
        configured = self.owner.config.get("ncbi_pmc_referers")
        candidates = list(configured) if configured else list(self._DEFAULT_REFERERS)
        if not candidates:
            return self._DEFAULT_REFERERS[0]
        return random.choice(candidates)

    # ---------------- main flow ----------------

    def download_pdf(
        self,
        literature: Literature,
        *,
        pmcid_hint: Optional[str] = None,
    ) -> bool:
        if not self.owner.config.get("enable_browser_fallback", True):
            return False
        if not self.owner.config.get("enable_ncbi_pmc_browser_fallback", True):
            return False

        if pmcid_hint:
            pmcid = self.owner._normalize_pmcid(pmcid_hint)
        else:
            doi = (getattr(literature, "doi", None) or "").strip() or None
            if not literature.pmid and not doi:
                logger.info(
                    "NCBI PMC 跳过：文献无 PMID 也无 DOI — title=%r",
                    self.owner._title_hint(literature),
                )
                return False

            pmcid = self.owner._pmcid_resolver.resolve(pmid=literature.pmid, doi=doi)
            if not pmcid:
                logger.info(
                    "NCBI PMC 跳过：无法解析 PMCID — PMID=%s, doi=%s, title=%r",
                    literature.pmid,
                    doi,
                    self.owner._title_hint(literature),
                )
                return False

        cooldown_left = self._cooldown_remaining()
        if cooldown_left > 0:
            logger.info(
                "NCBI PMC 处于挑战冷却期，剩余 %.0f 秒，跳过本次尝试 — pmcid=%s, title=%r",
                cooldown_left,
                pmcid,
                self.owner._title_hint(literature),
            )
            return False

        article_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        playwright_factory, timeout_error = self.owner._get_playwright_factory()
        if playwright_factory is None:
            return False

        # 并发槽位：从 owner 的 NCBI 池子里拿一个 worker_id，对应一个独立 profile 目录；
        # 拿不到（ncbi_pmc_max_concurrency 全占）就最多等 ncbi_pmc_browser_acquire_timeout（默认 60s）。
        # 单文献最多花 ncbi_pmc_total_timeout_ms（默认 60s），到点强制结束。
        acquire_timeout = float(
            self.owner.config.get(
                "ncbi_pmc_browser_acquire_timeout",
                self.owner.config.get("browser_fallback_acquire_timeout", 60),
            )
        )
        worker_id = self.owner._acquire_browser_slot(
            source=self.SOURCE_NAME, timeout=acquire_timeout
        )
        if worker_id is None:
            logger.warning("NCBI PMC 浏览器兜底并发槽位忙，跳过本次尝试")
            return False

        total_timeout_ms = int(self.owner.config.get("ncbi_pmc_total_timeout_ms", 60000))
        stage = "初始化"
        started_at = time.time()
        deadline_ts = started_at + total_timeout_ms / 1000.0

        def remaining_ms(min_floor: int = 1000) -> int:
            left = int((deadline_ts - time.time()) * 1000)
            return max(min_floor, left)

        def out_of_budget() -> bool:
            return time.time() >= deadline_ts

        try:
            pdf_path = self.owner.download_dir / self.owner._browser_pdf_filename(literature)
            referer = self._pick_referer()

            logger.info(
                "NCBI PMC 页面兜底使用 PMCID: %s (worker=%s, budget=%sms)",
                pmcid,
                worker_id,
                total_timeout_ms,
            )
            logger.info("尝试 NCBI PMC 页面兜底下载: %s (referer=%s)", article_url, referer)

            with playwright_factory() as playwright:
                browser, context = self._create_stealth_context(playwright, worker_id=worker_id)
                page = context.new_page()

                try:
                    stage = "打开文章页"
                    response = page.goto(
                        article_url,
                        timeout=remaining_ms(),
                        wait_until="domcontentloaded",
                        referer=referer,
                    )
                    status = response.status if response is not None else "unknown"
                    logger.info(
                        "NCBI PMC 页面 DOM 加载完成: url=%s, status=%s, elapsed=%.1fs",
                        page.url,
                        status,
                        time.time() - started_at,
                    )

                    if out_of_budget():
                        logger.warning(
                            "NCBI PMC 60s 预算已耗尽（页面加载后）: url=%s",
                            page.url,
                        )
                        return False

                    stage = "等待页面稳定"
                    try:
                        page.wait_for_load_state("networkidle", timeout=remaining_ms())
                    except timeout_error as exc:
                        logger.warning(
                            "NCBI PMC 等待 networkidle 超时，继续查找 PDF 链接: url=%s, elapsed=%.1fs, error=%s",
                            page.url,
                            time.time() - started_at,
                            exc,
                        )

                    if out_of_budget():
                        logger.warning("NCBI PMC 60s 预算已耗尽（networkidle 后）")
                        return False

                    if self._page_has_access_challenge(page):
                        title = self.owner._safe_page_title(page)
                        logger.warning(
                            "NCBI PMC 页面命中访问校验: url=%s, title=%r",
                            page.url,
                            title,
                        )
                        self._record_challenge()
                        return False

                    stage = "定位PDF按钮"
                    pdf_link = self._find_pdf_link(page)
                    if pdf_link is None:
                        logger.warning(
                            "NCBI PMC 页面未找到 PDF 按钮: article_url=%s, current_url=%s, title=%r",
                            article_url,
                            page.url,
                            self.owner._safe_page_title(page),
                        )
                        return False

                    if out_of_budget():
                        logger.warning("NCBI PMC 60s 预算已耗尽（定位 PDF 按钮后）")
                        return False

                    stage = "解析PDF链接"
                    pdf_url = self._extract_pdf_url(page, pdf_link)
                    download_ok = False

                    # 关键改造：日志证明只要浏览器先打开过文章页，NCBI 就会下发
                    # cloudpmc-viewer-pow / ncbi_sid 等 cookie 到 context；之后
                    # context.request.get(pdf_url) 能直接拿到真 PDF。
                    # 旧实现先点击 PDF 按钮，但 NCBI 的 PDF Viewer 不会触发
                    # download / popup / navigation 事件，导致脚本卡 ~3 分钟。
                    # 所以新策略：有 href 就先 request.get；只有完全没 href
                    # 才走点击降级。
                    if pdf_url:
                        if self.owner._download_pdf_with_playwright_request(
                            context, pdf_url, pdf_path, remaining_ms()
                        ):
                            logger.info(
                                "NCBI PMC 通过浏览器 cookie 直接 request 下载成功: %s",
                                pdf_url,
                            )
                            download_ok = True
                        elif not out_of_budget() and self._click_pdf_and_capture(
                            page, pdf_link, context, pdf_path, remaining_ms()
                        ):
                            logger.info(
                                "NCBI PMC request 失败，回退点击下载成功: %s",
                                pdf_url,
                            )
                            download_ok = True
                    else:
                        # 没有 href 只能用点击触发的方式
                        if self._click_pdf_and_capture(
                            page, pdf_link, context, pdf_path, remaining_ms()
                        ):
                            logger.info("NCBI PMC 无 href，通过点击触发下载成功")
                            download_ok = True

                    if not download_ok:
                        logger.warning(
                            "NCBI PMC PDF 按钮未能触发下载或PDF页面: pdf_url=%s, article_url=%s, "
                            "current_url=%s, title=%r, elapsed=%.1fs",
                            pdf_url,
                            article_url,
                            page.url,
                            self.owner._safe_page_title(page),
                            time.time() - started_at,
                        )
                        return False
                finally:
                    self.owner._close_browser_context(browser, context)

            ok = self.owner._finalize_downloaded_pdf(
                pdf_path,
                literature,
                article_url,
                f"NCBI PMC 页面兜底下载成功: {pdf_path}",
            )
            if ok:
                self._record_success()
            return ok
        except timeout_error:
            logger.warning(
                "NCBI PMC 页面兜底超时: stage=%s, url=%s, elapsed=%.1fs",
                stage,
                article_url,
                time.time() - started_at,
                exc_info=True,
            )
            return False
        except Exception as exc:
            logger.warning(
                "NCBI PMC 页面兜底失败: stage=%s, url=%s, elapsed=%.1fs, error=%s",
                stage,
                article_url,
                time.time() - started_at,
                exc,
                exc_info=True,
            )
            return False
        finally:
            self.owner._release_browser_slot(source=self.SOURCE_NAME, worker_id=worker_id)

    @classmethod
    def _page_has_access_challenge(cls, page) -> bool:
        url = (getattr(page, "url", "") or "").lower()
        title = ""
        body_text = ""
        try:
            title = (page.title() or "").lower()
        except Exception:
            pass
        try:
            body_text = (page.locator("body").inner_text(timeout=3000) or "").lower()
        except Exception:
            pass

        challenge_text = " ".join([url, title, body_text[:5000]])
        return bool(cls._CHALLENGE_PATTERN.search(challenge_text))

    _PDF_PICK_ATTR = "data-pmc-pdf-pick"
    _MOBILE_GA_LABEL_PATTERN = re.compile(r"mobile", re.I)

    def _find_pdf_link(self, page):
        # 改造点：原实现拿到第一个匹配的 anchor 就返回，但 PMC 文章页里
        # /instance/.../bin/<NIHMSxxx-supplement-*.pdf> 这类补充材料经常
        # 排在主 PDF 之前，导致下载下来不是正文。
        # 另一个坑是 NCBI PMC 文章页有两个 aria-label="Download PDF" 的 anchor：
        # 桌面版 (data-ga-label="pdf_download") 和移动端 (data-ga-label="pdf_download_mobile")。
        # 桌面 viewport 下移动端那个被 CSS display:none，但仍然在 DOM 顺序里靠前，
        # 选中后点击只会一直 timeout（element is not visible）。所以这里：
        #   1) 收集 anchor 时同时拿 visible + data-ga-label；
        #   2) 优先在 "可见 + 非 mobile" 子集里选；选不到才退回全量。
        #   3) 用 _classify_pdf_url 选 main > unknown；
        #   4) 在 DOM 上给中选的 anchor 打一个唯一属性，再用普通 CSS
        #      locator 拿到真正的 Locator，保留后续 hover / click 流。
        try:
            anchors = page.evaluate(
                """() => Array.from(document.querySelectorAll('a')).map((anchor) => {
                    let visible = false;
                    try {
                        const rect = anchor.getBoundingClientRect();
                        const style = window.getComputedStyle(anchor);
                        visible = (
                            rect.width > 0 &&
                            rect.height > 0 &&
                            style.display !== 'none' &&
                            style.visibility !== 'hidden' &&
                            style.opacity !== '0'
                        );
                    } catch (_) {}
                    return {
                        href: anchor.href || '',
                        text: anchor.textContent || '',
                        aria: anchor.getAttribute('aria-label') || '',
                        title: anchor.getAttribute('title') || '',
                        ga_label: anchor.getAttribute('data-ga-label') || '',
                        visible: visible,
                    };
                })"""
            )
        except Exception as exc:
            logger.debug("NCBI PMC 收集 anchor 失败: %s", exc)
            anchors = []

        if not isinstance(anchors, list):
            anchors = []

        url, kind = self._pick_best_anchor(anchors, page.url)
        if url:
            locator = self._mark_and_locate_anchor(page, url)
            if locator is not None:
                logger.info("NCBI PMC 选定 PDF 链接(kind=%s): %s", kind, url)
                return locator
            logger.debug("NCBI PMC DOM 标记失败，回退到 role 查找")

        if kind == "only_supplement":
            logger.info(
                "NCBI PMC 仅找到补充材料 PDF，跳过下载: page_url=%s", page.url
            )
            return None

        # 兜底：原来的 role 查找。注意此分支不区分主文/附件，命中后还要再 classify。
        try:
            primary = page.get_by_role(
                "link",
                name=re.compile(r"\b(pdf|download pdf|pdf version)\b", re.I),
            )
            if primary.count() > 0:
                fallback = primary.first
                href = self._safe_attr(fallback, "href")
                if href and PDFDownloader._classify_pdf_url(
                    urllib.parse.urljoin(page.url, href), "pdf"
                ) == "supplement":
                    logger.info(
                        "NCBI PMC role 兜底命中补充材料，跳过: %s", href
                    )
                    return None
                return fallback
        except Exception as exc:
            logger.debug("NCBI PMC role 查找 PDF 链接失败: %s", exc)

        return None

    def _pick_best_anchor(
        self, anchors: list[dict[str, Any]], page_url: str
    ) -> tuple[Optional[str], str]:
        """优先在 "可见 + 非 mobile" 子集里挑 PDF 链接，失败再回退到全量。

        返回 (resolved_url, classification)；与 ``_select_best_pdf_anchor`` 对齐。
        """

        def _is_mobile_anchor(anchor: dict[str, Any]) -> bool:
            ga_label = (anchor.get("ga_label") or "").strip()
            if ga_label and self._MOBILE_GA_LABEL_PATTERN.search(ga_label):
                return True
            text = " ".join(
                [
                    str(anchor.get("aria") or ""),
                    str(anchor.get("title") or ""),
                ]
            )
            return bool(self._MOBILE_GA_LABEL_PATTERN.search(text))

        visible = [
            anchor
            for anchor in anchors
            if anchor.get("visible") and not _is_mobile_anchor(anchor)
        ]

        if visible:
            url, kind = PDFDownloader._select_best_pdf_anchor(visible, page_url)
            if url:
                return url, kind

        # 退回到全量：可能 visible 计算异常，或者站点的 PDF 按钮真的隐藏在折叠面板里，
        # 不能仅靠可见性一刀切。
        return PDFDownloader._select_best_pdf_anchor(anchors, page_url)

    def _mark_and_locate_anchor(self, page, target_url: str):
        """在 DOM 上给目标 anchor 打一个 data 属性，再用普通 CSS 取出 Locator。

        踩过的坑：NCBI PMC 文章页里桌面版 (data-ga-label="pdf_download") 和
        mobile 版 (data-ga-label="pdf_download_mobile") 两个 anchor 的 href
        其实是**同一个 URL**，所以单看 URL 区分不出来；如果 mobile 在 DOM 顺序
        靠前，``Array.find(href === target)`` 会返回隐藏元素，Playwright 点击
        会一直 timeout（element is not visible）。所以这里的策略是：
          1) 先在"可见 + 非 mobile"的 anchor 子集里找匹配；
          2) 没找到再退回到 mobile / 不可见 anchor。
        """
        attr = self._PDF_PICK_ATTR
        try:
            page.evaluate(
                """([target, attr]) => {
                    document.querySelectorAll(`[${attr}]`).forEach((el) => el.removeAttribute(attr));
                    const isVisible = (el) => {
                        try {
                            const rect = el.getBoundingClientRect();
                            const style = window.getComputedStyle(el);
                            return (
                                rect.width > 0 &&
                                rect.height > 0 &&
                                style.display !== 'none' &&
                                style.visibility !== 'hidden' &&
                                style.opacity !== '0'
                            );
                        } catch (_) {
                            return false;
                        }
                    };
                    const isMobile = (el) => {
                        const ga = (el.getAttribute('data-ga-label') || '').toLowerCase();
                        if (ga.includes('mobile')) return true;
                        const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                        if (aria.includes('mobile')) return true;
                        return false;
                    };
                    const links = Array.from(document.querySelectorAll('a'));
                    const matches = links.filter((a) => (a.href || '') === target);
                    const candidates = [
                        matches.filter((a) => isVisible(a) && !isMobile(a)),
                        matches.filter((a) => isVisible(a)),
                        matches.filter((a) => !isMobile(a)),
                        matches,
                    ];
                    for (const group of candidates) {
                        const picked = group[0];
                        if (picked) {
                            picked.setAttribute(attr, '1');
                            return true;
                        }
                    }
                    return false;
                }""",
                [target_url, attr],
            )
        except Exception as exc:
            logger.debug("NCBI PMC DOM 标记 anchor 失败: %s", exc)
            return None

        try:
            locator = page.locator(f'a[{attr}="1"]').first
            if locator.count() == 0:
                return None
            return locator
        except Exception as exc:
            logger.debug("NCBI PMC 通过 data 属性定位失败: %s", exc)
            return None

    @staticmethod
    def _safe_attr(locator, name: str) -> Optional[str]:
        try:
            return locator.get_attribute(name)
        except Exception:
            return None

    @staticmethod
    def _extract_pdf_url(page, pdf_link) -> Optional[str]:
        try:
            href = pdf_link.get_attribute("href")
        except Exception:
            href = None
        if not href:
            return None
        return urllib.parse.urljoin(page.url, href)

    def _click_pdf_and_capture(self, page, pdf_link, context, pdf_path: Path, timeout_ms: int) -> bool:
        # timeout_ms 是调用方剩余的总预算；下面三段（download/popup/跳转）共享这个预算。
        # 关键：每段都用 _segment_timeout() 重新算"当前剩余 / 还要走几段"，避免任何一段
        # 把所有预算耗光。同时 short_timeout_cap 给单段一个上限，防止预算很大时单段挂太久。
        deadline_ts = time.time() + timeout_ms / 1000.0
        short_timeout_cap = int(
            self.owner.config.get("ncbi_pmc_click_capture_timeout_ms", 15000)
        )

        def _segment_timeout(remaining_segments: int, min_floor: int = 1500) -> int:
            left_ms = int((deadline_ts - time.time()) * 1000)
            if left_ms <= min_floor:
                return min_floor
            share = left_ms // max(1, remaining_segments)
            return max(min_floor, min(short_timeout_cap, share))

        try:
            seg_timeout = _segment_timeout(3)
            with page.expect_download(timeout=seg_timeout) as download_info:
                self._human_click(page, pdf_link)
            self.owner.download_dir.mkdir(parents=True, exist_ok=True)
            if pdf_path.exists():
                pdf_path.unlink()
            download_info.value.save_as(str(pdf_path))
            if self.owner._is_valid_downloaded_pdf(pdf_path):
                return True

            sample = self.owner._read_file_sample(pdf_path)
            logger.info(
                "NCBI PMC download 事件保存结果不是有效PDF，删除: path=%s, sample=%r",
                pdf_path,
                sample,
            )
            try:
                pdf_path.unlink()
            except OSError:
                pass
            return False
        except Exception as exc:
            logger.info("NCBI PMC 点击后未捕获 download 事件，尝试捕获页面跳转: %s", exc)

        try:
            seg_timeout = _segment_timeout(2)
            with page.expect_popup(timeout=seg_timeout) as popup_info:
                self._human_click(page, pdf_link)
            popup = popup_info.value
            popup_url = self.owner._wait_for_page_url(popup, timeout_ms=_segment_timeout(2))
            if popup_url:
                logger.info("NCBI PMC PDF 打开新页面: %s", popup_url)
                if self._is_internal_url(popup_url):
                    if self._capture_pdf_via_browser(popup, pdf_path, _segment_timeout(1)):
                        return True
                return self.owner._download_pdf_with_playwright_request(
                    context, popup_url, pdf_path, _segment_timeout(1)
                )
            logger.info("NCBI PMC PDF 新页面未在超时内产生有效URL")
        except Exception as exc:
            logger.info("NCBI PMC 点击后未捕获 popup，尝试当前页跳转: %s", exc)

        try:
            before_url = page.url
            self._human_click(page, pdf_link)
            page_url = self.owner._wait_for_page_url(
                page, timeout_ms=_segment_timeout(1), previous_url=before_url
            )
            if page_url:
                logger.info("NCBI PMC PDF 当前页跳转: %s", page_url)
                # NCBI 的 articles/PMCxxx/pdf/yyy.pdf 第一次 GET 通常会落到一个
                # "Preparing to download..." 的 HTML 跳板页，再由 meta-refresh /
                # JS redirect 到真 PDF。直接 request.get 拿到的是跳板页 HTML，
                # 所以这里改成走 _capture_pdf_via_browser：先让浏览器自己把跳板
                # 页执行完、稳定到真 PDF URL，再用浏览器会话 fetch。
                if self._capture_pdf_via_browser(page, pdf_path, _segment_timeout(1)):
                    return True
                # 浏览器路径失败时，再退回原来的 request.get 兜底。
                return self.owner._download_pdf_with_playwright_request(
                    context, page.url or page_url, pdf_path, _segment_timeout(1)
                )
        except Exception as exc:
            logger.info("NCBI PMC 当前页跳转捕获失败: %s", exc)

        return False

    def _capture_pdf_via_browser(self, page, pdf_path: Path, timeout_ms: int) -> bool:
        # 当 PDF 在新 tab 中以 PDF Viewer 打开（或者 NCBI 把 PDF URL 当作 HTML
        # 跳板页处理）时，浏览器不会触发 download 事件，所以直接借用 Playwright
        # 的 context.request 拿一份与浏览器同会话（含 cookie）的内容。
        # 关键改动：先 wait_for_load_state(domcontentloaded) -> 再尝试 networkidle，
        # 让 NCBI "Preparing to download..." 这种中间跳板页跑完 redirect。
        try:
            page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        except Exception as exc:
            logger.debug("NCBI PMC 等待 domcontentloaded 失败（忽略）: %s", exc)

        try:
            page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except Exception as exc:
            logger.debug("NCBI PMC 等待 networkidle 失败（忽略）: %s", exc)

        url = getattr(page, "url", "") or ""
        if not url or not url.lower().startswith("http"):
            return False

        try:
            response = page.context.request.get(
                url,
                timeout=timeout_ms,
                headers={"Accept": "application/pdf,*/*;q=0.9"},
            )
            if not response.ok:
                logger.info(
                    "NCBI PMC popup PDF 请求失败: status=%s, url=%s",
                    response.status,
                    url,
                )
                return False

            self.owner.download_dir.mkdir(parents=True, exist_ok=True)
            if pdf_path.exists():
                pdf_path.unlink()
            pdf_path.write_bytes(response.body())
            return self.owner._is_valid_downloaded_pdf(pdf_path)
        except Exception as exc:
            logger.info("NCBI PMC popup PDF 抓取失败: url=%s, error=%s", url, exc)
            return False


__all__ = ["PDFDownloader", "NCBIPMCBrowserDownloader"]
