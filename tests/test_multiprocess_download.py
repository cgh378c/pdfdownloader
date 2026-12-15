"""Exercise the public downloader in independent interpreters sharing one directory."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from test_interrupted_download import reply


def wait_for(path):
    deadline = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(str(path))
        time.sleep(0.01)


def worker(checkout, root, name, pmid, mode):
    sys.path.insert(0, str(checkout / "pdfdownloader"))
    from robust_pdf_downloader import RobustUnifiedPDFDownloader

    out = root / "pdfs"
    client = object.__new__(RobustUnifiedPDFDownloader)
    client.download_dir = str(out)
    client.config = {"retry_delay": 0}
    client.cache_file = str(out / "pdf_url_cache.json")
    client._url_cache = {}
    client._load_cache()
    client.success_tracker = None
    client._rate_limit_wait = client._refresh_session_if_needed = Mock()
    client.classify_oa_status = client.update_download_stat = Mock()
    client.network_monitor = Mock()
    client._iter_alternative_sources = Mock(return_value=[])
    client._get_adaptive_timeout = Mock(return_value=15)
    client._get_site_specific_config = Mock(return_value={"max_retries": 1, "timeout": 15})
    url = f"https://example.org/{name}"
    body = f"%PDF-{name}".encode() * 10000

    def get(url, *, headers, **kwargs):
        response = reply(200, body) if "Range" in headers else reply(200)
        if mode == "exit-stream" and "Range" in headers:
            def chunks(chunk_size):
                yield body[:65536]
                os._exit(27)
            response.iter_content = chunks
        return response

    client.session = SimpleNamespace(get=get)
    replace = os.replace

    def controlled_replace(src, dst):
        if str(dst).endswith(".pdf"):
            replace(src, dst)
            if mode == "hold-published":
                (root / "published").touch()
                wait_for(root / "release")
            elif mode == "exit-published":
                os._exit(28)
        else:
            replace(src, dst)

    os.replace = controlled_replace
    publish = client._publish_pdf

    def mark_publish(*args):
        (root / (name + ".publishing")).touch()
        return publish(*args)

    client._publish_pdf = mark_publish
    (root / (name + ".ready")).touch()
    wait_for(root / ("start-" + name))
    paper = SimpleNamespace(pmid=pmid, title="Review", is_open_access=True, open_access_pdf_url=url)
    return 0 if client.download_pdf(paper) else 1


class MultiprocessDownloadTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "pdfs"
        self.out.mkdir()
        self.cache = self.out / "pdf_url_cache.json"
        self.cache.write_text(json.dumps({"existing": "saved"}))

    def launch(self, name, pmid="123", mode="normal"):
        process = subprocess.Popen([sys.executable, "-B", __file__, "--worker", str(checkout),
                                    str(self.root), name, pmid, mode], cwd=self.root)
        def stop():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        self.addCleanup(stop)
        wait_for(self.root / (name + ".ready"))
        return process

    def start(self, name):
        (self.root / ("start-" + name)).touch()

    def check_saved(self, name, pmid="123"):
        self.assertEqual((self.out / f"Review_{pmid}.pdf").read_bytes(), f"%PDF-{name}".encode() * 10000)
        self.assertEqual(json.loads(self.cache.read_text())[pmid], f"https://example.org/{name}")

    def test_same_path_cache_matches_last_writer(self):
        a = self.launch("a", mode="hold-published")
        b = self.launch("b")
        self.start("a")
        wait_for(self.root / "published")
        self.start("b")
        wait_for(self.root / "b.publishing")
        try:
            b.wait(timeout=0.4)  # An unprotected writer can finish inside A's critical section.
        except subprocess.TimeoutExpired:
            pass
        (self.root / "release").touch()
        self.assertEqual(a.wait(timeout=10), 0)
        self.assertEqual(b.wait(timeout=10), 0)
        self.check_saved("b")

    def test_different_papers_preserve_both_cache_entries(self):
        a = self.launch("a")
        b = self.launch("b", "456")
        self.start("a")
        self.assertEqual(a.wait(timeout=10), 0)
        self.start("b")
        self.assertEqual(b.wait(timeout=10), 0)
        self.check_saved("a")
        self.check_saved("b", "456")
        self.assertEqual(json.loads(self.cache.read_text())["existing"], "saved")

    def test_abrupt_exit_during_stream_keeps_peer_pdf(self):
        a = self.launch("a", mode="hold-published")
        b = self.launch("b", mode="exit-stream")
        self.start("a")
        wait_for(self.root / "published")
        self.start("b")
        self.assertEqual(b.wait(timeout=10), 27)
        (self.root / "release").touch()
        self.assertEqual(a.wait(timeout=10), 0)
        self.check_saved("a")

    def test_exit_after_rename_does_not_leave_wrong_source_or_block_peer(self):
        self.cache.write_text(json.dumps({"123": "previous", "existing": "saved"}))
        a = self.launch("a", mode="exit-published")
        b = self.launch("b")
        self.start("a")
        self.assertEqual(a.wait(timeout=10), 28)
        self.assertEqual((self.out / "Review_123.pdf").read_bytes(), b"%PDF-a" * 10000)
        self.assertNotIn("123", json.loads(self.cache.read_text()))
        self.start("b")
        self.assertEqual(b.wait(timeout=10), 0)
        self.check_saved("b")


if __name__ == "__main__":
    if sys.argv[1] == "--worker":
        raise SystemExit(worker(Path(sys.argv[2]), Path(sys.argv[3]), *sys.argv[4:]))
    checkout = Path(sys.argv[1]).resolve()
    unittest.main(argv=[sys.argv[0]], verbosity=2)
