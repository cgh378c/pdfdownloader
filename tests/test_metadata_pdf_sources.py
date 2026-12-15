"""Check metadata-source routing, PDF selection and retry policy offline."""

from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


DOI = "10.1002/14651858.CD012418.pub2"
PDF = "https://example.org/review.pdf"


class MetadataPdfSourceTest(unittest.TestCase):
    def test_doaj_string_doi_uses_doi_lookup(self):
        api = object.__new__(DOAJAPI)
        api.search_by_doi = Mock()
        self.assertIs(api.search_article(DOI), api.search_by_doi.return_value)
        api.search_by_doi.assert_called_once_with(DOI)

    def test_doaj_reads_current_fulltext_links_for_the_exact_doi(self):
        api = object.__new__(DOAJAPI)
        api.rate_limiter = Mock()
        api.session = Mock()
        api.api_base = "https://example.org/"
        api.api_key = None

        def record(doi, url):
            return {"bibjson": {"identifier": [{"type": "doi", "id": doi}],
                                "link": [{"type": "fulltext", "url": url}]}}

        response = api.session.get.return_value
        response.status_code = 200
        response.json.return_value = {"results": [
            record(DOI.rsplit(".", 1)[0], "https://example.org/protocol.pdf"),
            record(DOI, PDF),
        ]}
        self.assertEqual(api.search_by_doi(DOI).url, PDF)
        self.assertEqual(api.session.get.call_args.kwargs["timeout"], (3, 8))

    def test_europe_pmc_selects_free_pdf_from_the_exact_open_access_record(self):
        api = object.__new__(EuropePMCAPI)
        api.rate_limiter = Mock()
        api.session = Mock()
        api.api_base = "https://example.org/"
        pdf = {"documentStyle": "pdf", "availabilityCode": "F", "url": PDF}

        def article(doi, links, open_access="Y"):
            return {"doi": doi, "isOpenAccess": open_access, "fullTextUrlList": {"fullTextUrl": links}}

        records = [
            article(DOI.rsplit(".", 1)[0], [pdf]),
            article(DOI, [pdf], open_access="N"),
            article(DOI.lower(), [
                {**pdf, "documentStyle": "html"},
                {**pdf, "availabilityCode": "S"},
                pdf,
            ]),
        ]
        response = api.session.get.return_value
        response.status_code = 200
        response.json.return_value = {"resultList": {"result": records}}
        self.assertEqual(api.search_by_doi(DOI).url, PDF)
        self.assertEqual(api.session.get.call_args.kwargs["timeout"], (3, 8))

    def test_metadata_clients_limit_retries(self):
        for api_class in (DOAJAPI, EuropePMCAPI):
            with self.subTest(api=api_class.__name__), api_class().session as session:
                retry = session.get_adapter("https://example.org").max_retries
                self.assertEqual(retry.total, 1)
                self.assertFalse(retry.is_retry("GET", 429, has_retry_after=True))
                self.assertFalse(retry.respect_retry_after_header)

    def test_source_selection_passes_urls_to_download_layer(self):
        downloader = object.__new__(RobustUnifiedPDFDownloader)
        downloader._rate_limit_wait = Mock()
        downloader._is_valid_pdf_url = Mock(return_value=True)
        downloader._pmc_pdf_url = Mock(return_value=None)
        downloader.doaj_api = SimpleNamespace(search_article=Mock(return_value=SimpleNamespace(url=PDF)))
        downloader.europe_pmc_api = SimpleNamespace(search_article=Mock(return_value=SimpleNamespace(url=PDF)))
        paper = SimpleNamespace(doi=DOI, title="Review", open_access_pdf_url=None)
        for sources in (downloader._enhanced_alternative_search, downloader._get_priority_pdf_sources):
            with self.subTest(method=sources.__name__):
                candidates = dict((name, url) for name, url, _priority in sources(paper))
                self.assertEqual(candidates["doaj"], PDF)
                self.assertEqual(candidates["europmc"], PDF)
        self.assertEqual([call.args for call in downloader._is_valid_pdf_url.call_args_list],
                         [(PDF,)] * 4)


if __name__ == "__main__":
    checkout = Path(sys.argv[1]).resolve()
    classes = runpy.run_path(str(checkout / "alternative_pdf_sources.py"))
    DOAJAPI = classes["DOAJAPI"]
    EuropePMCAPI = classes["EuropePMCAPI"]
    sys.path.insert(0, str(checkout / "pdfdownloader"))
    from robust_pdf_downloader import RobustUnifiedPDFDownloader

    unittest.main(argv=[sys.argv[0]], verbosity=2)
