"""Run all offline suites in isolated interpreters, without developer credentials."""

import os
from pathlib import Path
import subprocess
import sys


TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
PACKAGE = ROOT / "pdfdownloader"
SOURCE_FILES = {
    "test_async_download": "pdf_api.py",
    "test_pubmed_query_warnings": "pdfdownloaderbase.py",
    "test_semantic_scholar_cleanup": "pdfdownloaderbase.py",
    "test_pubmed_scene_expansion": "robust_pdf_downloader.py",
    "test_plos_one_oa_source": "robust_pdf_downloader.py",
    "test_pmc_open_data": "robust_pdf_downloader.py",
    "test_griffith_pdf_source": "robust_pdf_downloader.py",
}


def main():
    env = os.environ.copy()
    for key in ("NCBI_API_KEY", "SEMANTICSCHOLAR_ACCESS_KEY", "AZURE_OPENAI_API_KEY",
                "DEEPSEEK_API_KEY", "PDFDOWNLOADER_LLM_PROVIDER", "ENABLE_BASE_API"):
        env.pop(key, None)
    suites = sorted(TESTS.glob("test_*.py"))
    if not suites:
        raise SystemExit("No test suites found")
    for suite in suites:
        target = PACKAGE / SOURCE_FILES[suite.stem] if suite.stem in SOURCE_FILES else ROOT
        command = [sys.executable, "-B", suite, target]
        if suite.stem == "test_async_download":
            command.append("--refactored")
        print(f"Running {suite.name}", flush=True)
        subprocess.run(command, cwd=ROOT, env=env, check=True, timeout=120)
    print(f"Passed {len(suites)} offline suites")


if __name__ == "__main__":
    main()
