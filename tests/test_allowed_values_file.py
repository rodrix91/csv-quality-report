"""Tests for ``--allowed-values-file NAME=FILE`` (issue #336)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from csv_quality_report import valuesfile
from csv_quality_report.cli import main
from csv_quality_report.valuesfile import ValuesFileError, parse_values_bytes, read_values_file

WriteCsv = Callable[..., Path]
ORDERS = (
    "Pedido;SKU;Depósito\n"
    "P-1;MAT-0001;CBBA\n"
    "P-2; MAT-0002 ;LPZ\n"
    "P-3;MAT-0999;SCZ\n"
    "P-4;;CBBA\n"
    "P-5;MAT,REF-01;LPZ\n"
    "P-6;MAT-0999;CBBA\n"
    "P-7;mat-0001;CBBA\n"
)
MASTER = "﻿MAT-0001\r\n  MAT-0002\t\r\n\r\nMAT,REF-01\r\n#MAT-0003\r\nMAT-0001\r\n"
MASTER_VALUES = ("MAT-0001", "MAT-0002", "MAT,REF-01", "#MAT-0003")


def write_text(path: Path, content: str | bytes) -> Path:
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8", newline="")
    else:
        path.write_bytes(content)
    return path


def run_json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, Any]:
    code = main([*argv, "--delimiter", ";", "--format", "json"])
    return code, json.loads(capsys.readouterr().out)


# --- reading the file ---------------------------------------------------------------


def test_values_are_stripped_deduplicated_and_kept_in_order(tmp_path: Path) -> None:
    # BOM and \r\n accepted; blank lines ignored; no comments; a comma is part of a value.
    assert read_values_file(str(write_text(tmp_path / "m.txt", MASTER))) == MASTER_VALUES


def test_a_file_without_a_final_newline_keeps_its_last_value() -> None:
    assert parse_values_bytes(b"A\nB", "m.txt") == ("A", "B")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "'m.txt': no values (write one allowed value per line)"),
        (b"\xef\xbb\xbf \r\n\t\n\n", "'m.txt': no values"),
        (b"A\nB\n\xff\n", "'m.txt': line 3: not valid UTF-8 (byte 0xFF); save the file as UTF-8"),
        (b"A\nB\x01C\n", "'m.txt': line 2: control character U+0001 (write one value per line)"),
        (b"A\rB\n", "'m.txt': line 1: control character U+000D"),
        ("A\n\u0085B\n".encode(), "'m.txt': line 2: control character U+0085"),
    ],
)
def test_invalid_content_names_the_file_and_the_line(content: bytes, message: str) -> None:
    with pytest.raises(ValuesFileError) as excinfo:
        parse_values_bytes(content, "m.txt")
    assert str(excinfo.value).startswith("--allowed-values-file " + message)


def test_standard_input_and_unreadable_paths_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValuesFileError, match="standard input is reserved for the CSV"):
        read_values_file("-")
    with pytest.raises(ValuesFileError, match="'.*missing.txt': cannot read it: "):
        read_values_file(str(tmp_path / "missing.txt"))
    with pytest.raises(ValuesFileError, match="cannot read it: "):
        read_values_file(str(tmp_path))  # a directory


def test_a_file_over_the_limit_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(valuesfile, "MAX_VALUES_FILE_BYTES", 8)
    assert read_values_file(str(write_text(tmp_path / "ok.txt", "A\nB\nC\nD\n"))) == (
        "A",
        "B",
        "C",
        "D",
    )
    with pytest.raises(ValuesFileError, match="'.*big.txt': larger than 16 MiB"):
        read_values_file(str(write_text(tmp_path / "big.txt", "A\nB\nC\nD\nE")))


def test_the_limit_is_16_mib() -> None:
    assert valuesfile.MAX_VALUES_FILE_BYTES == 16 * 1024 * 1024


# --- the command line ---------------------------------------------------------------


def test_the_file_checks_the_column_like_the_inline_list(
    tmp_path: Path, write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    data = str(write_csv(ORDERS))
    master = str(write_text(tmp_path / "productos.txt", MASTER))
    code, report = run_json(capsys, data, "--allowed-values-file", f"SKU={master}")
    assert code == 8
    (check,) = report["checks"]
    assert check == {
        "check": "allowed_values",
        "column": "SKU",
        "limit": 0,
        "value": 3,
        "passed": False,
        "allowed": list(MASTER_VALUES),
        "allowed_count": 4,
        "allowed_file": master,
        "unexpected": {"MAT-0999": 2, "mat-0001": 1},
    }


def test_equivalent_to_the_same_list_inline(
    tmp_path: Path, write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    data = str(write_csv(ORDERS))
    master = str(write_text(tmp_path / "depositos.txt", "CBBA\n LPZ\nCBBA\n"))
    for extra in ([], ["--top", "1"], ["--na", "CBBA"]):
        argv = [data, "--delimiter", ";", *extra]
        inline = main([*argv, "--allowed-values", "Depósito=CBBA,LPZ"])
        inline_out = capsys.readouterr().out
        from_file = main([*argv, "--allowed-values-file", f"Depósito={master}"])
        assert (from_file, capsys.readouterr().out) == (inline, inline_out)
        assert inline == 8
    _, inline_json = run_json(capsys, data, "--allowed-values", "Depósito=CBBA,LPZ")
    _, file_json = run_json(capsys, data, "--allowed-values-file", f"Depósito={master}")
    (inline_check,) = inline_json["checks"]
    (file_check,) = file_json["checks"]
    assert file_check == {**inline_check, "allowed_count": 2, "allowed_file": master}
    assert {**inline_json, "checks": []} == {**file_json, "checks": []}


def test_a_long_master_lists_only_its_first_values(
    tmp_path: Path, write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    codes = [f"MAT-{n:04d}" for n in range(1, 5001)]
    master = str(write_text(tmp_path / "productos.txt", "\n".join(codes) + "\n"))
    code, report = run_json(
        capsys, str(write_csv(ORDERS)), "--allowed-values-file", f"SKU={master}"
    )
    assert code == 8
    (check,) = report["checks"]
    assert check["allowed"] == codes[:10]
    assert check["allowed_count"] == 5000
    assert check["unexpected"] == {"MAT,REF-01": 1, "mat-0001": 1}  # MAT-0999 is listed
    main([str(write_csv(ORDERS)), "--delimiter", ";", "--allowed-values-file", f"SKU={master}"])
    listed = ", ".join(codes[:10])
    assert f"outside the allowed values ({listed}, ... (5000 values))" in capsys.readouterr().out


def test_inline_reports_keep_the_whole_list_and_no_new_keys(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    values = ",".join(f"V{n}" for n in range(15))
    _, report = run_json(capsys, str(write_csv(ORDERS)), "--allowed-values", f"SKU={values}")
    (check,) = report["checks"]
    assert len(check["allowed"]) == 15
    assert "allowed_count" not in check and "allowed_file" not in check


def test_the_last_file_for_a_name_wins_and_names_may_hold_equals(
    tmp_path: Path, write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    data = str(write_csv("Pedido;a=b\nP-1;X\n"))
    first = str(write_text(tmp_path / "first.txt", "Y\n"))
    last = str(write_text(tmp_path / "last.txt", "X\n"))
    code, report = run_json(
        capsys,
        data,
        "--allowed-values-file",
        f"a=b={first}",
        "--allowed-values-file",
        f"a=b={last}",
    )
    assert code == 0
    (check,) = report["checks"]
    assert (check["column"], check["allowed_file"], check["passed"]) == ("a=b", last, True)


def test_an_absent_column_fails_like_the_inline_option(
    tmp_path: Path, write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    master = str(write_text(tmp_path / "m.txt", "A\n"))
    code, report = run_json(
        capsys, str(write_csv(ORDERS)), "--allowed-values-file", f"Código={master}"
    )
    assert code == 8
    (check,) = report["checks"]
    assert check["check"] == "required_column"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("SKU", "invalid --allowed-values-file value: 'SKU' (use NAME=FILE, such as "),
        ("=m.txt", "invalid --allowed-values-file value: '=m.txt'"),
        ("SKU=", "invalid --allowed-values-file value: 'SKU='"),
        ("SKU=-", "argument --allowed-values-file: '-': standard input is reserved for the CSV"),
        ("SKU=missing.txt", "argument --allowed-values-file: 'missing.txt': cannot read it: "),
        ("SKU=empty.txt", "argument --allowed-values-file: 'empty.txt': no values"),
        ("SKU=latin1.txt", "'latin1.txt': line 2: not valid UTF-8 (byte 0xD3)"),
    ],
)
def test_usage_errors(
    tmp_path: Path,
    write_csv: WriteCsv,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    message: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    write_text(tmp_path / "empty.txt", "\n")
    write_text(tmp_path / "latin1.txt", "MAT-0001\nCÓD-1\n".encode("cp1252"))
    with pytest.raises(SystemExit) as excinfo:
        main([str(write_csv(ORDERS)), "--allowed-values-file", value])
    assert excinfo.value.code == 2
    assert message in capsys.readouterr().err


def test_a_column_cannot_have_an_inline_list_and_a_file(
    tmp_path: Path, write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    master = str(write_text(tmp_path / "m.txt", "MAT-0001\n"))
    for argv in (
        ["--allowed-values", "SKU=MAT-0001", "--allowed-values-file", f"SKU={master}"],
        ["--allowed-values-file", f"SKU={master}", "--allowed-values", "SKU=MAT-0001"],
    ):
        with pytest.raises(SystemExit) as excinfo:
            main([str(write_csv(ORDERS)), "--delimiter", ";", *argv])
        assert excinfo.value.code == 2
        assert (
            f"column 'SKU' has both --allowed-values and --allowed-values-file '{master}'; "
            "give its list one way"
        ) in capsys.readouterr().err
    # Different columns combine.
    code = main(
        [str(write_csv(ORDERS)), "--delimiter", ";", "--allowed-values", "Depósito=CBBA,LPZ,SCZ"]
        + ["--allowed-values-file", f"SKU={master}"]
    )
    assert code == 8
    assert "FAIL: column 'SKU'" in capsys.readouterr().out


def test_columns_must_include_the_checked_column(
    tmp_path: Path, write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    master = str(write_text(tmp_path / "m.txt", "MAT-0001\n"))
    with pytest.raises(SystemExit) as excinfo:
        main(
            [str(write_csv(ORDERS)), "--delimiter", ";", "--columns", "Pedido"]
            + ["--allowed-values-file", f"SKU={master}"]
        )
    assert excinfo.value.code == 2
    assert "--allowed-values-file checks column 'SKU', which --columns leaves out" in (
        capsys.readouterr().err
    )


def test_the_option_works_from_an_options_file(
    tmp_path: Path, write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    master = write_text(tmp_path / "productos.txt", MASTER)
    options = write_text(tmp_path / "checks.opts", f"--allowed-values-file 'SKU={master}'\n")
    code, report = run_json(capsys, str(write_csv(ORDERS)), "--options-file", str(options))
    assert code == 8
    (check,) = report["checks"]
    assert check["allowed_file"] == str(master)
