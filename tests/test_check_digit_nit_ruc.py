"""Tests for the ``nit`` (Colombia) and ``ruc`` (Peru) check-digit schemes (issue #329)."""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from pathlib import Path

import pytest

from csv_quality_report import evaluate
from csv_quality_report.checkdigits import valid_nit, valid_ruc, validator
from csv_quality_report.cli import main
from csv_quality_report.profile import CheckDigitProfile, profile_file

WriteCsv = Callable[..., Path]

# Published numbers: DIAN, Bancolombia, Ecopetrol (remainder 1, check digit 1)
# and Éxito; SUNAT, Banco de Crédito (BCP) and Saga Falabella (11 - r = 10,
# written 0), as the companies print them on their invoices.
VALID_NIT = ["800.197.268-4", "890.903.938-8", "899.999.068-1", "890900608-9", "8001972684"]
VALID_RUC = ["20131312955", "20100047218", "20100070970", "20 100 047 218", "20-10004721-8"]

INVALID_NIT = [
    "800.197.268-5",  # wrong check digit
    "8",  # a check digit without a body
    "",
    "-",
    "1234567890123456-7",  # a 16-digit body: DIAN's weights cover 15
    "800.197.268-K",  # only digits
    "8OO.197.268-4",  # letters O for zeros
    "800.197.268-٤",  # ARABIC-INDIC DIGIT FOUR
]
INVALID_RUC = [
    "20131312954",  # wrong check digit
    "2013131295",  # 10 digits
    "201313129550",  # 12 digits
    "30131312951",  # right arithmetic (checked below), not a SUNAT prefix
    "2013131295A",
    "２0131312955",  # FULLWIDTH DIGIT TWO
]


def textbook_nit(digits: str) -> bool:
    """DIAN's rule as usually published: the digit is "01987654321"[sum % 11]."""
    primes = (3, 7, 13, 17, 19, 23, 29, 37, 41, 43, 47, 53, 59, 67, 71)
    body = digits[:-1]
    total = 0
    for position, ch in enumerate(reversed(body)):
        total += int(ch) * primes[position]
    return "01987654321"[total % 11] == digits[-1]


def textbook_ruc(digits: str) -> bool:
    """SUNAT's rule: 11 - sum % 11, with 10 -> 0 and 11 -> 1, and a known prefix."""
    if digits[:2] not in ("10", "15", "16", "17", "20"):
        return False
    total = sum(int(a) * int(b) for a, b in zip(digits[:10], "5432765432", strict=True))
    return {10: "0", 11: "1"}.get(11 - total % 11, str(11 - total % 11)) == digits[10]


def random_valid(scheme: str, length: int, rng: random.Random) -> str:
    """A random valid identifier of ``scheme`` with ``length`` digits."""
    while True:
        prefix = rng.choice(["10", "15", "16", "17", "20"]) if scheme == "ruc" else ""
        body = prefix + "".join(rng.choice("0123456789") for _ in range(length - 1 - len(prefix)))
        for check in "0123456789":
            if validator(scheme)(body + check):
                return body + check


# --- the schemes -----------------------------------------------------------------


def test_published_numbers_are_valid() -> None:
    assert all(valid_nit(v) for v in VALID_NIT)
    assert all(valid_ruc(v) for v in VALID_RUC)
    assert all(validator("nit")(v) for v in VALID_NIT)
    assert all(validator("ruc")(v) for v in VALID_RUC)


def test_invalid_numbers() -> None:
    assert not any(valid_nit(v) for v in INVALID_NIT)
    assert not any(valid_ruc(v) for v in INVALID_RUC)
    # The prefix is what rejects 30131312951: its arithmetic is right.
    total = sum(int(a) * int(b) for a, b in zip("3013131295", "5432765432", strict=True))
    assert (11 - total % 11) % 10 == 1


def test_non_text_values_are_invalid() -> None:
    for value in (None, 8001972684, 20131312955.0, b"20131312955"):
        assert not valid_nit(value)  # type: ignore[arg-type]
        assert not valid_ruc(value)  # type: ignore[arg-type]


def test_nit_body_lengths() -> None:
    # Bodies of 1 to 15 digits (old cédulas are short); the check digit is last.
    assert valid_nit("1-8")  # 1 * 3 = 3, 11 - 3 = 8
    assert not valid_nit("1-7")
    rng = random.Random(329)
    longest = random_valid("nit", 16, rng)
    assert valid_nit(longest) and len(longest) == 16
    assert not valid_nit("0" + longest)  # a leading zero adds a 16th body digit


def test_every_ruc_prefix_outside_sunats_is_invalid() -> None:
    for prefix in (f"{n:02d}" for n in range(100)):
        body = prefix + "13131295"
        valid = [d for d in "0123456789" if valid_ruc(body + d)]
        assert len(valid) == (prefix in ("10", "15", "16", "17", "20")), prefix


@pytest.mark.parametrize(("scheme", "textbook"), [("nit", textbook_nit), ("ruc", textbook_ruc)])
def test_the_schemes_agree_with_a_textbook_version(
    scheme: str, textbook: Callable[[str], bool]
) -> None:
    rng = random.Random(f"textbook-{scheme}")
    found = 0
    for _ in range(20_000):
        if scheme == "ruc":
            digits = rng.choice(["10", "15", "16", "17", "20", "30", "99"])
            digits += "".join(rng.choice("0123456789") for _ in range(9))
        else:
            digits = "".join(rng.choice("0123456789") for _ in range(rng.randint(2, 16)))
        expected = textbook(digits)
        found += expected
        assert validator(scheme)(digits) is expected, digits
    assert found > 500  # both outcomes were exercised


@pytest.mark.parametrize(("scheme", "length"), [("nit", 10), ("nit", 6), ("nit", 16), ("ruc", 11)])
def test_what_the_check_digit_catches(scheme: str, length: int) -> None:
    # What the README states, on random numbers: a mistyped digit and a swap
    # of two neighbouring digits before the check digit are always caught
    # unless the check digit is 1, which two remainders share (1 and 10 for
    # NIT, 0 and 10 for RUC); a mistyped check digit is always caught; a swap
    # of the check digit with the digit before it is not always caught.
    rng = random.Random(f"{scheme}{length}")
    missed_with: dict[str, set[str]] = {"substitution": set(), "swap": set(), "last swap": set()}
    for _ in range(600):
        value = random_valid(scheme, length, rng)
        for i, ch in enumerate(value):
            for other in "0123456789":
                if other != ch and validator(scheme)(value[:i] + other + value[i + 1 :]):
                    assert i < length - 1, (value, i, other)
                    missed_with["substitution"].add(value[-1])
            if i < length - 1 and ch != value[i + 1]:
                swapped = value[:i] + value[i + 1] + ch + value[i + 2 :]
                if validator(scheme)(swapped):
                    kind = "last swap" if i == length - 2 else "swap"
                    missed_with[kind].add(value[-1])
    assert missed_with["substitution"] == {"1"}
    assert missed_with["swap"] == {"1"}
    assert missed_with["last swap"] - {"1"}  # other check digits too


def test_examples_of_what_is_missed() -> None:
    # 899.999.068-1 has the check digit 1 (remainder 1); a mistyped last body
    # digit, 899.999.060-1, gives remainder 10, which is also written 1.
    assert valid_nit("899.999.068-1") and valid_nit("899.999.060-1")
    # The last body digit and the check digit swapped, both valid (check
    # digit 2 and 1).
    assert valid_ruc("20100000912") and valid_ruc("20100000921")


# --- through the profile and the command line --------------------------------------

DATA = (
    "Proveedor;País;RUC;NIT\n"
    "Alicorp;PE;20100055237;\n"
    "Molitalia;PE;20100035121;\n"
    "Textil Andina;PE;20131312954;\n"
    "Café Huila;CO;;900.123.456-7\n"
    "Bancolombia;CO;;890.903.938-8\n"
    "Lácteos Sur;PE;s/d;\n"
)


def test_profile_counts_invalid_cells(write_csv: WriteCsv) -> None:
    schemes = {"RUC": "ruc", "NIT": "nit"}
    report = profile_file(write_csv(DATA), delimiter=";", na_tokens=("s/d",), check_digits=schemes)
    assert report.check_digits == (
        CheckDigitProfile(column="RUC", scheme="ruc", invalid=1, examples=(("20131312954", 1),)),
        CheckDigitProfile(column="NIT", scheme="nit", invalid=1, examples=(("900.123.456-7", 1),)),
    )
    ruc, nit = evaluate(report, check_digits=schemes)
    assert ruc.describe() == (
        "column 'RUC' has 1 cell that is not a valid RUC number: \"20131312954\" in 1 cell"
    )
    assert nit.describe() == (
        "column 'NIT' has 1 cell that is not a valid NIT number: \"900.123.456-7\" in 1 cell"
    )


def test_cli(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(write_csv(DATA))
    args = [path, "--delimiter", "auto", "--na", "s/d", "--format", "json"]
    assert main([*args, "--check-digit", "RUC=ruc", "--check-digit", "NIT=nit"]) == 8
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert [(c["column"], c["scheme"], c["value"], c["invalid"]) for c in checks] == [
        ("RUC", "ruc", 1, {"20131312954": 1}),
        ("NIT", "nit", 1, {"900.123.456-7": 1}),
    ]
    good = write_csv("RUC;NIT\n20100047218;899999068-1\n10456789019;\n", name="good.csv")
    args = [str(good), "--delimiter", ";", "--check-digit", "RUC=ruc", "--check-digit", "NIT=nit"]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "- pass: column 'RUC' has only valid RUC numbers" in out
    assert "- pass: column 'NIT' has only valid NIT numbers" in out
