"""Check backend selection in fresh Python interpreters without issuing requests."""

from pathlib import Path
import subprocess
import sys
import unittest


class PackageImportTest(unittest.TestCase):
    def test_both_import_orders_and_entry_points(self):
        for legacy_first in (True, False):
            for flat_api in (True, False):
                with self.subTest(legacy_first=legacy_first, flat_api=flat_api):
                    lines = []
                    if legacy_first:
                        lines.append("import robust_pdf_downloader, pdfdownloaderbase")
                    if flat_api:
                        lines += ["import sys", "sys.path.insert(0, 'pdfdownloader')", "import pdf_api as api"]
                    else:
                        lines.append("from pdfdownloader import pdf_api as api")
                    if not legacy_first:
                        lines += ["import sys", "sys.path.insert(0, '.')",
                                  "import robust_pdf_downloader, pdfdownloaderbase"]
                    lines += [
                        "from pathlib import Path",
                        "assert Path(robust_pdf_downloader.__file__).resolve().parent == Path.cwd()",
                        "from pdfdownloader import robust_pdf_downloader as backend, pdfdownloaderbase as base",
                        "assert api.RobustUnifiedPDFDownloader is backend.RobustUnifiedPDFDownloader",
                        "assert api.Literature is base.Literature",
                        "assert backend.RateLimiter is base.RateLimiter",
                        "client = object.__new__(api.RobustUnifiedPDFDownloader)",
                        "client.config = {}",
                        "client._init_search_components()",
                        "assert type(client.pubmed_searcher) is base.PubMedSearcher",
                    ]
                    subprocess.run([sys.executable, "-B", "-c", "\n".join(lines)], cwd=checkout, check=True)


if __name__ == "__main__":
    checkout = Path(sys.argv[1]).resolve()
    unittest.main(argv=[sys.argv[0]], verbosity=2)
