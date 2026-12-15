"""Run the query cleanup regression cases without the downloader's dependencies."""

import argparse
import ast
from pathlib import Path
import re
import unittest


def load_cleaner(source):
    tree = ast.parse(source.read_text(), filename=str(source))
    generator = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                     and node.name == "LiteratureSearchGenerator")
    cleaner = next(node for node in generator.body if isinstance(node, ast.FunctionDef)
                   and node.name == "_clean_semantic_scholar_query")
    scope = {"re": re}
    exec(compile(ast.Module(body=[cleaner], type_ignores=[]), str(source), "exec"), scope)
    return scope[cleaner.name]


def run_cases(clean):
    class SemanticScholarCleanupTest(unittest.TestCase):
        def test_preserves_four_search_concepts(self):
            raw = ('"spaced repetition" AND "long-term retention" '
                   'AND "medical education" AND "systematic review"')
            self.assertEqual(clean(None, raw),
                             "spaced repetition long term retention medical education systematic review")

        def test_keeps_terms_in_an_already_concise_query(self):
            self.assertEqual(clean(None, 'PostgreSQL "query optimization" benchmark analytical workloads'),
                             "PostgreSQL query optimization benchmark analytical workloads")

        def test_empty_query_can_be_detected_by_the_caller(self):
            self.assertEqual(clean(None, "year:2020-2024 AND ()"), "")

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SemanticScholarCleanupTest)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="path to the patched pdfdownloaderbase.py")
    raise SystemExit(0 if run_cases(load_cleaner(parser.parse_args().source)) else 1)
