"""Verify that a rejected PDF source stops only that candidate."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock


DENIED_URL = "https://example.org/denied.pdf"
FALLBACK_URL = "https://example.org/fallback.pdf"
PDF_BYTES = b"%PDF-1.6\nexample\n"


def response(status, mime="application/pdf", body=b""):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status_code = status
    result.headers = {"content-type": mime, "content-length": str(len(body))}
    result.iter_content.return_value = [body]
    return result


class PdfSourceRejectionTest(unittest.TestCase):
    def setUp(self):
        output = TemporaryDirectory()
        self.addCleanup(output.cleanup)
        self.output = Path(output.name)
        self.downloader = object.__new__(RobustUnifiedPDFDownloader)
        self.downloader.download_dir = output.name
        self.downloader.config = {"retry_delay": 0}
        self.downloader.session = SimpleNamespace(get=Mock())
        self.downloader.network_monitor = Mock()
        self.downloader._get_adaptive_timeout = Mock(return_value=30)
        self.downloader._rate_limit_wait = Mock()
        self.downloader._refresh_session_if_needed = Mock()
        self.downloader._iter_alternative_sources = Mock(return_value=[
            ("test_denied", DENIED_URL, 1), ("test_fallback", FALLBACK_URL, 0.5)
        ])
        self.downloader.cache_file = str(self.output / "pdf_url_cache.json")
        self.downloader._url_cache = {}
        self.downloader._save_cache = Mock()
        self.downloader.success_tracker = None
        self.paper = SimpleNamespace(
            title="Review", pmid="33559127", doi="", journal="Test", pdf_downloaded=False
        )

    def test_terminal_probe_responses_make_only_one_request(self):
        for status in (401, 403, 404, 410, 200):
            with self.subTest(status=status):
                probe = response(status, "text/html")
                self.downloader.session.get.reset_mock()
                self.downloader.session.get.return_value = probe
                self.assertFalse(self.downloader._download_direct_pdf(DENIED_URL, self.paper))
                self.downloader.session.get.assert_called_once()
                probe.__exit__.assert_called_once()
                self.assertEqual(list(self.output.iterdir()), [])

    def test_bad_range_response_removes_temporary_file_and_stops_retrying(self):
        for status in (403, 200):
            with self.subTest(status=status):
                denied = response(status, "text/html")
                self.downloader.session.get.reset_mock()
                self.downloader.session.get.side_effect = [response(200), denied]
                self.assertFalse(self.downloader._download_direct_pdf(DENIED_URL, self.paper))
                self.assertEqual(self.downloader.session.get.call_count, 2)
                denied.close.assert_called_once()
                self.assertEqual(list(self.output.iterdir()), [])

    def test_simple_get_after_range_405_stops_on_403(self):
        denied = response(403)
        self.downloader.session.get.side_effect = [response(200), response(405), denied]
        self.assertFalse(self.downloader._download_direct_pdf(DENIED_URL, self.paper))
        self.assertEqual(self.downloader.session.get.call_count, 3)
        denied.__exit__.assert_called_once()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_bad_download_preserves_existing_pdf(self):
        destination = self.output / "Review_33559127.pdf"
        large_probe = response(200)
        large_probe.headers["content-length"] = str(6 * 1024 * 1024)
        large_probe.iter_content.return_value = [PDF_BYTES]
        for label, replies in (
            ("large truncated body", [large_probe]),
            ("HTML labelled as PDF", [response(200), response(200, body=b"<html>login</html>")]),
            ("empty fallback body", [response(200), response(405), response(200)]),
        ):
            with self.subTest(label=label):
                destination.write_bytes(PDF_BYTES)
                self.downloader.session.get.side_effect = replies
                result = self.downloader._download_with_chunking(
                    DENIED_URL, str(destination), self.paper, 30, 0, 1, 0
                )
                self.assertFalse(result)
                self.assertFalse(self.paper.pdf_downloaded)
                self.assertEqual(destination.read_bytes(), PDF_BYTES)
                self.assertEqual(list(self.output.iterdir()), [destination])

    def test_full_response_after_partial_replaces_prefix(self):
        prefix = response(206, body=PDF_BYTES[:5])
        prefix.headers["content-range"] = f"bytes 0-4/{len(PDF_BYTES)}"
        self.downloader.session.get.side_effect = [
            response(200, body=PDF_BYTES), prefix, response(200, body=PDF_BYTES),
        ]
        self.assertTrue(self.downloader._download_direct_pdf(FALLBACK_URL, self.paper))
        self.assertEqual(Path(self.paper.pdf_path).read_bytes(), PDF_BYTES)

    def test_range_total_without_probe_length(self):
        first = response(206, body=PDF_BYTES[:5])
        second = response(206, body=PDF_BYTES[5:])
        size = len(PDF_BYTES)
        first.headers["content-range"] = f"bytes 0-4/{size}"
        second.headers["content-range"] = f"bytes 5-{size - 1}/{size}"
        first.headers["etag"] = second.headers["etag"] = '"stable"'
        self.downloader.session.get.side_effect = [response(200), first, second]
        self.assertTrue(self.downloader._download_direct_pdf(FALLBACK_URL, self.paper))
        self.assertEqual(Path(self.paper.pdf_path).read_bytes(), PDF_BYTES)

    def test_unvalidated_partial_is_discarded_before_fetching_new_version(self):
        for tag in (None, 'W/"v1"'):
            with self.subTest(tag=tag):
                old = b"%PDF-old.AA"
                new = b"%PDF-new.BB"
                prefix = response(206, body=old[:-2])
                prefix.headers["content-range"] = f"bytes 0-{len(old)-3}/{len(old)}"
                prefix.headers["last-modified"] = "Mon, 01 Jan 2024 00:00:00 GMT"
                if tag:
                    prefix.headers["etag"] = tag
                def serve(url, *, headers, **kwargs):
                    if "Range" not in headers:
                        return response(200, body=new)
                    if headers["Range"].startswith("bytes=0-"):
                        return prefix
                    tail = response(206, body=new[-2:])
                    tail.headers["content-range"] = f"bytes {len(new)-2}-{len(new)-1}/{len(new)}"
                    return tail
                self.downloader.session.get.side_effect = serve
                self.assertTrue(self.downloader._download_direct_pdf(FALLBACK_URL, self.paper))
                self.assertEqual(Path(self.paper.pdf_path).read_bytes(), new)
                self.assertNotIn("Range", self.downloader.session.get.call_args.kwargs["headers"])

    def test_wrong_range_offset_leaves_no_file(self):
        wrong = response(206, body=PDF_BYTES[:5])
        wrong.headers["content-range"] = "bytes 1-5/20"
        self.downloader.session.get.side_effect = [response(200), wrong]
        dest = self.output / "review.pdf"
        self.assertFalse(self.downloader._download_with_chunking(
            DENIED_URL, str(dest), self.paper, 30, 0, 1, 0
        ))
        self.assertEqual(list(self.output.iterdir()), [])

    def test_encoded_length_counts_compressed_bytes(self):
        decoded = response(200, body=PDF_BYTES)
        decoded.headers.update({"content-encoding": "gzip", "content-length": "40"})
        self.downloader.session.get.side_effect = [response(200), decoded]
        self.assertTrue(self.downloader._download_direct_pdf(FALLBACK_URL, self.paper))
        self.assertEqual(Path(self.paper.pdf_path).read_bytes(), PDF_BYTES)

    def test_rejection_still_tries_the_next_pdf_source(self):
        self.downloader.session.get.side_effect = [
            response(403), response(200, body=PDF_BYTES), response(200, body=PDF_BYTES),
        ]
        self.assertTrue(self.downloader._try_alternative_sources(self.paper))
        self.assertEqual([call.args[0] for call in self.downloader.session.get.call_args_list],
                         [DENIED_URL, FALLBACK_URL, FALLBACK_URL])
        self.assertEqual(self.paper.pdf_url, FALLBACK_URL)
        self.assertEqual(Path(self.paper.pdf_path).read_bytes(), PDF_BYTES)


if __name__ == "__main__":
    checkout = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(checkout / "pdfdownloader"))
    from robust_pdf_downloader import RobustUnifiedPDFDownloader

    unittest.main(argv=[sys.argv[0]], verbosity=2)
