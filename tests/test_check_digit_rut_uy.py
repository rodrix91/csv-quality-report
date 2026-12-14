"""Tests for the ``rut-uy`` (Uruguayan RUT) check-digit scheme (issue #345)."""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from pathlib import Path

import pytest

from csv_quality_report import evaluate
from csv_quality_report.checkdigits import valid_rut, valid_rut_uy, validator
from csv_quality_report.cli import main
from csv_quality_report.profile import CheckDigitProfile, profile_file

WriteCsv = Callable[..., Path]

WEIGHTS = (4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)

# 21-100342-001-7 and 21 140634 001 1 are the published examples of python-stdnum's
# uy.rut module; the others are the same numbers with other separators.
VALID = ["21-100342-001-7", "211003420017", "21 140634 001 1", "21.140634.001-1", "211406340011"]

INVALID = [
    "211003420018",  # wrong check digit
    "210303670014",  # wrong check digit (published counterexample)
    "21100342001",  # 11 digits
    "2110034200170",  # 13 digits
    "211003420025",  # 002 instead of 001, with the check digit its arithmetic gives
    "21100342001A",  # only digits
    "2110O3420017",  # letter O for a zero
    "21100342001٧",  # ARABIC-INDIC DIGIT SEVEN
    "UY211003420017",  # the country prefix is not stripped
    "",
    "-",
]


def textbook(digits: str) -> bool:
    """The DGI rule as usually published: 11 - (sum % 11), invalid when it is 10, 0 for 11."""
    if len(digits) != 12 or digits[8:11] != "001":
        return False
    total = sum(int(d) * w for d, w in zip(digits[:11], WEIGHTS, strict=True))
    check = 11 - total % 11
    if check == 10:
        return False
    return (0 if check == 11 else check) == int(digits[11])


def random_valid(rng: random.Random) -> str:
    """A random valid Uruguayan RUT."""
    while True:
        base = "".join(rng.choice("0123456789") for _ in range(8)) + "001"
        for d in "0123456789":
            if valid_rut_uy(base + d):
                return base + d


# --- the scheme --------------------------------------------------------------------


def test_published_numbers_are_valid() -> None:
    assert all(valid_rut_uy(v) for v in VALID)
    assert all(validator("rut-uy")(v) for v in VALID)


def test_invalid_numbers() -> None:
    assert not any(valid_rut_uy(v) for v in INVALID)


def test_non_text_values_are_invalid() -> None:
    for value in (None, 211003420017, 211003420017.0, b"211003420017"):
        assert not valid_rut_uy(value)  # type: ignore[arg-type]


def test_it_is_not_the_chilean_rut() -> None:
    assert valid_rut("12.345.678-5") and not valid_rut_uy("12.345.678-5")
    assert valid_rut_uy("211003420017") and not valid_rut("211003420017")


def test_a_remainder_that_needs_10_has_no_valid_number() -> None:
    # DGI issues no number whose 11 digits need the check digit 10: all ten
    # candidates are rejected, while any other base has exactly one.
    rng = random.Random("rut-uy-10")
    found = 0
    for _ in range(2_000):
        base = "".join(rng.choice("0123456789") for _ in range(8)) + "001"
        total = sum(int(d) * w for d, w in zip(base, WEIGHTS, strict=True))
        if -total % 11 == 10:
            found += 1
            assert not any(valid_rut_uy(base + d) for d in "0123456789"), base
        else:
            assert sum(valid_rut_uy(base + d) for d in "0123456789") == 1, base
    assert found > 100  # both kinds of base were exercised


def test_it_agrees_with_a_textbook_version() -> None:
    rng = random.Random("textbook-rut-uy")
    found = 0
    for _ in range(20_000):
        digits = "".join(rng.choice("0123456789") for _ in range(rng.randint(11, 13)))
        if rng.random() < 0.8:
            digits = digits[:8] + "001" + digits[11:]
        expected = textbook(digits)
        found += expected
        assert valid_rut_uy(digits) is expected, digits
    assert found > 300  # both outcomes were exercised (about 1 in 40 is valid)


def test_every_mistyped_digit_and_neighbour_swap_is_caught() -> None:
    # What the README states: the weights 4, 3, 2, 9, ..., 2 and the check
    # digit's own weight 1 are all different from their neighbours and none is
    # 0 modulo 11, and the remainder 10 is not folded into another digit.
    rng = random.Random("rut-uy-mutations")
    for value in (random_valid(rng) for _ in range(2_000)):
        for i, ch in enumerate(value):
            for other in "0123456789":
                if other != ch:
                    assert not valid_rut_uy(value[:i] + other + value[i + 1 :]), (value, i)
            if i < len(value) - 1 and ch != value[i + 1]:
                assert not valid_rut_uy(value[:i] + value[i + 1] + ch + value[i + 2 :]), (value, i)


# --- through the profile and the command line --------------------------------------

DATA = (
    "Proveedor;Ciudad;RUT\n"
    "Frigorífico del Este S.A.;Montevideo;21-100342-001-7\n"
    "Lácteos Colonia S.R.L.;Colonia;21-140634-001-2\n"
    "Transportes Salto;Salto;211406340011\n"
    "Granja Canelones;Canelones;s/d\n"
)


def test_profile_counts_invalid_cells(write_csv: WriteCsv) -> None:
    report = profile_file(
        write_csv(DATA), delimiter=";", na_tokens=("s/d",), check_digits={"RUT": "rut-uy"}
    )
    assert report.check_digits == (
        CheckDigitProfile(
            column="RUT", scheme="rut-uy", invalid=1, examples=(("21-140634-001-2", 1),)
        ),
    )
    (check,) = evaluate(report, check_digits={"RUT": "rut-uy"})
    assert check.describe() == (
        "column 'RUT' has 1 cell that is not a valid Uruguayan RUT number: "
        '"21-140634-001-2" in 1 cell'
    )


def test_cli(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(write_csv(DATA))
    args = [path, "--delimiter", "auto", "--na", "s/d", "--format", "json"]
    assert main([*args, "--check-digit", "RUT=rut-uy"]) == 8
    (check,) = json.loads(capsys.readouterr().out)["checks"]
    assert (check["column"], check["scheme"], check["value"], check["invalid"]) == (
        "RUT",
        "rut-uy",
        1,
        {"21-140634-001-2": 1},
    )
    good = write_csv("RUT\n211003420017\n 21 140634 001 1 \n", name="good.csv")
    assert main([str(good), "--check-digit", "RUT=rut-uy"]) == 0
    assert "- pass: column 'RUT' has only valid Uruguayan RUT numbers" in capsys.readouterr().out
