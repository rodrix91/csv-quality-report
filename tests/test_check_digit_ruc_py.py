"""Tests for the ``ruc-py`` (Paraguayan RUC) check-digit scheme (issue #343)."""

from __future__ import annotations

import itertools
import json
import random
from collections.abc import Callable
from pathlib import Path

import pytest

from csv_quality_report import evaluate
from csv_quality_report.checkdigits import valid_ruc, valid_ruc_py, validator
from csv_quality_report.cli import main
from csv_quality_report.profile import CheckDigitProfile, profile_file

WriteCsv = Callable[..., Path]

# Published examples of the DNIT (formerly SET) rule: a company RUC, a
# person's RUC (cédula plus check digit), a short cédula, and 8765432-6, the
# worked example of a widely copied implementation (sum 203, 203 % 11 = 5,
# 11 - 5 = 6). 80000035-8 has remainder 3, 80028061-0 has remainder 1.
VALID = ["80028061-0", "9991603", "2660-3", "8765432-6", "80000035-8", "80.028.061-0", "800280610"]

INVALID = [
    "80028061-1",  # wrong check digit
    "800532492",  # wrong check digit (published counterexample)
    "8",  # a check digit without a base
    "0",  # a check digit without a base (its empty base would have remainder 0)
    "",
    "-",
    "123456789-0",  # a 9-digit base: RUCs have at most 8 digits before the DV
    "80028061",  # a bare base, as DNIT's lists print it, without its DV
    "8002806A-0",  # only digits
    "8OO28061-0",  # letters O for zeros
    "80028061-٠",  # ARABIC-INDIC DIGIT ZERO
]


def textbook(digits: str) -> bool:
    """The DNIT rule as usually published, with its weights restarting after 11."""
    base, check = digits[:-1], digits[-1]
    total, weight = 0, 2
    for ch in reversed(base):
        if weight > 11:
            weight = 2
        total += int(ch) * weight
        weight += 1
    remainder = total % 11
    return str(11 - remainder if remainder > 1 else 0) == check and 1 <= len(base) <= 8


def random_valid(length: int, rng: random.Random) -> str:
    """A random valid Paraguayan RUC with ``length`` digits, check digit included."""
    base = "".join(rng.choice("0123456789") for _ in range(length - 1))
    return next(base + d for d in "0123456789" if valid_ruc_py(base + d))


# --- the scheme --------------------------------------------------------------------


def test_published_numbers_are_valid() -> None:
    assert all(valid_ruc_py(v) for v in VALID)
    assert all(validator("ruc-py")(v) for v in VALID)


def test_invalid_numbers() -> None:
    assert not any(valid_ruc_py(v) for v in INVALID)


def test_non_text_values_are_invalid() -> None:
    for value in (None, 800280610, 800280610.0, b"80028061-0"):
        assert not valid_ruc_py(value)  # type: ignore[arg-type]


def test_it_is_not_the_peruvian_ruc() -> None:
    # Different lengths and rules: neither scheme accepts the other's numbers.
    assert valid_ruc("20131312955") and not valid_ruc_py("20131312955")
    assert valid_ruc_py("80028061-0") and not valid_ruc("80028061-0")


def test_base_lengths() -> None:
    assert valid_ruc_py("1-9")  # 1 * 2 = 2, 11 - 2 = 9
    assert not valid_ruc_py("1-8")
    assert valid_ruc_py("5-1")  # 5 * 2 = 10, 11 - 10 = 1
    rng = random.Random(343)
    longest = random_valid(9, rng)
    assert valid_ruc_py(longest)
    assert not valid_ruc_py("0" + longest)  # a leading zero makes a 9-digit base


def test_remainders_zero_and_one_give_check_digit_zero() -> None:
    # 80028061 and 6 (6 * 2 = 12) have remainder 1; 0 has remainder 0.
    assert valid_ruc_py("80028061-0") and not valid_ruc_py("80028061-1")
    assert valid_ruc_py("6-0") and not valid_ruc_py("6-1")
    assert valid_ruc_py("0-0")  # remainder 0


def test_it_agrees_with_a_textbook_version() -> None:
    rng = random.Random("textbook-ruc-py")
    found = 0
    for _ in range(20_000):
        digits = "".join(rng.choice("0123456789") for _ in range(rng.randint(2, 10)))
        expected = textbook(digits)
        found += expected
        assert valid_ruc_py(digits) is expected, digits
    assert found > 500  # both outcomes were exercised


def _what_is_missed(values: list[str]) -> dict[str, set[str]]:
    """Check digits of the valid values a mutation of which is still valid, by kind."""
    missed: dict[str, set[str]] = {"substitution": set(), "check digit": set(), "swap": set()}
    missed["last swap"] = set()
    for value in values:
        last = len(value) - 1
        for i, ch in enumerate(value):
            for other in "0123456789":
                if other != ch and valid_ruc_py(value[:i] + other + value[i + 1 :]):
                    missed["check digit" if i == last else "substitution"].add(value[-1])
            if i < last and ch != value[i + 1]:
                if valid_ruc_py(value[:i] + value[i + 1] + ch + value[i + 2 :]):
                    missed["last swap" if i == last - 1 else "swap"].add(value[-1])
    return missed


def test_what_the_check_digit_catches_exhaustively_on_short_bases() -> None:
    # What the README states: a mistyped digit and a swap of two neighbouring
    # base digits are always caught unless the check digit is 0, which the
    # remainders 0 and 1 share; a mistyped check digit is always caught; a
    # swap of the check digit with the digit before it is not always caught.
    values = [
        base + d
        for length in range(1, 5)
        for base in map("".join, itertools.product("0123456789", repeat=length))
        for d in "0123456789"
        if valid_ruc_py(base + d)
    ]
    assert len(values) == 11_110  # one check digit per base of 1 to 4 digits
    missed = _what_is_missed(values)
    assert missed["substitution"] == {"0"}
    assert missed["swap"] == {"0"}
    assert missed["check digit"] == set()
    assert missed["last swap"] - {"0"}  # other check digits too


@pytest.mark.parametrize("length", [7, 8, 9])
def test_what_the_check_digit_catches_on_long_bases(length: int) -> None:
    rng = random.Random(f"ruc-py{length}")
    missed = _what_is_missed([random_valid(length, rng) for _ in range(1_500)])
    assert missed["substitution"] == {"0"}
    assert missed["swap"] == {"0"}
    assert missed["check digit"] == set()


def test_examples_of_what_is_missed() -> None:
    # 451 has remainder 0 and 541 remainder 1 (4 * 4 + 5 * 3 + 1 * 2 = 33 and
    # 5 * 4 + 4 * 3 + 1 * 2 = 34), so swapping its first two digits keeps DV 0.
    assert valid_ruc_py("451-0") and valid_ruc_py("541-0")
    # The check digit swapped with the digit before it, both valid.
    assert valid_ruc_py("508201110") and valid_ruc_py("508201101")


# --- through the profile and the command line --------------------------------------

DATA = (
    "Cliente;Ciudad;RUC\n"
    "Distribuidora Guaraní;Asunción;80028061-0\n"
    "Agro Itapúa;Encarnación;80028016-0\n"
    "Juan Benítez;Luque;2660-3\n"
    "Ferretería Central;Ciudad del Este;s/d\n"
)


def test_profile_counts_invalid_cells(write_csv: WriteCsv) -> None:
    report = profile_file(
        write_csv(DATA), delimiter=";", na_tokens=("s/d",), check_digits={"RUC": "ruc-py"}
    )
    assert report.check_digits == (
        CheckDigitProfile(column="RUC", scheme="ruc-py", invalid=1, examples=(("80028016-0", 1),)),
    )
    (check,) = evaluate(report, check_digits={"RUC": "ruc-py"})
    assert check.describe() == (
        "column 'RUC' has 1 cell that is not a valid Paraguayan RUC number: "
        '"80028016-0" in 1 cell'
    )


def test_cli(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(write_csv(DATA))
    args = [path, "--delimiter", "auto", "--na", "s/d", "--format", "json"]
    assert main([*args, "--check-digit", "RUC=ruc-py"]) == 8
    (check,) = json.loads(capsys.readouterr().out)["checks"]
    assert (check["column"], check["scheme"], check["value"], check["invalid"]) == (
        "RUC",
        "ruc-py",
        1,
        {"80028016-0": 1},
    )
    good = write_csv("RUC\n80028061-0\n 9991603 \n", name="good.csv")
    assert main([str(good), "--check-digit", "RUC=ruc-py"]) == 0
    assert "- pass: column 'RUC' has only valid Paraguayan RUC numbers" in capsys.readouterr().out
