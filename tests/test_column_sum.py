"""Tests for ``--column-sum TOTAL=PART,PART,-PART`` and ``--sum-tolerance`` (issue #333)."""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from csv_quality_report import build_report, evaluate, read_table
from csv_quality_report.checks import CHECK_COLUMN_SUM, CHECK_REQUIRED_COLUMN, CheckResult
from csv_quality_report.cli import main
from csv_quality_report.profile import (
    Report,
    SumProfile,
    check_sum_tolerance,
    column_sum,
    profile_file,
    profile_rows,
)

WriteCsv = Callable[..., Path]
INVOICE = ("Total", ("Subtotal", "IVA"), ("Descuento",))
# An invoice export (decimal comma, "." thousands): row 1 has no discount
# (a missing part counts as 0), row 2 uses thousands separators, row 3 is one
# cent off, row 4 has a text tax, row 5 has no total (skipped) and row 6
# adds up only with exact decimals (0.1 + 0.2 is not 0.3 in binary floats).
DATA = (
    "Factura;Subtotal;IVA;Descuento;Total\n"
    "F1;100,00;13,00;;113,00\n"
    "F2;1.000,00;130,00;10,00;1.120,00\n"
    "F3;200,00;26,00;;226,01\n"
    "F4;50,00;exento;;50,00\n"
    "F5;10,00;1,30;;s/d\n"
    "F6;0,1;0,2;;0,3\n"
)
READING = {"decimal_comma": True, "thousands": ".", "na_tokens": ("s/d",)}


def sums(
    content: str, *specs: tuple[str, tuple[str, ...], tuple[str, ...]], **options: object
) -> tuple[SumProfile, ...]:
    header, *rows = [line.split(";") for line in content.splitlines()]
    return profile_rows(header, rows, column_sums=specs, **options).sums  # type: ignore[arg-type]


def invoice(**options: object) -> SumProfile:
    (found,) = sums(DATA, INVOICE, **{**READING, **options})
    return found


# --- measuring in the profile ------------------------------------------------


def test_rows_that_do_not_add_up_or_cannot_be_added_are_counted() -> None:
    assert invoice() == SumProfile(
        total="Total",
        add=("Subtotal", "IVA"),
        subtract=("Descuento",),
        tolerance="0",
        checked=5,
        skipped=1,
        mismatches=1,
        uncomparable=1,
        examples=((3, "226,01", "226.00"),),
        uncomparable_examples=((4, "IVA", "exento"),),
    )


@pytest.mark.parametrize("tolerance", ["0.01", "0,01", " 0.010 ", Decimal("0.01"), "1e-2"])
def test_a_tolerance_accepts_small_differences(tolerance: object) -> None:
    found = invoice(sum_tolerance=tolerance)
    assert (found.mismatches, found.examples) == (0, ())
    assert found.tolerance in ("0.01", "0.010")
    # The difference must not exceed it: 0.009 still fails row 3.
    assert invoice(sum_tolerance="0.009").examples == ((3, "226,01", "226.00"),)


def test_an_int_tolerance() -> None:
    found = invoice(sum_tolerance=1)
    assert (found.tolerance, found.mismatches) == ("1", 0)


def test_sums_are_exact_decimals() -> None:
    # Row 6 (0,1 + 0,2 = 0,3) passes; with floats it would not.
    assert 0.1 + 0.2 != 0.3
    (found,) = sums("A;B;T\n0.1;0.2;0.3\n1e300;1e-300;1e300\n", ("T", ("A", "B"), ()))
    assert (found.checked, found.mismatches) == (2, 1)
    assert found.examples[0][:2] == (2, "1e300")
    assert Fraction(Decimal(found.examples[0][2])) == 10**300 + Fraction(1, 10**300)


def test_numbers_are_read_with_the_reading_options() -> None:
    content = (
        "Bruto;Descuento;Neto\n"
        "Bs 1.000,00;(100,00);Bs 900,00\n"  # 1000 - (-100) = 1100, not 900
        "Bs 500,00;50,00;Bs 450,00\n"
        "Bs 10,00;5,00-;Bs 5,00\n"  # 10 - (-5) = 15
    )
    (found,) = sums(
        content,
        ("Neto", ("Bruto",), ("Descuento",)),
        decimal_comma=True,
        thousands=".",
        number_affixes=("Bs",),
        accounting_negatives=True,
    )
    assert (found.checked, found.mismatches, found.uncomparable) == (3, 2, 0)
    assert found.examples == ((1, "Bs 900,00", "1100.00"), (3, "Bs 5,00", "15.00"))
    # Without the options, the affixes and parentheses are text.
    (plain,) = sums(content, ("Neto", ("Bruto",), ("Descuento",)))
    assert (plain.uncomparable, plain.uncomparable_examples[0]) == (3, (1, "Neto", "Bs 900,00"))


def test_dates_booleans_and_huge_exponents_are_not_numbers() -> None:
    content = (
        "A;B;T\n"
        "05/10/2026;1;2\n"
        "1;true;2\n"
        "1;1e-1000;1\n"
        "1;1e999;1e999\n"  # three exponent digits are added (1e999 + 1 != 1e999)
        "1;1;2\n"
    )
    (found,) = sums(content, ("T", ("A", "B"), ()), date_order="dmy")
    assert found.uncomparable_examples == (
        (1, "A", "05/10/2026"),
        (2, "B", "true"),
        (3, "B", "1e-1000"),
    )
    assert (found.checked, found.uncomparable, found.mismatches) == (5, 3, 1)


def test_missing_parts_count_as_zero_and_missing_totals_are_skipped() -> None:
    content = "A;B;T\n;;0\n;;5\n  ;3;3\nN/D;n/d;\nn/d;2;N/d\n"
    (found,) = sums(content, ("T", ("A", "B"), ()), na_tokens=("n/d",), na_ignore_case=True)
    assert (found.checked, found.skipped, found.mismatches) == (3, 2, 1)
    assert found.examples == ((2, "5", "0"),)


def test_the_first_cell_that_is_not_a_number_is_named() -> None:
    (found,) = sums("A;B;T\nx;y;z\n1;y;z\n", ("T", ("A", "B"), ()))
    assert found.uncomparable_examples == ((1, "T", "z"), (2, "T", "z"))
    (only_parts,) = sums("A;B;T\nx;y;1\n", ("T", ("A", "B"), ()))
    assert only_parts.uncomparable_examples == ((1, "A", "x"),)


def test_examples_are_limited_to_top_n_and_counts_stay_exact() -> None:
    content = "A;T\n" + "".join(f"{i};{i + 1}\nx{i};{i}\n" for i in range(5))
    (found,) = sums(content, ("T", ("A",), ()), top_n=2)
    assert (found.mismatches, found.uncomparable) == (5, 5)
    assert found.examples == ((1, "1", "0"), (3, "2", "1"))
    assert found.uncomparable_examples == ((2, "A", "x0"), (4, "A", "x1"))
    (none,) = sums(content, ("T", ("A",), ()), top_n=0)
    assert (none.mismatches, none.examples, none.uncomparable_examples) == (5, (), ())


def test_row_numbers_continue_across_batches(write_csv: WriteCsv) -> None:
    rows = "".join(f"{i};{i}\n" for i in range(25_000))
    path = write_csv("A;T\n" + rows + "1;2\n")
    report = profile_file(path, delimiter=";", column_sums=[("T", ["A"], [])])
    assert (report.sums[0].checked, report.sums[0].examples) == (25_001, ((25_001, "2", "1"),))
    stopped = profile_file(path, delimiter=";", max_rows=25_000, column_sums=[("T", ["A"], [])])
    assert (stopped.sums[0].checked, stopped.sums[0].mismatches) == (25_000, 0)


def test_columns_left_out_by_columns_are_still_checked() -> None:
    assert invoice(columns=["Factura"]).mismatches == 1


def test_repeated_sums_give_one_profile_and_columns_are_shared() -> None:
    found = sums(
        DATA,
        INVOICE,
        ("Total", ["Subtotal", "IVA"], ["Descuento"]),  # type: ignore[arg-type]
        ("Total", ("Subtotal", "IVA"), ()),
        **READING,
    )
    assert [(s.subtract, s.mismatches) for s in found] == [(("Descuento",), 1), ((), 2)]
    assert found[1].examples == ((2, "1.120,00", "1130.00"), (3, "226,01", "226.00"))


def test_unknown_columns_are_skipped_in_the_profile() -> None:
    assert sums(DATA, ("Total", ("Subtotal", "Iva"), ())) == ()


def test_no_sums_no_profiles_and_build_report_measures_the_same(write_csv: WriteCsv) -> None:
    path = write_csv(DATA)
    assert profile_file(path, delimiter=";").sums == ()
    options = {**READING, "column_sums": [INVOICE], "sum_tolerance": "0.01"}
    streamed = profile_file(path, delimiter=";", **options)  # type: ignore[arg-type]
    loaded = build_report(read_table(path, delimiter=";"), **options)  # type: ignore[arg-type]
    assert streamed.sums == loaded.sums == (invoice(sum_tolerance="0.01"),)


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (("Total", (), ()), "needs at least one part"),
        (("Total", ("Total",), ()), "names the column 'Total' twice"),
        (("Total", ("A",), ("A",)), "names the column 'A' twice"),
        (("Total", ("A", ""), ()), "non-empty column names"),
        (("", ("A",), ()), "non-empty column names"),
        (("Total", "AB", ()), "lists of column names, not a text"),
        (("Total", ("A",), "B"), "lists of column names, not a text"),
        (("Total", (1,), ()), "non-empty column names"),
    ],
    ids=["no-parts", "total", "twice", "empty-part", "empty-total", "text", "text-sub", "int"],
)
def test_invalid_sums_are_refused_before_reading(
    spec: tuple[str, tuple[str, ...], tuple[str, ...]], message: str
) -> None:
    def rows() -> object:
        raise AssertionError("no row may be read")
        yield  # pragma: no cover

    with pytest.raises(ValueError, match=message):
        profile_rows(["Total", "A"], rows(), column_sums=[spec])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=message):
        column_sum(*spec)


@pytest.mark.parametrize(
    ("tolerance", "message"),
    [
        ("-0.01", "finite number >= 0"),
        ("nan", "finite number >= 0"),
        ("Infinity", "finite number >= 0"),
        ("abc", "must be a number"),
        ("", "must be a number"),
        (0.01, "not 0.01"),
        (True, "not True"),
        (None, "not None"),
    ],
)
def test_invalid_tolerances_are_refused(tolerance: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        check_sum_tolerance(tolerance)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=message):
        profile_rows(["T", "A"], [], column_sums=[("T", ["A"], [])], sum_tolerance=tolerance)  # type: ignore[arg-type]


@pytest.mark.parametrize("zero", ["0", "-0", "0.00", 0, Decimal("-0.0")])
def test_a_zero_tolerance_is_written_0(zero: object) -> None:
    assert str(check_sum_tolerance(zero)) == "0"  # type: ignore[arg-type]


def test_sums_match_an_independent_fraction_implementation() -> None:
    rng = random.Random(333)

    def text(value: Fraction) -> str:
        cents = round(value * 100)
        sign = "-" if cents < 0 else ""
        return f"{sign}{abs(cents) // 100},{abs(cents) % 100:02d}"

    lines = ["A;B;C;T"]
    expected = []
    for row in range(1, 2_001):
        a, b, c = (Fraction(rng.randint(-(10**8), 10**8), 100) for _ in range(3))
        total = a + b - c + rng.choice([Fraction(0)] * 3 + [Fraction(1, 100), Fraction(-3, 100)])
        lines.append(";".join(map(text, (a, b, c, total))))
        if total != a + b - c:
            expected.append(row)
    (found,) = sums("\n".join(lines), ("T", ("A", "B"), ("C",)), decimal_comma=True, top_n=10**4)
    assert [number for number, _, _ in found.examples] == expected
    assert found.mismatches == len(expected) > 0
    for number, total_text, added in found.examples:
        a, b, c = (Fraction(Decimal(v.replace(",", "."))) for v in lines[number].split(";")[:3])
        assert Fraction(Decimal(added)) == a + b - c
        assert total_text == lines[number].split(";")[3]


# --- the check ---------------------------------------------------------------


def report_of(write_csv: WriteCsv, *specs: object, **options: object) -> Report:
    return profile_file(
        write_csv(DATA),
        delimiter=";",
        column_sums=specs,  # type: ignore[arg-type]
        **{**READING, **options},  # type: ignore[arg-type]
    )


def test_evaluate_fails_and_describes(write_csv: WriteCsv) -> None:
    (check,) = evaluate(report_of(write_csv, INVOICE), column_sums=[INVOICE])
    assert check.check == CHECK_COLUMN_SUM
    assert (check.column, check.value, check.limit, check.passed) == (None, 2, 0, False)
    assert check.column_sum == INVOICE
    assert (check.checked, check.skipped, check.violations, check.uncomparable) == (5, 1, 1, 1)
    assert check.describe() == (
        "columns 'Total' = 'Subtotal' + 'IVA' - 'Descuento' fail in 2 of 5 checked rows: "
        '1 does not add up (data row 3: "226,01" but the parts add up to 226.00); '
        "1 cannot be added (data row 4: 'IVA' is \"exento\"); "
        "1 row with a missing total was skipped"
    )


def test_more_failing_rows_than_listed_end_with_an_ellipsis(write_csv: WriteCsv) -> None:
    path = write_csv("A;T\n1;2\n1;3\nx;1\ny;1\n;\n;\n")
    spec = ("T", ("A",), ())
    report = profile_file(path, delimiter=";", column_sums=[spec], top_n=1)
    (check,) = evaluate(report, column_sums=[spec])
    assert check.describe() == (
        "columns 'T' = 'A' fail in 4 of 4 checked rows: "
        '2 do not add up (data row 1: "2" but the parts add up to 1, ...); '
        "2 cannot be added (data row 3: 'A' is \"x\", ...); "
        "2 rows with a missing total were skipped"
    )
    (unlisted,) = evaluate(
        profile_file(path, delimiter=";", column_sums=[spec], top_n=0), column_sums=[spec]
    )
    assert unlisted.describe().startswith(
        "columns 'T' = 'A' fail in 4 of 4 checked rows: 2 do not add up; 2 cannot be added;"
    )


def test_subtracted_parts_tolerance_and_invisible_characters(write_csv: WriteCsv) -> None:
    path = write_csv("Haber;Saldo\n5;-5\n5;-4\n")
    spec = ("Saldo", (), ("Haber",))
    report = profile_file(path, delimiter=";", column_sums=[spec], sum_tolerance="0,5")
    (check,) = evaluate(report, column_sums=[spec])
    assert check.describe() == (
        "columns 'Saldo' = -'Haber' (tolerance 0.5) fail in 1 of 2 checked rows: "
        '1 does not add up (data row 2: "-4" but the parts add up to -5)'
    )
    padded = write_csv("A;T\n1;x​\n", name="padded.csv")
    (escaped,) = evaluate(
        profile_file(padded, delimiter=";", column_sums=[("T", ["A"], [])]),
        column_sums=[("T", ["A"], [])],
    )
    assert "'T' is \"x\\u200b\"" in escaped.describe()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (
            "A;B;T\n1;2;3\n0,5;0,5;1\n",
            "columns 'T' = 'A' + 'B' add up in all 2 checked rows",
        ),
        ("A;B;T\n1;2;3\n", "columns 'T' = 'A' + 'B' add up in the checked row"),
        (
            "A;B;T\n1;2;\n",
            "columns 'T' = 'A' + 'B' have no rows with a total to check; "
            "1 row with a missing total was skipped",
        ),
        ("A;B;T\n", "columns 'T' = 'A' + 'B' have no rows with a total to check"),
    ],
    ids=["all", "one", "skipped", "empty"],
)
def test_evaluate_passes(write_csv: WriteCsv, content: str, message: str) -> None:
    spec = ("T", ("A", "B"), ())
    report = profile_file(write_csv(content), delimiter=";", decimal_comma=True, column_sums=[spec])
    (check,) = evaluate(report, column_sums=[spec])
    assert (check.passed, check.value, check.describe()) == (True, 0, message)


def test_evaluate_needs_the_sum_in_the_report(write_csv: WriteCsv) -> None:
    with pytest.raises(ValueError, match="'Total' has a column_sum check but the report"):
        evaluate(report_of(write_csv), column_sums=[INVOICE])
    with pytest.raises(ValueError, match="names the column 'IVA' twice"):
        evaluate(report_of(write_csv), column_sums=[("Total", ["IVA"], ["IVA"])])


def test_unknown_columns_fail_as_required_columns(write_csv: WriteCsv) -> None:
    spec = ("Totl", ("Subtotal", " IVA"), ())
    checks = evaluate(report_of(write_csv, spec), column_sums=[spec])
    assert [(c.check, c.column, c.hint) for c in checks] == [
        (CHECK_REQUIRED_COLUMN, "Totl", ""),
        (CHECK_REQUIRED_COLUMN, " IVA", "IVA"),
    ]


def test_the_result_fields_default_to_empty() -> None:
    check = CheckResult(check="max_duplicates", column=None, limit=0, value=0, passed=True)
    assert (check.column_sum, check.tolerance) == (None, "")
    assert (check.mismatched_rows, check.unaddable_rows) == ((), ())


# --- command line ------------------------------------------------------------


def run(write_csv: WriteCsv, *args: str) -> int:
    return main(
        [str(write_csv(DATA)), "--delimiter", ";", "--decimal-comma", "--thousands", ".", *args]
    )


def test_cli_fails_with_exit_code_8(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run(
        write_csv,
        "--na",
        "s/d",
        "--column-sum",
        "Total=Subtotal,IVA,-Descuento",
        "--column-sum",
        " Total = Subtotal , IVA , - Descuento ",  # the same sum: one check
        "--column-sum",
        "Subtotal=Total,-IVA,Descuento",
    )
    out, err = capsys.readouterr()
    assert code == 8
    assert err.splitlines() == [
        "check failed: columns 'Total' = 'Subtotal' + 'IVA' - 'Descuento' fail in 2 of 5 "
        'checked rows: 1 does not add up (data row 3: "226,01" but the parts add up to '
        "226.00); 1 cannot be added (data row 4: 'IVA' is \"exento\"); 1 row with a missing "
        "total was skipped",
        "check failed: columns 'Subtotal' = 'Total' + 'Descuento' - 'IVA' fail in 3 of 6 "
        'checked rows: 2 do not add up (data row 3: "200,00" but the parts add up to 200.01; '
        'data row 5: "10,00" but the parts add up to -1.30); 1 cannot be added (data row 4: '
        "'IVA' is \"exento\")",
    ]
    assert "## Checks: FAILED (2 of 2 failed)" in out


def test_cli_tolerance_passes(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    code = run(
        write_csv,
        "--na",
        "s/d,exento",
        "--column-sum",
        "Total=Subtotal,IVA,-Descuento",
        "--sum-tolerance",
        "0,01",
    )
    out, err = capsys.readouterr()
    assert code == 0
    assert (
        "- pass: columns 'Total' = 'Subtotal' + 'IVA' - 'Descuento' (tolerance 0.01) add up in "
        "all 5 checked rows; 1 row with a missing total was skipped" in out
    )
    assert err == ""


def test_cli_json(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    code = run(
        write_csv,
        "--na",
        "s/d",
        "--column-sum",
        "Total=Subtotal,IVA,-Descuento",
        "--format",
        "json",
    )
    assert code == 8
    (check,) = json.loads(capsys.readouterr().out)["checks"]
    assert check == {
        "check": "column_sum",
        "column": None,
        "limit": 0,
        "value": 2,
        "passed": False,
        "total": "Total",
        "add": ["Subtotal", "IVA"],
        "subtract": ["Descuento"],
        "tolerance": "0",
        "checked": 5,
        "skipped": 1,
        "mismatches": 1,
        "uncomparable": 1,
        "mismatched_rows": [{"row": 3, "total": "226,01", "sum": "226.00"}],
        "uncomparable_rows": [{"row": 4, "column": "IVA", "value": "exento"}],
    }


def test_cli_total_may_contain_equals(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv("A;B=C\n1;2\n")
    assert main([str(path), "--delimiter", ";", "--column-sum", "B=C=A"]) == 8
    assert "columns 'B=C' = 'A' fail in 1 of 1 checked row" in capsys.readouterr().err


def test_without_the_option_reports_are_unchanged(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(write_csv, "--format", "json") == 0
    plain = capsys.readouterr().out
    assert "column_sum" not in plain and "tolerance" not in plain


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("Total", "use TOTAL=PART,PART,-PART"),
        ("Total=", "use TOTAL=PART,PART,-PART"),
        ("  =A", "use TOTAL=PART,PART,-PART"),
        ("Total=A,,B", "use TOTAL=PART,PART,-PART"),
        ("Total=A,-", "use TOTAL=PART,PART,-PART"),
        ("Total=A,- ", "use TOTAL=PART,PART,-PART"),
        ("Total=Total", "names the column 'Total' twice"),
        ("Total=A,-A", "names the column 'A' twice"),
    ],
    ids=["no-equals", "no-parts", "blank-total", "empty", "minus", "blank-minus", "total", "twice"],
)
def test_cli_usage_errors(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str], value: str, message: str
) -> None:
    with pytest.raises(SystemExit) as exc:
        run(write_csv, "--column-sum", value)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "argument --column-sum: invalid --column-sum value" in err and message in err


@pytest.mark.parametrize(
    ("value", "message"),
    [("-1", "finite number >= 0"), ("abc", "must be a number"), ("inf", "finite number >= 0")],
)
def test_cli_tolerance_errors(
    write_csv: WriteCsv, capsys: pytest.CaptureFixture[str], value: str, message: str
) -> None:
    with pytest.raises(SystemExit) as exc:
        run(write_csv, "--column-sum", "Total=Subtotal", "--sum-tolerance", value)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "argument --sum-tolerance: invalid --sum-tolerance value" in err and message in err


def test_cli_tolerance_needs_a_sum(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        run(write_csv, "--sum-tolerance", "0.01")
    assert exc.value.code == 2
    assert "--sum-tolerance needs --column-sum" in capsys.readouterr().err


def test_cli_unknown_column(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(write_csv, "--column-sum", "Total=Subtotal,Iva") == 8
    assert "required column 'Iva' is missing" in capsys.readouterr().err
