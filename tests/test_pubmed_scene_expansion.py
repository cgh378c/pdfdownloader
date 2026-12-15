"""Check opt-in PubMed expansion without model or network calls."""

import argparse
import ast
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Optional
import unittest
from unittest.mock import Mock, call


def load_searcher(source):
    tree = ast.parse(source.read_text(), filename=str(source))
    original = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                    and node.name == "RobustUnifiedPDFDownloader")
    wanted = {"search_by_intent", "_add_pubmed_expansion"}
    original.body = [node for node in original.body if isinstance(node, ast.FunctionDef)
                     and node.name in wanted]
    scope = {"logging": logging, "Dict": Dict, "Optional": Optional}
    exec(compile(ast.Module(body=[original], type_ignores=[]), str(source), "exec"), scope)
    return scope[original.name]


def run_cases(searcher_class):
    class PubMedSceneExpansionTest(unittest.TestCase):
        def setUp(self):
            self.searcher = searcher_class()
            self.main_paper = SimpleNamespace(pmid="100")
            self.new_paper = SimpleNamespace(pmid="200")
            self.searcher.query_generator = Mock()
            self.searcher.query_generator.generate_both_queries.return_value = ("main query", "scholar query")
            self.searcher.pubmed_searcher = Mock()
            self.searcher.pubmed_searcher.search.return_value = [self.main_paper]
            self.searcher.semantic_scholar_searcher = Mock()
            self.searcher.semantic_scholar_searcher.search.return_value = []
            self.searcher._rate_limit_wait = Mock()

        def test_default_and_redundant_queries_do_not_expand(self):
            for option in ({}, {"pubmed_expansion_query": "  "}, {"pubmed_expansion_query": " main query "}):
                with self.subTest(option=option):
                    self.searcher.pubmed_searcher.search.reset_mock()
                    result = self.searcher.search_by_intent("intent", max_results=3, **option)
                    self.searcher.pubmed_searcher.search.assert_called_once_with("main query", max_results=3)
                    self.assertNotIn("pubmed_expansion", result)

        def test_expansion_keeps_primary_rank_and_deduplicates(self):
            self.searcher.pubmed_searcher.search.side_effect = [
                [self.main_paper], [self.main_paper, self.new_paper, self.new_paper]
            ]
            result = self.searcher.search_by_intent("intent", max_results=3,
                                                  pubmed_expansion_query=" scene query ")
            self.assertEqual(result["pubmed"], [self.main_paper])
            self.assertEqual(result["pubmed_expansion"], [self.new_paper])
            self.assertEqual(result["pubmed_expansion_query"], "scene query")
            self.assertEqual(self.searcher.pubmed_searcher.search.call_args_list,
                             [call("main query", max_results=3), call("scene query", max_results=3)])
            self.searcher.semantic_scholar_searcher.search.assert_called_once_with("scholar query", max_results=3)
            self.searcher.query_generator.generate_both_queries.assert_called_once_with("intent", None)
            self.assertEqual(self.searcher._rate_limit_wait.call_count, 3)

        def test_expansion_failure_keeps_main_results(self):
            self.searcher.pubmed_searcher.search.side_effect = [[self.main_paper], TimeoutError()]
            with self.assertLogs(level="WARNING"):
                result = self.searcher.search_by_intent("intent", pubmed_expansion_query="scene query")
            self.assertEqual(result["pubmed"], [self.main_paper])
            self.assertEqual(result["pubmed_expansion"], [])
            self.assertEqual(result["pubmed_expansion_error"], "TimeoutError")
            self.assertEqual(result["semantic_scholar_query"], "scholar query")

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PubMedSceneExpansionTest)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="path to the patched robust_pdf_downloader.py")
    raise SystemExit(0 if run_cases(load_searcher(parser.parse_args().source)) else 1)
