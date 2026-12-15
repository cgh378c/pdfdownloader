"""Overlap two public downloads to a single path with controlled HTTP bodies."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from test_interrupted_download import reply


class ConcurrentDownloadTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)
        self.client = object.__new__(RobustUnifiedPDFDownloader)
        self.client.download_dir = directory.name
        self.client.config = {"retry_delay": 0}
        self.client.cache_file = str(self.out / "pdf_url_cache.json")
        self.client._url_cache = {}
        self.client.classify_oa_status = Mock()
        self.client.success_tracker = None
        self.client.update_download_stat = Mock()
        self.client._iter_alternative_sources = Mock(return_value=[])
        self.client._get_site_specific_config = Mock(return_value={"max_retries": 1, "timeout": 10})
        self.client._refresh_session_if_needed = Mock()
        self.client._rate_limit_wait = Mock()
        self.client._get_adaptive_timeout = Mock(return_value=10)
        self.client.network_monitor = Mock()
        self.a, self.b = [SimpleNamespace(title="Review", pmid="123", is_open_access=True,
                             open_access_pdf_url=f"https://example.org/{name}", pdf_downloaded=False)
                          for name in ("first", "second")]
        self.dest = self.out / "Review_123.pdf"
        self.dest.write_bytes(b"%PDF-old")
        self.data = {p.open_access_pdf_url: b"%PDF-" + bytes([i]) * 80000
                     for i, p in enumerate((self.a, self.b), 1)}

    def verify_final(self):
        self.assertEqual(self.dest.read_bytes(), self.data[self.b.open_access_pdf_url])
        self.assertEqual(json.loads(Path(self.client.cache_file).read_text()), {"123": self.b.open_access_pdf_url})
        self.assertEqual(set(self.out.iterdir()), {self.dest, Path(self.client.cache_file), self.out / "pdf_url_cache.json.lock"})
        self.assertEqual(Path(self.b.pdf_path), self.dest)

    def get(self, url, *, headers, **kwargs):
        return reply(200, self.data[url]) if "Range" in headers else reply(200)

    def test_late_return_from_first_writer_preserves_second_source(self):
        self.client.session = SimpleNamespace(get=self.get)
        transfer = self.client._download_with_chunking
        published = Event()
        release = Event()

        def wait_after_transfer(url, *args):
            result = transfer(url, *args)
            if url == self.a.open_access_pdf_url:
                published.set()
                if not release.wait(5):
                    raise TimeoutError("second download stalled")
            return result

        self.client._download_with_chunking = wait_after_transfer
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.client.download_pdf, self.a)
            try:
                self.assertTrue(published.wait(5))
                self.assertEqual(self.dest.read_bytes(), self.data[self.a.open_access_pdf_url])
                self.assertTrue(self.client.download_pdf(self.b))
            finally:
                release.set()
            self.assertTrue(first.result(timeout=5))
        self.assertEqual(Path(self.a.pdf_path), self.dest)
        self.verify_final()

    def test_startup_cleanup_during_overlapping_successes(self):
        first_open = Event()
        release = Event()

        def get(url, *, headers, **kwargs):
            if url == self.a.open_access_pdf_url and "Range" not in headers:
                first_open.set()  # The downloader has opened its private staging file.
                if not release.wait(5):
                    raise TimeoutError("second download stalled")
            return self.get(url, headers=headers, **kwargs)

        self.client.session = SimpleNamespace(get=get)
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.client.download_pdf, self.a)
            try:
                self.assertTrue(first_open.wait(5))
                self.client._cleanup_temp_files()
                self.assertTrue(self.client.download_pdf(self.b))
                self.assertEqual(self.dest.read_bytes(), self.data[self.b.open_access_pdf_url])
            finally:
                release.set()
            self.assertTrue(first.result(timeout=5))
        self.assertEqual(self.dest.read_bytes(), self.data[self.a.open_access_pdf_url])
        self.assertEqual(json.loads(Path(self.client.cache_file).read_text()), {"123": self.a.open_access_pdf_url})
        self.assertEqual(set(self.out.iterdir()), {self.dest, Path(self.client.cache_file), self.out / "pdf_url_cache.json.lock"})

    def test_failed_stream_cannot_replace_successful_peer(self):
        partial = Event()
        release = Event()

        def get(url, *, headers, **kwargs):
            result = self.get(url, headers=headers, **kwargs)
            if url == self.a.open_access_pdf_url and "Range" in headers:
                def chunks(chunk_size):
                    yield b"%PDF-partial"
                    partial.set()
                    if not release.wait(5):
                        raise TimeoutError("second download stalled")
                    raise OSError("stream interrupted")
                result.iter_content = chunks
            return result

        self.client.session = SimpleNamespace(get=get)
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.client.download_pdf, self.a)
            try:
                self.assertTrue(partial.wait(5))
                self.assertEqual(self.dest.read_bytes(), b"%PDF-old")
                self.assertTrue(self.client.download_pdf(self.b))
            finally:
                release.set()
            self.assertFalse(first.result(timeout=5))
        self.assertFalse(self.a.pdf_downloaded)
        self.verify_final()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(sys.argv[1]).resolve() / "pdfdownloader"))
    from robust_pdf_downloader import RobustUnifiedPDFDownloader
    unittest.main(argv=[sys.argv[0]], verbosity=2)
