"""Verify PDF download results and the PMC reading link without network access."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


PMID = "33559127"
PMC_URL = "https://pmc.ncbi.nlm.nih.gov/articles/PMC8094582/"


class DownloadPmcUrlTest(unittest.TestCase):
    def setUp(self):
        self.paper = SimpleNamespace(pmcid="PMC8094582", pdf_path=None)
        self.api = object.__new__(PDFDownloaderAPI)
        self.api.downloader = SimpleNamespace(
            search_by_id=Mock(return_value=self.paper),
            download_pdf=Mock(return_value=False),
        )

    def test_failure_keeps_pmc_reading_link(self):
        result = self.api.download_by_pmid(PMID)
        self.assertFalse(result.success)
        self.assertEqual(result.status, "failed")
        self.assertIsNone(result.file_path)
        self.assertEqual(result.to_dict()["pmc_url"], PMC_URL)
        self.api.downloader.search_by_id.assert_called_once_with(PMID, "pmid")
        self.api.downloader.download_pdf.assert_called_once_with(self.paper)

    def test_missing_or_malformed_pmcid_has_no_reading_link(self):
        for pmcid in (None, "PMC8094582/another"):
            with self.subTest(pmcid=pmcid):
                self.paper.pmcid = pmcid
                self.assertIsNone(self.api.download_by_pmid(PMID).pmc_url)

    def test_success_uses_path_written_for_the_selected_paper(self):
        with TemporaryDirectory() as output:
            pdf = Path(output) / "review.pdf"
            pdf.write_bytes(b"%PDF-1.6\n")
            self.paper.pdf_path = str(pdf)
            self.api.downloader.download_pdf.return_value = True
            result = self.api.download_by_doi("10.1002/14651858.CD012418.pub2")
            self.assertTrue(result.success)
            self.assertEqual(result.file_path, str(pdf))
            self.assertEqual(result.file_size, pdf.stat().st_size)
            self.assertEqual(result.pmc_url, PMC_URL)

    def test_download_success_without_a_saved_file_is_failure(self):
        self.api.downloader.download_pdf.return_value = True
        result = self.api.download_by_pmid(PMID)
        self.assertFalse(result.success)
        self.assertEqual(result.pmc_url, PMC_URL)


if __name__ == "__main__":
    checkout = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(checkout / "pdfdownloader"))
    from pdf_api import PDFDownloaderAPI

    unittest.main(argv=[sys.argv[0]], verbosity=2)
