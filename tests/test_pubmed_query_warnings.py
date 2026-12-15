"""Replay the two recorded PubMed responses without network calls."""

import argparse
import ast
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import List
import unittest
from unittest.mock import Mock, patch


def load_search_method(source):
    tree = ast.parse(source.read_text(), filename=str(source))
    searcher = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                    and node.name == "PubMedSearcher")
    search_method = next(node for node in searcher.body if isinstance(node, ast.FunctionDef)
                         and node.name == "_search_pmids")
    scope = {"logging": logging, "List": List}
    exec(compile(ast.Module(body=[search_method], type_ignores=[]), str(source), "exec"), scope)
    return scope[search_method.name]


def run_cases(search_pmids, baseline):
    class PubMedWarningTest(unittest.TestCase):
        def setUp(self):
            self.searcher = SimpleNamespace(
                api_key=None, base_url="https://example.invalid/", _make_request=Mock()
            )

        def search(self, query, response):
            self.searcher._make_request.return_value = {"esearchresult": response}
            pmids = search_pmids(self.searcher, query, baseline["retmax"], sort=baseline["sort"])
            self.searcher._make_request.assert_called_once()
            self.assertEqual(self.searcher._make_request.call_args.kwargs["params"]["term"], query)
            self.assertEqual(pmids, response["idlist"])

        def test_logs_unmatched_phrase_and_keeps_results(self):
            response = baseline["original_esearch_result"]
            with self.assertLogs(level="WARNING") as captured:
                self.search(baseline["query"], response)
            self.assertEqual(len(captured.records), 1)
            self.assertIn(response["warninglist"]["quotedphrasesnotfound"][0], captured.output[0])

        def test_adjusted_query_keeps_results_without_warning(self):
            query = baseline["query"].replace(baseline["removed_clause"], "", 1)
            with patch.object(logging, "warning") as warning:
                self.search(query, baseline["adjusted_esearch_result"])
            warning.assert_not_called()

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PubMedWarningTest)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="path to the patched pdfdownloaderbase.py")
    baseline_path = Path(__file__).with_name("pubmed-mesh-baseline.json")
    raise SystemExit(0 if run_cases(load_search_method(parser.parse_args().source),
                                    json.loads(baseline_path.read_text())) else 1)
