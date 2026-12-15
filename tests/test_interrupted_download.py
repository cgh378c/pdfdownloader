"""Exercise interrupted HTTP bodies through requests' real streaming decoder."""

from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from requests import Response
from urllib3.response import HTTPResponse


BLOCK = 64 * 1024
PREFIX = b"%PDF-1.7\n".ljust(BLOCK, b"a")
BODY = PREFIX + b"b" * BLOCK + b"c" * BLOCK
URL = "https://example.org/paper.pdf"


def reply(status, data=b"", length=None, **headers):
    result = Response()
    result.status_code = status
    result.headers.update({"Content-Type": "application/pdf",
                           "Content-Length": str(len(data) if length is None else length)})
    result.headers.update(headers)
    result.raw = HTTPResponse(body=BytesIO(data), headers=result.headers,
                              preload_content=False, enforce_content_length=True)
    return result


def partial(start, end, data):
    return reply(206, data, end - start + 1, ETag='"v1"',
                 **{"Content-Range": f"bytes {start}-{end}/{len(BODY)}"})


class InterruptedDownloadTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)
        self.dest = self.out / "Review_123.pdf"
        self.paper = SimpleNamespace(title="Review", pmid="123", pdf_downloaded=False)
        self.client = object.__new__(RobustUnifiedPDFDownloader)
        self.client.download_dir = directory.name
        self.client.config = {"retry_delay": 0}
        self.client._get_site_specific_config = Mock(return_value={"max_retries": 1, "timeout": 20})
        self.client._refresh_session_if_needed = Mock()
        self.client._rate_limit_wait = Mock()
        self.client._get_adaptive_timeout = Mock(return_value=20)
        self.client.network_monitor = Mock()
        self.client.cache_file = str(self.out / "pdf_url_cache.json")
        self.client._url_cache = {}
        self.client._save_cache = Mock()
        self.requests = []

    def download(self, replies):
        responses = iter(replies)

        def get(url, *, headers, **kwargs):
            self.requests.append(dict(headers))
            return next(responses)

        self.client.session = SimpleNamespace(get=get)
        return self.client._download_direct_pdf(URL, self.paper)

    def assert_offsets(self, *offsets):
        ranges = [headers.get("Range") for headers in self.requests]
        self.assertEqual(ranges, [None] + [f"bytes={n}-{n + 1024 * 1024 - 1}" for n in offsets])

    def test_interrupted_range_retries_only_the_incomplete_range(self):
        self.assertTrue(self.download([
            reply(200), partial(0, BLOCK - 1, PREFIX),
            partial(BLOCK, len(BODY) - 1, b"x" * BLOCK),
            partial(BLOCK, len(BODY) - 1, BODY[BLOCK:]),
        ]))
        self.assert_offsets(0, BLOCK, BLOCK)
        self.assertEqual(self.requests[-1]["If-Range"], '"v1"')
        self.assertEqual(self.dest.read_bytes(), BODY)

    def test_interrupted_large_probe_discards_unverified_prefix(self):
        self.assertTrue(self.download([
            reply(200, b"%PDF-old".ljust(BLOCK, b"x"), 6 * 1024 * 1024),
            partial(0, len(BODY) - 1, BODY),
        ]))
        self.assert_offsets(0)
        self.assertEqual(self.dest.read_bytes(), BODY)

    def test_interrupted_full_replacement_restarts_without_old_validator(self):
        self.assertTrue(self.download([
            reply(200), partial(0, BLOCK - 1, PREFIX),
            reply(200, b"%PDF-new".ljust(BLOCK, b"x"), len(BODY)),
            reply(200, BODY),
        ]))
        self.assert_offsets(0, BLOCK, 0)
        self.assertNotIn("If-Range", self.requests[-1])
        self.assertEqual(self.dest.read_bytes(), BODY)

    def test_repeated_interruption_preserves_existing_file(self):
        self.dest.write_bytes(b"%PDF-existing")
        failures = [partial(0, len(BODY) - 1, PREFIX) for _ in range(5)]
        self.assertFalse(self.download([reply(200), *failures]))
        self.assert_offsets(*([0] * 5))
        self.assertFalse(self.paper.pdf_downloaded)
        self.client._save_cache.assert_not_called()
        self.assertEqual(list(self.out.iterdir()), [self.dest])
        self.assertEqual(self.dest.read_bytes(), b"%PDF-existing")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(sys.argv[1]).resolve() / "pdfdownloader"))
    from robust_pdf_downloader import RobustUnifiedPDFDownloader

    unittest.main(argv=[sys.argv[0]], verbosity=2)
