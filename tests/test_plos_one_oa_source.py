"""Test PLOS ONE source selection against the patched Python module."""

import argparse
import ast
import re
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit


class PlosOneSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        downloader = next(node for node in tree.body if getattr(node, "name", None) == "RobustUnifiedPDFDownloader")
        method = next(node for node in downloader.body if getattr(node, "name", None) == "_iter_alternative_sources")
        scope = {"Literature": object, "re": re, "urlencode": urlencode}
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), scope)
        cls.sources = staticmethod(scope["_iter_alternative_sources"])

    def test_plos_link_precedes_metadata_lookups_and_preserves_fallback(self):
        fallback = ("doi_direct", "https://doi.org/10.1371/journal.pone.0079166", 0.6)
        downloader = SimpleNamespace(
            _enhanced_alternative_search=Mock(return_value=[fallback]), _pmc_pdf_url=Mock(return_value=None)
        )
        paper = SimpleNamespace(doi=" 10.1371/JOURNAL.PONE.0079166 ")
        candidates = self.sources(downloader, paper)
        source_name, url, _ = next(candidates)
        self.assertEqual(source_name, "plos_one")
        parsed = urlsplit(url)
        self.assertEqual((parsed.scheme, parsed.netloc, parsed.path),
                         ("https", "journals.plos.org", "/plosone/article/file"))
        self.assertEqual(parse_qs(parsed.query), {
            "id": ["10.1371/journal.pone.0079166"], "type": ["printable"],
        })
        downloader._enhanced_alternative_search.assert_not_called()
        downloader._pmc_pdf_url.assert_not_called()
        self.assertEqual(list(candidates), [fallback])
        downloader._enhanced_alternative_search.assert_called_once_with(paper)

    def test_other_or_missing_doi_uses_existing_sources(self):
        fallback = ("europmc", "https://example.org/paper.pdf", 0.8)
        for doi in (None, "10.1371/journal.pbio.3001234", "10.1371/journal.pone.0079166/correction"):
            with self.subTest(doi=doi):
                downloader = SimpleNamespace(
                    _enhanced_alternative_search=Mock(return_value=[fallback]), _pmc_pdf_url=Mock(return_value=None)
                )
                self.assertEqual(list(self.sources(downloader, SimpleNamespace(doi=doi))), [fallback])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    source = parser.parse_args().source
    unittest.main(argv=[sys.argv[0]], verbosity=2)
