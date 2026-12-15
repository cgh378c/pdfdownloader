"""Check exact DOI matching in the ACU and Griffith DSpace catalogs."""

import ast
import io
import json
import logging
import os
from pathlib import Path
import re
from shutil import copyfileobj
from tempfile import NamedTemporaryFile, TemporaryDirectory
import sys
from types import SimpleNamespace
from typing import Optional
import unittest
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request


DOI = "10.1002/14651858.cd012418.pub2"


def hit(doi, uuid):
    return {"_embedded": {"indexableObject": {
        "uuid": uuid, "metadata": {"dc.identifier.doi": [{"value": doi}]}
    }}}


class DSpacePdfSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        downloader = next(node for node in tree.body
                          if getattr(node, "name", "") == "RobustUnifiedPDFDownloader")
        names = {"_iter_alternative_sources", "_dspace_pdf_sources", "_download_acu_pdf", "_acu_article_pdf"}
        methods = [node for node in downloader.body if getattr(node, "name", "") in names]
        cls.urlopen = Mock()
        scope = {
            "Literature": object, "re": re, "logging": logging, "json": json,
            "urlencode": urlencode, "Request": Request, "urlopen": cls.urlopen,
            "HTTPError": HTTPError, "Optional": Optional,
            "os": os, "NamedTemporaryFile": NamedTemporaryFile, "copyfileobj": copyfileobj,
        }
        exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), "exec"), scope)
        cls.candidates = staticmethod(scope["_iter_alternative_sources"])
        cls.lookup = staticmethod(scope["_dspace_pdf_sources"])
        cls.acu_article_pdf = staticmethod(scope["_acu_article_pdf"])
        cls.download = staticmethod(scope["_download_acu_pdf"])

    def setUp(self):
        self.response = MagicMock()
        self.response.__enter__.return_value = self.response
        self.urlopen.reset_mock()
        self.urlopen.return_value = self.response
        self.fallback = ("other", "https://example.org/fallback.pdf", 0.5)
        self.downloader = SimpleNamespace(
            _rate_limit_wait=Mock(),
            _pmc_pdf_url=Mock(return_value=None),
            _enhanced_alternative_search=Mock(return_value=[self.fallback]),
        )
        self.downloader._acu_article_pdf = self.acu_article_pdf
        self.downloader._publish_pdf = lambda temp, dest, url, paper: os.replace(temp, dest)
        self.downloader._dspace_pdf_sources = lambda *args, **kwargs: self.lookup(self.downloader, *args, **kwargs)

    @staticmethod
    def listing(*hits):
        return {"_embedded": {"searchResult": {"_embedded": {"objects": list(hits)}}}}

    def test_selects_exact_version_and_original_pdf(self):
        bundles = {"_embedded": {"bundles": [
            {"name": "THUMBNAIL", "uuid": "thumbnail"},
            {"name": "ORIGINAL", "uuid": "original"},
        ]}}
        files = {"_embedded": {"bitstreams": [
            {"name": "review.PDF", "uuid": "review-pdf"},
            {"name": "info.txt", "uuid": "info"},
        ]}}
        documents = [
            self.listing(hit(DOI.rsplit(".", 1)[0], "protocol")),
            self.listing(hit(DOI.upper(), "review")), bundles, files,
        ]
        self.response.read.side_effect = [json.dumps(doc) for doc in documents]
        sources = list(self.candidates(self.downloader, SimpleNamespace(doi=DOI)))
        self.assertEqual(sources, [
            ("griffith", "https://research-repository.griffith.edu.au/server/api/core/"
             "bitstreams/review-pdf/content", 0.8),
            self.fallback,
        ])
        paths = [call.args[0].full_url.split("/api/", 1)[1].split("?")[0]
                 for call in self.urlopen.call_args_list]
        self.assertEqual(paths, ["discover/search/objects", "discover/search/objects",
                                 "core/items/review/bundles",
                                 "core/bundles/original/bitstreams"])

    def test_missing_exact_version_continues_to_other_sources(self):
        self.response.read.return_value = json.dumps(self.listing(hit(DOI.rsplit(".", 1)[0], "protocol")))
        self.assertEqual(list(self.candidates(self.downloader, SimpleNamespace(doi=DOI))),
                         [self.fallback])
        self.assertEqual(self.urlopen.call_count, 2)

    def test_acu_yields_both_exact_review_pdfs_before_contacting_griffith(self):
        documents = [
            self.listing(hit(DOI.upper(), "review")),
            {"_embedded": {"bundles": [{"name": "ORIGINAL", "uuid": "original"}]}},
            {"_embedded": {"bitstreams": [
                {"name": "supplement.pdf", "uuid": "appendix"},
                {"name": "restricted.pdf", "uuid": "restricted",
                 "metadata": {"dc.type": [{"value": "version of record"}]}},
                {"name": "open.pdf", "uuid": "open",
                 "metadata": {"dc.description": [{"value": "accepted manuscript"}]}},
            ]}},
        ]
        self.response.read.side_effect = [json.dumps(doc) for doc in documents]
        candidates = self.candidates(self.downloader, SimpleNamespace(doi=DOI))
        base = "https://acuresearchbank.acu.edu.au/server/api/core/bitstreams"
        self.assertEqual(next(candidates), ("acu", f"{base}/restricted/content", 0.8))
        self.assertEqual(next(candidates), ("acu", f"{base}/open/content", 0.8))
        self.assertEqual(self.urlopen.call_count, 3)

    def test_ambiguous_acu_files_continue_to_next_source(self):
        documents = [
            self.listing(hit(DOI, "review")),
            {"_embedded": {"bundles": [{"name": "ORIGINAL", "uuid": "original"}]}},
            {"_embedded": {"bitstreams": [{"name": "scan.pdf", "uuid": "scan"},
                                          {"name": "copy.pdf", "uuid": "copy"}]}},
            self.listing(),
        ]
        self.response.read.side_effect = [json.dumps(doc) for doc in documents]
        self.assertEqual(list(self.candidates(self.downloader, SimpleNamespace(doi=DOI))), [self.fallback])

    def test_acu_recognizes_title_in_deposited_manuscript_name(self):
        item = {"metadata": {"dc.title": [{"value": "Interventions for improving medical students’ interpersonal communication"}]}}
        name = "AM_Lonsdale_2021_Interventions_for_improving_medical_students_interpersonal.pdf"
        self.assertTrue(self.acu_article_pdf({"name": name}, item))
        self.assertFalse(self.acu_article_pdf({"name": "supplement_" + name}, item))

    def test_acu_publishes_only_a_complete_pdf(self):
        pdf = b"%PDF-1.6\nexample"
        for body, length, expected in (
            (pdf, len(pdf), True),
            (pdf, len(pdf) + 1, None),
            (b"<html>denied</html>", 19, None),
        ):
            with self.subTest(expected=expected, length=length), TemporaryDirectory() as directory:
                stream = io.BytesIO(body)
                stream.headers = {"Content-Length": str(length)}
                self.urlopen.return_value = stream
                dest = Path(directory) / "review.pdf"
                self.assertIs(self.download(self.downloader, "https://example.org/review.pdf",
                                            str(dest), SimpleNamespace(pmid="123")), expected)
                self.assertEqual(list(Path(directory).iterdir()), [dest] if expected else [])
                if expected:
                    self.assertEqual(dest.read_bytes(), pdf)


if __name__ == "__main__":
    source = Path(sys.argv[1])
    unittest.main(argv=[sys.argv[0]], verbosity=2)
