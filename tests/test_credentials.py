"""Check both entry points with synthetic credentials and local HTTP errors."""

import importlib
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import requests


class CredentialTest(unittest.TestCase):
    def test_anonymous_defaults(self):
        for module in modules:
            with self.subTest(module=module.__name__):
                self.assertFalse(module.AZURE_OPENAI_CONFIG["subscription_key"])
                self.assertFalse(module.SEMANTIC_SCHOLAR_API_KEY)
                self.assertFalse(module.PubMedSearcher().api_key)
                self.assertIsNone(module.LiteratureSearchGenerator().client)

    def test_environment_and_explicit_override(self):
        settings = {"NCBI_API_KEY": "test-ncbi", "SEMANTICSCHOLAR_ACCESS_KEY": "test-scholar",
                    "AZURE_OPENAI_API_KEY": "test-azure", "AZURE_OPENAI_ENDPOINT": "https://example.invalid"}
        for module in modules:
            with self.subTest(module=module.__name__):
                try:
                    with patch.dict(os.environ, settings):
                        importlib.reload(module)
                        self.assertEqual(module.PubMedSearcher().api_key, "test-ncbi")
                        self.assertEqual(module.PubMedSearcher(api_key="override").api_key, "override")
                        self.assertEqual(module.SemanticScholarSearcher().session.headers["x-api-key"],
                                         "test-scholar")
                        self.assertEqual(module.AZURE_OPENAI_CONFIG["subscription_key"], "test-azure")
                        self.assertEqual(module.AZURE_OPENAI_CONFIG["endpoint"], "https://example.invalid")
                finally:
                    importlib.reload(module)

    def test_pubmed_errors_do_not_log_query_key(self):
        for module in modules:
            with self.subTest(module=module.__name__):
                searcher = module.PubMedSearcher(api_key="test-ncbi")
                error = requests.HTTPError("https://example.invalid/?api_key=test-ncbi")
                with patch.object(searcher.session, "get", side_effect=error), self.assertLogs(level="ERROR") as logs:
                    self.assertIsNone(searcher.search_by_pmid("123"))
                self.assertNotIn("test-ncbi", " ".join(logs.output))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
    modules = [importlib.import_module(name) for name in ("pdfdownloaderbase", "pdfdownloader.pdfdownloaderbase")]
    unittest.main(argv=[sys.argv[0]], verbosity=2)
