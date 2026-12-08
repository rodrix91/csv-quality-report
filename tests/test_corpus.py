"""End-to-end corpus: realistic files, their options, and the exact JSON reports.

The expected reports live in ``tests/corpus/expected``; regenerate them with
``python scripts/update_corpus.py`` after an intended change and review the diff.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "update_corpus", ROOT / "scripts" / "update_corpus.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


corpus = _load_script()
CASES: list[dict[str, Any]] = corpus.load_cases()


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_corpus_case(case: dict[str, Any]) -> None:
    code, output = corpus.run_case(case)
    assert code == case["exit_code"], case["about"]
    expected = corpus.expected_path(case).read_text(encoding="utf-8")
    assert output == expected, (
        f"{case['name']} changed; if intended, run python scripts/update_corpus.py "
        "and review the diff"
    )


def test_every_corpus_file_is_used() -> None:
    files = {p.name for p in (ROOT / "tests" / "corpus").iterdir() if p.is_file()}
    used = {c["file"] for c in CASES} | {"cases.json", "README.md"}
    # Files that an option reads, such as the master of --allowed-values-file.
    used |= {
        arg.rpartition("tests/corpus/")[2]
        for c in CASES
        for arg in c["args"]
        if "tests/corpus/" in arg
    }
    assert files <= used, files - used


def test_every_expected_report_belongs_to_a_case() -> None:
    expected = {p.name for p in (ROOT / "tests" / "corpus" / "expected").iterdir()}
    assert expected == {corpus.expected_path(c).name for c in CASES}


def test_reports_are_valid_json_with_relative_sources() -> None:
    for case in CASES:
        if case["exit_code"] not in corpus.REPORT_CODES:
            continue
        report = json.loads(corpus.expected_path(case).read_text(encoding="utf-8"))
        assert report["source"] == f"tests/corpus/{case['file']}"


def test_error_cases_store_one_relative_error_message() -> None:
    errors = [c for c in CASES if c["exit_code"] not in corpus.REPORT_CODES]
    assert errors, "the corpus should cover at least one error case"
    named = 0
    for case in errors:
        message = corpus.expected_path(case).read_text(encoding="utf-8")
        assert message.startswith("error: ") and message.count("\n") == 1, message
        assert str(ROOT) not in message
        # Messages that name the file (most do; delimiter detection and
        # ragged rows only give a line) name it as given, relative.
        if case["file"] in message:
            assert f"'tests/corpus/{case['file']}'" in message
            named += 1
    assert named, "at least one error case should name its file"


@pytest.mark.parametrize("before", [None, "0"])
def test_case_environment_is_restored(monkeypatch: pytest.MonkeyPatch, before: str | None) -> None:
    if before is None:
        monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    else:
        monkeypatch.setenv("SOURCE_DATE_EPOCH", before)
    (case,) = [c for c in CASES if c["name"] == "stock_counts_week1_stamped"]
    code, output = corpus.run_case(case)
    assert code == 0 and '"generated_at": "2026-10-05T22:00:00Z"' in output
    assert os.environ.get("SOURCE_DATE_EPOCH") == before
