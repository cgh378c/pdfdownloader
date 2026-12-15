"""Verify the original downloader's async DOI wrapper without network calls."""

import argparse
import importlib.util
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def load_api(source_path):
    spec = importlib.util.spec_from_file_location("pdfdownloader_api_under_test", source_path)
    module = importlib.util.module_from_spec(spec)
    imports = {
        spec.name: module,
        "robust_pdf_downloader": SimpleNamespace(RobustUnifiedPDFDownloader=Mock()),
        "pdfdownloaderbase": SimpleNamespace(Literature=object),
    }
    package = source_path.parent.name
    imports[f"{package}.robust_pdf_downloader"] = imports["robust_pdf_downloader"]
    imports[f"{package}.pdfdownloaderbase"] = imports["pdfdownloaderbase"]
    # The upstream module adds its directory to sys.path on import.
    with patch.dict(sys.modules, imports), patch.object(sys, "path", sys.path.copy()):
        spec.loader.exec_module(module)
    return module


def make_test(api_module, refactored):
    class AsyncDownloadTest(unittest.IsolatedAsyncioTestCase):
        async def test_passes_doi_to_worker_and_returns_result(self):
            doi = "10.0000/offline-example"
            expected = api_module.DownloadResult(success=True, status="success")
            event_loop_thread = threading.get_ident()
            worker_threads = []

            def download(_doi):
                worker_threads.append(threading.get_ident())
                return expected

            sync_api = Mock()
            sync_api.download_by_doi.side_effect = download
            with patch.object(api_module, "PDFDownloaderAPI", return_value=sync_api):
                async_api = api_module.AsyncPDFDownloaderAPI(max_workers=1)
            try:
                result = await async_api.download_by_doi(doi)
            finally:
                async_api.close()

            sync_api.download_by_doi.assert_called_once_with(doi)
            self.assertNotEqual(worker_threads[0], event_loop_thread)
            self.assertIs(result, expected)

        @unittest.skipUnless(refactored, "requires async-api-refactor.patch")
        async def test_context_manager_closes_off_loop_after_error(self):
            event_loop_thread = threading.get_ident()
            sync_api = Mock()
            with patch.object(api_module, "PDFDownloaderAPI", return_value=sync_api):
                async_api = api_module.create_async_api(max_workers=1)

            with patch.object(async_api, "close", wraps=async_api.close) as close:
                close_threads = []

                def record_close_thread():
                    close_threads.append(threading.get_ident())

                sync_api.close.side_effect = record_close_thread
                with self.assertRaisesRegex(ValueError, "caller failed"):
                    async with async_api as entered:
                        self.assertIs(entered, async_api)
                        raise ValueError("caller failed")

            close.assert_called_once_with()
            sync_api.close.assert_called_once_with()
            self.assertNotEqual(close_threads[0], event_loop_thread)
            with self.assertRaises(RuntimeError):
                await async_api.download_by_doi("10.0000/offline-example")
            sync_api.download_by_doi.assert_not_called()

    return AsyncDownloadTest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="path to the original pdf_api.py")
    parser.add_argument("--refactored", action="store_true", help="also test async cleanup")
    args = parser.parse_args()
    source = args.source.resolve()
    if not source.is_file() or source.suffix != ".py":
        parser.error(f"expected a Python source file: {source}")

    test_case = make_test(load_api(source), args.refactored)
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_case)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
