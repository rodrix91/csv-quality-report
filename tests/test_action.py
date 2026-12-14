"""The GitHub Action's inputs and outputs are documented and reach its script (#138).

action.yml is read as text (the project has no YAML dependency): the keys of
the top-level ``inputs:`` and ``outputs:`` blocks are the lines indented by
exactly two spaces. The action itself runs end to end in the CI job ``action``.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


def _block(name: str) -> str:
    """The text of a top-level block (``inputs:``) up to the next one."""
    match = re.search(rf"^{name}:\n(.*?)(?=^\S)", ACTION, re.M | re.S)
    assert match is not None, name
    return match[1]


def _keys(name: str) -> list[str]:
    return re.findall(r"^  ([a-z][a-z-]*):$", _block(name), re.M)


def _defaults() -> dict[str, str]:
    """Each input's default, without YAML quotes."""
    defaults: dict[str, str] = {}
    for chunk in re.split(r"^  (?=[a-z])", _block("inputs"), flags=re.M)[1:]:
        key = chunk.split(":", 1)[0]
        default = re.search(r"^    default: (.*)$", chunk, re.M)
        if default is not None:
            defaults[key] = default[1].strip().strip('"')
    return defaults


def _readme_rows(header: str) -> dict[str, list[str]]:
    """Rows of the README table that starts with ``header``, keyed by name."""
    table = README.split(header, 1)[1].split("\n\n", 1)[0]
    rows: dict[str, list[str]] = {}
    for line in table.splitlines()[1:]:
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        name = cells[0].strip("`")
        if name and not set(name) <= {"-"}:
            rows[name] = cells[1:]
    return rows


def test_parser_reads_the_action_file() -> None:
    assert _keys("inputs")[:2] == ["path", "args"]
    assert "baseline-used" in _keys("outputs")
    assert _defaults()["if-baseline-missing"] == "fail"
    assert _defaults()["args"] == ""


def test_readme_documents_every_input_with_its_default() -> None:
    rows = _readme_rows("| Input | Default | Meaning |")
    assert sorted(rows) == sorted(_keys("inputs"))
    defaults = _defaults()
    for name, cells in rows.items():
        documented = cells[0].strip("`").strip('"')
        if name in defaults:
            assert documented == defaults[name], name
        else:
            assert documented == "(required)", name


def test_readme_documents_every_output() -> None:
    assert sorted(_readme_rows("| Output | Meaning |")) == sorted(_keys("outputs"))


def test_every_input_reaches_the_script() -> None:
    """Each input is used, and only through an environment variable."""
    run = ACTION.split("    - name: Run csv-quality-report\n", 1)[1]
    script = run.split("      run: |\n", 1)[1]
    for name in _keys("inputs"):
        if name == "python-version":  # used by actions/setup-python
            continue
        variable = "INPUT_" + name.upper().replace("-", "_")
        assert f"        {variable}: ${{{{ inputs.{name} }}}}\n" in run, name
        assert f"${variable}" in script or f"${{{variable}" in script, name
    assert "${{" not in script


def test_every_output_is_written() -> None:
    script = ACTION.split("      run: |\n")[-1]
    for name in _keys("outputs"):
        assert f"steps.run.outputs.{name} }}}}" in _block("outputs"), name
        assert f'echo "{name}=' in script, name


def test_action_help_and_version_cannot_bypass_csv_profiling() -> None:
    script = ACTION.split("      run: |\n", 1)[1]
    guard = script.split('for token in "${extra[@]}" "${baseline_extra[@]}"; do', 1)[1]
    guard = guard.split("        done", 1)[0]
    for token in ("-h", "--h", "--he", "--hel", "--help", "--v", "--ver", "--version"):
        assert token in guard
    assert 'finish 2 "" false' in guard
    assert script.index("help/version options are not supported") < script.index("report_dir=")


def test_action_validates_complete_arg_strings_before_bash_read() -> None:
    script = ACTION.split("      run: |\n", 1)[1]
    validate = script.index("scripts/validate_action_args.py")
    assert validate < script.index('read -r -a extra <<< "$INPUT_ARGS"')
    assert validate < script.index('read -r -a baseline_extra <<< "$INPUT_BASELINE_ARGS"')
    assert validate < script.index("report_dir=")
    assert 'finish 2 "" false' in script[validate : script.index("read -r -a extra")]


def test_action_requires_fresh_json_before_advertising_a_report() -> None:
    script = ACTION.split("      run: |\n", 1)[1]
    before = script.index('report_before=$(python "$ACTION_PATH/scripts/report_freshness.py"')
    analysis = script.index('python -m csv_quality_report "$INPUT_PATH"')
    after = script.index('report_after=$(python "$ACTION_PATH/scripts/report_freshness.py"')
    outputs = script.index('finish "$code" "$report" "$baseline_used"')
    assert before < analysis < after < outputs
    assert '[ "$report_before" = "$report_after" ]' in script
    assert "CSV analysis did not create a fresh JSON report" in script
    assert "code=3" in script[after:outputs]
    assert 'report="$json"' in script[after:outputs]


def test_action_never_publishes_unverified_markdown_in_logs_or_summary() -> None:
    script = ACTION.split("      run: |\n", 1)[1]
    validate = script.index(
        'python "$ACTION_PATH/scripts/validate_action_report.py" "$json" "$code"'
    )
    accepted = script.index('report="$json"')
    guard = script.index('if [ -n "$report" ] && [ -s "$markdown" ]; then')
    publish = script.index('cat "$markdown"\n')
    summary = script.index('cat "$markdown" >> "$GITHUB_STEP_SUMMARY"')
    finish = script.index('finish "$code" "$report" "$baseline_used"')
    assert validate < accepted < guard < publish < summary < finish
    assert 'if [ "$INPUT_SUMMARY" = "true" ]; then' in script[guard:summary]
    # Only the guarded block may print the report or add it to the summary.
    assert script.count('cat "$markdown"') == 2


def _validate_report_path(path: str, workspace: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "validate_action_report_path.py"),
            path,
            str(workspace),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_action_report_path_validator_accepts_workspace_relative_path(tmp_path: Path) -> None:
    completed = _validate_report_path("reports/report.json", tmp_path)
    assert completed.returncode == 0, completed.stderr


def test_action_report_path_validator_rejects_empty_and_directory_paths(tmp_path: Path) -> None:
    (tmp_path / "existing-folder").mkdir()
    for path in ("", " ", ".", "./", "existing-folder", "existing-folder/", "new-folder/"):
        completed = _validate_report_path(path, tmp_path)
        assert completed.returncode == 2, (path, completed.stderr)
        assert "report-path must name" in completed.stderr, (path, completed.stderr)


def test_action_report_path_validator_rejects_special_files_but_allows_regular_reports(
    tmp_path: Path,
) -> None:
    (tmp_path / "report.json").write_text("{}\n", encoding="utf-8")
    assert _validate_report_path("report.json", tmp_path).returncode == 0
    assert _validate_report_path("new/report.json", tmp_path).returncode == 0

    if hasattr(os, "mkfifo"):
        pipe = tmp_path / "output.fifo"
        try:
            os.mkfifo(pipe)
        except (OSError, NotImplementedError):
            return
        completed = _validate_report_path("output.fifo", tmp_path)
        assert completed.returncode == 2, completed.stderr
        assert "regular file" in completed.stderr


def test_action_report_path_validator_rejects_absolute_path(tmp_path: Path) -> None:
    completed = _validate_report_path(str(tmp_path / "report.json"), tmp_path)
    assert completed.returncode == 2
    assert "must be relative" in completed.stderr


def test_action_report_path_validator_rejects_parent_escape(tmp_path: Path) -> None:
    completed = _validate_report_path("../report.json", tmp_path)
    assert completed.returncode == 2
    assert "must stay within" in completed.stderr


def _released_versions() -> list[tuple[int, ...]]:
    """Versions with a dated CHANGELOG section, newest first."""
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    found = re.findall(r"^## \[(\d+)\.(\d+)\.(\d+)\] - \d{4}-\d{2}-\d{2}$", changelog, re.M)
    return [tuple(map(int, version)) for version in found]


def test_readme_pins_a_recent_release() -> None:
    # The README examples use inputs and options of the newest releases (the
    # daily workflow needs `baseline` from 0.20.0 and `--min-rows` from
    # 0.21.0), so a pin left behind documents a workflow that fails. The pin
    # follows a release once its tag exists: it may name the newest dated
    # section or, while that version waits for its tag, the one before it.
    # Two versions may wait for their tags together (v0.18.0 and v0.19.0, and
    # v0.20.0 and v0.21.0, were published on the same day), so the pin may
    # also name the third newest section, the newest one with a tag. With
    # v0.22.0, v0.23.0 and v0.24.0 all waiting for their tags, the newest
    # tagged section is the fourth (v0.21.0), so the pin may name it too.
    # With v0.25.0 waiting as well, the newest tagged section is the fifth,
    # with v0.26.0 too, the sixth, and with v0.27.0, the seventh.
    pins = re.findall(r"rodrix91/csv-quality-report@v(\d+)\.(\d+)\.(\d+)\b", README)
    assert pins, "no pinned Action example in the README"
    assert len(set(pins)) == 1, f"the README examples pin different tags: {sorted(set(pins))}"
    released = _released_versions()
    assert len(released) >= 7 and released == sorted(released, reverse=True)
    assert tuple(map(int, pins[0])) in released[:7], (
        f"the README pins v{'.'.join(pins[0])}; pin the latest release tag"
    )
