"""Tests for ``--max-decimals NAME=N`` (issue #341)."""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest

from csv_quality_report import build_report, evaluate, read_table
from csv_quality_report.checks import CHECK_MAX_DECIMALS, CHECK_REQUIRED_COLUMN
from csv_quality_report.cli import main
from csv_quality_report.profile import (
    MAX_DECIMAL_PLACES,
    DecimalsProfile,
    check_places,
    decimal_places,
    profile_file,
)

WriteCsv = Callable[..., Path]
# A sales export (decimal comma, dot thousands) written by a script that
# computed the amounts in binary floating point: 1.1 * 3 was written
# 3,3000000000000003 and an unrounded VAT 1395,0528. "12,50", "12,500" and
# "1.234,00" need at most 2 places; "s/d" and the blank cell are missing;
# "ver nota" is not a number and is left to --require-type. The weights may
# have 3 decimals: "0,1234" and "1,5E-3" (0.0015) need more.
DATA = (
    "Factura;Importe;Kg\n"
    "F-1;3,3000000000000003;1,250\n"
    "F-2;1395,0528;2,5\n"
    "F-3;12,50;0,1234\n"
    "F-4;12,500;1,5E-3\n"
    "F-5;1.234,00;3\n"
    "F-6;s/d;\n"
    "F-7;ver nota;2\n"
    "F-8;1395,0528;1E+2\n"
    "F-9;  ;0,000\n"
)
READING = {"decimal_comma": True, "thousands": ".", "na_tokens": ("s/d",)}


def measured(
    path: Path, places: int = 2, name: str = "Importe", **options: object
) -> DecimalsProfile:
    settings = {**READING, **options}
    report = profile_file(
        path,
        delimiter=";",
        max_decimals={name: places},
        **settings,  # type: ignore[arg-type]
    )
    (found,) = report.decimals
    return found


# --- decimal_places() and check_places() ------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0", 0),
        ("12", 0),
        ("1200", 0),
        ("12.0", 0),
        ("12.50", 1),
        ("12.500", 1),
        ("-12.05", 2),
        ("0.000", 0),
        ("-0.0", 0),
        ("1.2E+3", 0),
        ("1.5E-3", 4),
        ("1E-9", 9),  # shorter than its places: no length shortcut is possible
        ("3.3000000000000003", 16),
        ("434.99999999999994", 14),
        ("1" + "0" * 60 + ".5", 1),  # more digits than the default context keeps
        ("0." + "0" * 59 + "1", 60),
    ],
)
def test_decimal_places(text: str, expected: int) -> None:
    assert decimal_places(Decimal(text)) == expected


@pytest.mark.parametrize("number", [Decimal("Infinity"), Decimal("-Infinity"), Decimal("NaN")])
def test_decimal_places_of_a_number_that_is_not_finite(number: Decimal) -> None:
    with pytest.raises(ValueError, match="has no decimal places"):
        decimal_places(number)


@pytest.mark.parametrize("number", [1.5, 2, "1.5", None])
def test_decimal_places_needs_a_decimal(number: object) -> None:
    with pytest.raises(TypeError, match="decimal_places needs a Decimal"):
        decimal_places(number)  # type: ignore[arg-type]


@pytest.mark.parametrize("places", [0, 1, 2, MAX_DECIMAL_PLACES])
def test_check_places_accepts(places: int) -> None:
    assert check_places(places) == places


@pytest.mark.parametrize(
    ("places", "message"),
    [
        (-1, "from 0 to 64, got -1"),
        (65, "from 0 to 64, got 65"),
        (True, "must be a whole number, got True"),
        (2.0, "must be a whole number, got 2.0"),
        ("2", "must be a whole number, got '2'"),
    ],
)
def test_check_places_rejects(places: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        check_places(places)  # type: ignore[arg-type]


# --- profile -------------------------------------------------------------------


def test_cells_and_examples(write_csv: WriteCsv) -> None:
    assert measured(write_csv(DATA)) == DecimalsProfile(
        column="Importe",
        places=2,
        cells=3,
        examples=(("1395,0528", 2), ("3,3000000000000003", 1)),
    )


def test_an_exponent_is_applied(write_csv: WriteCsv) -> None:
    assert measured(write_csv(DATA), places=3, name="Kg") == DecimalsProfile(
        column="Kg", places=3, cells=2, examples=(("0,1234", 1), ("1,5E-3", 1))
    )


def test_the_limit_decides(write_csv: WriteCsv) -> None:
    path = write_csv(DATA)
    assert measured(path, places=16).cells == 0
    assert measured(path, places=15).cells == 1
    assert measured(path, places=4).cells == 1
    assert measured(path, places=3).cells == 3
    # 12,50 and 12,500 need 1 place; 1.234,00 needs none.
    assert measured(path, places=1).cells == 3
    assert measured(path, places=0).cells == 5


def test_whole_numbers_with_zero_places(write_csv: WriteCsv) -> None:
    data = "Monto\n150000\n150000.0\n1.5E+5\n150000.5\n-0.0\n"
    found = measured(write_csv(data), places=0, name="Monto", decimal_comma=False, thousands=None)
    assert found == DecimalsProfile(column="Monto", places=0, cells=1, examples=(("150000.5", 1),))


def test_values_are_read_with_the_reading_options(write_csv: WriteCsv) -> None:
    data = "Importe\n$ 1.234,567\n(12,345)\n12,345-\n$ 10,00\nUS$ 5,5\n"
    path = write_csv(data)
    found = measured(path, number_affixes=("$",), accounting_negatives=True)
    assert found == DecimalsProfile(
        column="Importe",
        places=2,
        cells=3,
        examples=(("$ 1.234,567", 1), ("(12,345)", 1), ("12,345-", 1)),
    )
    # Without the options those cells are not numbers, and are not checked.
    assert measured(path).cells == 0


def test_the_decimal_mark_decides_what_is_a_number(write_csv: WriteCsv) -> None:
    data = "Importe\n1.005\n1,005\n"
    path = write_csv(data)
    assert measured(path, decimal_comma=False, thousands=None) == DecimalsProfile(
        column="Importe", places=2, cells=1, examples=(("1.005", 1),)
    )
    assert measured(path, thousands=None) == DecimalsProfile(
        column="Importe", places=2, cells=1, examples=(("1,005", 1),)
    )


@pytest.mark.parametrize("decimal_comma", [False, True])
def test_written_places_agree_with_decimal_places(write_csv: WriteCsv, decimal_comma: bool) -> None:
    # Values without an exponent are counted from their text; those with one
    # through decimal_places. Both must give what decimal_places gives.
    rng = random.Random(341)
    mark = "," if decimal_comma else "."
    texts = set()
    for _ in range(3000):
        whole = rng.choice(["", "0", "7", "120", "9" * rng.randint(1, 25)])
        frac = "".join(rng.choice("0000123456789") for _ in range(rng.randint(0, 20)))
        sign = rng.choice(["", "-", "+"])
        exponent = rng.choice(["", "", "", f"E{rng.randint(-20, 20)}", f"e+{rng.randint(0, 9)}"])
        if not whole and not frac:
            frac = "5"
        texts.add(f"{sign}{whole}{mark if frac or rng.random() < 0.3 else ''}{frac}{exponent}")
    path = write_csv("Valor\n" + "".join(f"{text}\n" for text in sorted(texts)))
    for places in (0, 1, 2, 3, 6, 15):
        found = measured(
            path, places=places, name="Valor", decimal_comma=decimal_comma, thousands=None
        )
        expected = sorted(
            text for text in texts if decimal_places(Decimal(text.replace(mark, "."))) > places
        )
        assert found.cells == len(expected)
        all_examples = measured(
            path,
            places=places,
            name="Valor",
            decimal_comma=decimal_comma,
            thousands=None,
            top_n=len(texts),
        ).examples
        assert sorted(value for value, _ in all_examples) == expected


def test_text_and_missing_cells_are_not_checked(write_csv: WriteCsv) -> None:
    data = "Importe\ns/d\n\n   \nver nota\n1,2,3\n1.2.3\nNaN\ninf\n1E-1000\n0x1F\n"
    assert measured(write_csv(data)) == DecimalsProfile(column="Importe", places=2, cells=0)


def test_top_limits_the_examples_not_the_count(write_csv: WriteCsv) -> None:
    found = measured(write_csv(DATA), top_n=1)
    assert found == DecimalsProfile(
        column="Importe", places=2, cells=3, examples=(("1395,0528", 2),)
    )
    found = measured(write_csv(DATA), top_n=0)
    assert found == DecimalsProfile(column="Importe", places=2, cells=3)


def test_ties_keep_the_first_seen_value(write_csv: WriteCsv) -> None:
    found = measured(write_csv("Importe\n1,001\n1,002\n"))
    assert found.examples == (("1,001", 1), ("1,002", 1))


def test_a_value_seen_only_in_a_later_batch_is_found(write_csv: WriteCsv) -> None:
    data = "Importe\n" + "10,00\n" * 5000 + "10,001\n"
    assert measured(write_csv(data)) == DecimalsProfile(
        column="Importe", places=2, cells=1, examples=(("10,001", 1),)
    )


def test_unprofiled_and_unknown_columns_are_skipped(write_csv: WriteCsv) -> None:
    path = write_csv(DATA)
    report = profile_file(path, delimiter=";", columns=("Factura",), max_decimals={"Importe": 2})
    assert report.decimals == ()
    report = profile_file(path, delimiter=";", max_decimals={"Monto": 2})
    assert report.decimals == ()


def test_build_report_measures_the_same(write_csv: WriteCsv) -> None:
    path = write_csv(DATA)
    limits = {"Importe": 2, "Kg": 3}
    streamed = profile_file(path, delimiter=";", max_decimals=limits, **READING)  # type: ignore[arg-type]
    table = read_table(path, delimiter=";")
    built = build_report(table, max_decimals=limits, **READING)  # type: ignore[arg-type]
    assert built.decimals == streamed.decimals
    assert [found.column for found in built.decimals] == ["Importe", "Kg"]


def test_limits_are_validated_before_any_row_is_read(write_csv: WriteCsv) -> None:
    path = write_csv(DATA)
    with pytest.raises(ValueError, match="from 0 to 64, got 65"):
        profile_file(path, delimiter=";", max_decimals={"Importe": 65})
    table = read_table(path, delimiter=";")
    with pytest.raises(ValueError, match="must be a whole number, got '2'"):
        build_report(table, max_decimals={"Importe": "2"})  # type: ignore[dict-item]


def test_no_limits_no_profiles(write_csv: WriteCsv) -> None:
    assert profile_file(write_csv(DATA), delimiter=";").decimals == ()


def test_the_rest_of_the_report_is_unchanged(write_csv: WriteCsv) -> None:
    path = write_csv(DATA)
    plain = profile_file(path, delimiter=";", **READING)  # type: ignore[arg-type]
    gated = profile_file(path, delimiter=";", max_decimals={"Importe": 2}, **READING)  # type: ignore[arg-type]
    assert plain.columns == gated.columns
    assert gated.decimals != ()


# --- evaluate() ----------------------------------------------------------------


def checked(path: Path, **options: object) -> list[tuple[str, str | None, bool, str]]:
    limits = {"Importe": 2, "Kg": 4}
    settings = {**READING, **options}
    report = profile_file(path, delimiter=";", max_decimals=limits, **settings)  # type: ignore[arg-type]
    checks = evaluate(report, max_decimals=limits)
    return [(c.check, c.column, c.passed, c.describe()) for c in checks]


def test_evaluate_fails_passes_and_describes(write_csv: WriteCsv) -> None:
    assert checked(write_csv(DATA)) == [
        (
            CHECK_MAX_DECIMALS,
            "Importe",
            False,
            "column 'Importe' has 3 cells with more than 2 decimal places (round the column "
            'before exporting): "1395,0528" in 2 cells, "3,3000000000000003" in 1 cell',
        ),
        (
            CHECK_MAX_DECIMALS,
            "Kg",
            True,
            "column 'Kg' has no numbers with more than 4 decimal places",
        ),
    ]


def test_evaluate_singular_and_without_examples(write_csv: WriteCsv) -> None:
    data = "Importe;Kg\n10,001;1\n"
    (importe, _) = checked(write_csv(data))
    assert importe[3] == (
        "column 'Importe' has 1 cell with more than 2 decimal places (round the column "
        'before exporting): "10,001" in 1 cell'
    )
    (importe, _) = checked(write_csv(data), top_n=0)
    assert importe[3] == (
        "column 'Importe' has 1 cell with more than 2 decimal places (round the column "
        "before exporting)"
    )


def test_evaluate_one_decimal_place(write_csv: WriteCsv) -> None:
    path = write_csv("Nota\n6,5\n6,75\n")
    report = profile_file(path, delimiter=";", decimal_comma=True, max_decimals={"Nota": 1})
    (check,) = evaluate(report, max_decimals={"Nota": 1})
    assert check.describe() == (
        "column 'Nota' has 1 cell with more than 1 decimal place (round the column before "
        'exporting): "6,75" in 1 cell'
    )
    path = write_csv("Nota\n6,5\n")
    report = profile_file(path, delimiter=";", decimal_comma=True, max_decimals={"Nota": 1})
    (check,) = evaluate(report, max_decimals={"Nota": 1})
    assert check.describe() == "column 'Nota' has no numbers with more than 1 decimal place"


def test_evaluate_needs_the_same_limits_in_the_report(write_csv: WriteCsv) -> None:
    path = write_csv(DATA)
    report = profile_file(path, delimiter=";")
    message = "'Importe' has a max_decimals check but the report was not profiled"
    with pytest.raises(ValueError, match=message):
        evaluate(report, max_decimals={"Importe": 2})
    report = profile_file(path, delimiter=";", max_decimals={"Importe": 2})
    with pytest.raises(ValueError, match=message + " with the same limit"):
        evaluate(report, max_decimals={"Importe": 3})
    with pytest.raises(ValueError, match="from 0 to 64, got 99"):
        evaluate(report, max_decimals={"Importe": 99})


def test_unknown_and_unprofiled_columns(write_csv: WriteCsv) -> None:
    path = write_csv(DATA)
    report = profile_file(path, delimiter=";")
    checks = evaluate(report, max_decimals={"Monto": 2})
    assert [(c.check, c.column, c.passed) for c in checks] == [
        (CHECK_REQUIRED_COLUMN, "Monto", False)
    ]
    narrow = profile_file(path, delimiter=";", columns=("Factura",))
    with pytest.raises(ValueError, match="column 'Importe' has a per-column check"):
        evaluate(narrow, max_decimals={"Importe": 2})


# --- command line --------------------------------------------------------------


def run(write_csv: WriteCsv, *args: str, data: str = DATA) -> int:
    return main(
        [
            str(write_csv(data)),
            "--delimiter",
            "auto",
            "--decimal-comma",
            "--thousands",
            "dot",
            "--na",
            "s/d",
            *args,
        ]
    )


def test_cli_fails(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    code = run(write_csv, "--top", "1", "--max-decimals", "Importe=2")
    out, err = capsys.readouterr()
    assert code == 8
    assert err == (
        "check failed: column 'Importe' has 3 cells with more than 2 decimal places (round "
        'the column before exporting): "1395,0528" in 2 cells\n'
    )
    assert "- FAIL: column 'Importe' has 3 cells with more than 2 decimal places" in out


def test_cli_passes(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(write_csv, "--max-decimals", "Kg=4") == 0
    out = capsys.readouterr().out
    assert "- pass: column 'Kg' has no numbers with more than 4 decimal places" in out


def test_cli_json(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(write_csv, "--format", "json", "--max-decimals", "Importe=2") == 8
    (check,) = json.loads(capsys.readouterr().out)["checks"]
    assert check == {
        "check": "max_decimals",
        "column": "Importe",
        "limit": 0,
        "value": 3,
        "passed": False,
        "places": 2,
        "decimals": {"1395,0528": 2, "3,3000000000000003": 1},
    }


def test_cli_json_of_a_passing_check(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(write_csv, "--format", "json", "--max-decimals", "Kg=4") == 0
    (check,) = json.loads(capsys.readouterr().out)["checks"]
    assert (check["places"], check["decimals"], check["passed"]) == (4, {}, True)


def test_cli_the_last_limit_for_a_name_wins(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ("--format", "json", "--max-decimals", "Importe=2")
    assert run(write_csv, *args, "--max-decimals", "Importe=16") == 0
    (check,) = json.loads(capsys.readouterr().out)["checks"]
    assert (check["places"], check["value"]) == (16, 0)


def test_cli_limit_with_leading_zeros(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(write_csv, "--format", "json", "--max-decimals", "Importe=002") == 8
    (check,) = json.loads(capsys.readouterr().out)["checks"]
    assert check["places"] == 2


def test_cli_name_with_commas_and_equals_signs(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv("a=b,c;d\n1.234;1\n")
    assert main([str(path), "--delimiter", ";", "--max-decimals", "a=b,c=2"]) == 8
    assert "column 'a=b,c' has 1 cell with more than 2" in capsys.readouterr().err


def test_without_the_option_reports_are_unchanged(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(write_csv, "--format", "json") == 0
    out = capsys.readouterr().out
    assert "max_decimals" not in out
    assert '"places"' not in out


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("Importe", "invalid --max-decimals value: 'Importe' (use NAME=N"),
        ("=2", "invalid --max-decimals value: '=2' (use NAME=N"),
        ("  =2", "invalid --max-decimals value: '  =2' (use NAME=N"),
        ("Importe=", "value for 'Importe': the decimal places must be a whole number, got ''"),
        ("Importe=-1", "the decimal places must be a whole number, got '-1'"),
        ("Importe=+2", "the decimal places must be a whole number, got '+2'"),
        ("Importe= 2", "the decimal places must be a whole number, got ' 2'"),
        ("Importe=2.0", "the decimal places must be a whole number, got '2.0'"),
        ("Importe=٢", "the decimal places must be a whole number, got '٢'"),
        ("Importe=65", "value for 'Importe': the decimal places must be from 0 to 64, got 65"),
        ("Importe=00065", "the decimal places must be from 0 to 64, got 65"),
        (
            "Importe=" + "9" * 21,
            "the decimal places must be from 0 to 64, got a number of 21 digits",
        ),
        (
            "Importe=" + "0" * 30 + "9" * 20,
            "the decimal places must be from 0 to 64, got " + "9" * 20,
        ),
        (
            "Importe=" + "9" * 5000,  # more digits than int() converts
            "the decimal places must be from 0 to 64, got a number of 5000 digits",
        ),
    ],
)
def test_cli_invalid_values(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str], value: str, message: str
) -> None:
    with pytest.raises(SystemExit) as exc:
        run(write_csv, "--max-decimals", value)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_cli_column_left_out_by_columns(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        run(write_csv, "--columns", "Factura", "--max-decimals", "Importe=2")
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--max-decimals checks column 'Importe', which --columns leaves out" in err


def test_cli_unknown_column(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(write_csv, "--max-decimals", "Monto=2") == 8
    assert "required column 'Monto' is missing" in capsys.readouterr().err


def test_cli_zero_places(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    data = "Factura;Monto\n1;150.000\n2;150.000,5\n3;150000\n"
    assert run(write_csv, "--max-decimals", "Monto=0", data=data) == 8
    err = capsys.readouterr().err
    assert err == (
        "check failed: column 'Monto' has 1 cell with more than 0 decimal places (round the "
        'column before exporting): "150.000,5" in 1 cell\n'
    )
