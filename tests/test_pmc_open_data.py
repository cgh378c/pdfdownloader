"""Exercise the PMC open-data lookup without sending network requests."""

import ast
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Optional
import unittest
from unittest.mock import MagicMock, Mock
import xml.etree.ElementTree as ET


class PmcOpenDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        downloader = next(node for node in tree.body if getattr(node, "name", "") == "RobustUnifiedPDFDownloader")
        method = next(node for node in downloader.body if getattr(node, "name", "") == "_pmc_pdf_url")
        scope = {"Literature": object, "Optional": Optional, "ET": ET, "re": re}
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), scope)
        cls.lookup = staticmethod(scope["_pmc_pdf_url"])

    def setUp(self):
        self.response = MagicMock()
        self.response.__enter__.return_value = self.response
        self.downloader = SimpleNamespace(
            session=SimpleNamespace(get=Mock(return_value=self.response)), _rate_limit_wait=Mock()
        )

    def test_pmid_without_pmcid_does_not_trigger_a_lookup(self):
        self.assertIsNone(self.lookup(self.downloader, SimpleNamespace(pmid="33559127")))
        self.downloader.session.get.assert_not_called()

    def test_ignores_non_pdf_objects_and_selects_latest_numeric_version(self):
        self.response.content = b"""<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
          <Contents><Key>PMC8862366.2/PMC8862366.2.pdf</Key></Contents>
          <Contents><Key>PMC8862366.10/PMC8862366.10.pdf</Key></Contents>
          <Contents><Key>PMC8862366.11/PMC8862366.11.xml</Key></Contents>
          <Contents><Key>PMC8862366.12/PMC8862366.12-supplement.pdf</Key></Contents>
        </ListBucketResult>"""
        paper = SimpleNamespace(pmid="35193554", pmcid="PMC8862366")
        self.assertEqual(self.lookup(self.downloader, paper),
                         "https://pmc-oa-opendata.s3.amazonaws.com/PMC8862366.10/PMC8862366.10.pdf")
        self.assertEqual(self.downloader.session.get.call_args.kwargs["params"]["prefix"], "PMC8862366.")

    def test_empty_catalog_returns_no_candidate(self):
        self.response.content = b"<ListBucketResult/>"
        self.assertIsNone(self.lookup(self.downloader, SimpleNamespace(pmcid="PMC8094582")))

    def test_latest_pdf_can_be_on_a_later_catalog_page(self):
        requested_tokens = []

        def listing(url, *, params, timeout):
            token = params.get("continuation-token")
            requested_tokens.append(token)
            if token is None:
                version, continuation = 2, "<NextContinuationToken>next</NextContinuationToken>"
            elif token == "next" and len(requested_tokens) == 2:
                version, continuation = 10, ""
            else:
                self.fail(f"Unexpected page request: {requested_tokens}")
            key = f"PMC8862366.{version}/PMC8862366.{version}.pdf"
            self.response.content = (
                f"<ListBucketResult><Contents><Key>{key}</Key></Contents>"
                f"{continuation}</ListBucketResult>"
            ).encode()
            return self.response

        self.downloader.session.get.side_effect = listing
        url = self.lookup(self.downloader, SimpleNamespace(pmcid="PMC8862366"))
        self.assertEqual(requested_tokens, [None, "next"])
        self.assertEqual(url, "https://pmc-oa-opendata.s3.amazonaws.com/PMC8862366.10/PMC8862366.10.pdf")


if __name__ == "__main__":
    source = Path(sys.argv[1])
    unittest.main(argv=[sys.argv[0]], verbosity=2)
