"""Tests for the ``nif-es`` (Spanish NIF) check-digit scheme (issue #349)."""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from pathlib import Path

import pytest

from csv_quality_report import evaluate
from csv_quality_report.checkdigits import valid_nif_es, validator
from csv_quality_report.cli import main
from csv_quality_report.profile import CheckDigitProfile, profile_file

WriteCsv = Callable[..., Path]

LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"

# 12345678Z, X1234567L, Y1234567X and B12345674 are the usual worked examples of
# the DNI, NIE and CIF rules; J99216582 and A13 585 625 are published examples of
# python-stdnum's es.cif module; the others are the same rules on other numbers.
VALID = [
    "12345678Z",
    "12345678-z",  # either case, separators ignored
    "12345679S",
    "00000001R",
    "X1234567L",
    "x-1234567-l",
    "Y1234567X",
    "Z1234567R",
    "K1234567L",  # K, L and M take the letter of the 7 digits
    "L1234567L",
    "M1234567L",
    "B12345674",  # entity, control digit
    "B1234567D",  # the same entity, control letter (D for 4)
    "J99216582",
    "A13 585 625",
    "Q2876031B",
    "Q28760312",  # the same entity, the digit of B
    "P0800000B",
    "W0000000J",
]

INVALID = [
    "12345678A",  # wrong letter
    "12345687Z",  # swapped digits
    "X1234567T",  # wrong letter
    "B12345675",  # wrong control digit
    "B1234567E",  # wrong control letter
    "1234567L",  # 8 characters (a DNI that lost its leading zero)
    "012345678Z",  # 10 characters
    "123456789",  # a digit in place of the letter
    "I12345674",  # I, O, T, ... start no NIF
    "O1234567L",
    "T1234567L",
    "12345678Ñ",
    "1234567٨Z",  # ARABIC-INDIC DIGIT EIGHT
    "1234567８Z",  # FULLWIDTH DIGIT EIGHT
    "12345679ſ",  # LATIN SMALL LETTER LONG S, which str.upper() turns into S (12345679S)
    "12A45678Z",  # a letter among the digits
    "ESB12345674",  # the ES prefix of the EU VAT number is not stripped
    "00000000T",  # all zeros: a placeholder, never issued
    "X0000000T",
    "K0000000T",
    "",
    "-",
]


def textbook(value: str) -> bool:
    """AEAT's rules as usually published, written independently of the scheme."""
    value = value.upper()
    if len(value) != 9 or not value[1:8].isdecimal() or not value.isascii():
        return False
    head, body, tail = value[0], value[1:8], value[8]
    if head in "0123456789XYZKLM":
        number = {"X": "0", "Y": "1", "Z": "2", "K": "", "L": "", "M": ""}.get(head, head) + body
        return int(number) > 0 and tail == LETTERS[int(number) % 23]
    if head not in "ABCDEFGHJNPQRSUVW":
        return False
    odd = 0
    for d in body[0::2]:
        doubled = 2 * int(d)
        odd += doubled // 10 + doubled % 10
    even = int(body[1]) + int(body[3]) + int(body[5])
    unit = (odd + even) % 10
    digit = 0 if unit == 0 else 10 - unit
    return tail == str(digit) or tail == "JABCDEFGHI"[digit]


def random_valid(rng: random.Random, head: str) -> str:
    """A random valid NIF whose first character is drawn from ``head``."""
    while True:
        first = rng.choice(head)
        body = first + "".join(rng.choice("0123456789") for _ in range(7))
        for tail in LETTERS + "0123456789J":
            if valid_nif_es(body + tail):
                return body + tail


# --- the scheme --------------------------------------------------------------------


def test_published_numbers_are_valid() -> None:
    assert all(valid_nif_es(v) for v in VALID)
    assert all(validator("nif-es")(v) for v in VALID)


@pytest.mark.parametrize("value", INVALID)
def test_invalid_numbers(value: str) -> None:
    assert not valid_nif_es(value)


def test_non_text_values_are_invalid() -> None:
    for value in (None, 12345678, 12345678.0, b"12345678Z"):
        assert not valid_nif_es(value)  # type: ignore[arg-type]


def test_it_agrees_with_a_textbook_version() -> None:
    rng = random.Random("textbook-nif-es")
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    found = 0
    for _ in range(40_000):
        head = rng.choice(alphabet)
        body = "".join(rng.choice("0123456789") for _ in range(rng.choice((6, 7, 7, 7, 8))))
        value = head + body + rng.choice(alphabet)
        expected = textbook(value)
        found += expected
        assert valid_nif_es(value) is expected, value
    assert found > 400  # both outcomes were exercised


def test_every_person_number_has_one_control_letter() -> None:
    rng = random.Random("nif-es-persons")
    for _ in range(2_000):
        body = rng.choice("0123456789XYZKLM") + "".join(rng.choice("0123456789") for _ in range(7))
        candidates = [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" if valid_nif_es(body + c)]
        assert len(candidates) == 1, body  # zeros alone have none, see INVALID


def test_entity_control_digit_or_letter() -> None:
    # Every entity letter accepts the Luhn digit and its letter, and nothing else.
    rng = random.Random("nif-es-entities")
    for _ in range(2_000):
        body = rng.choice("ABCDEFGHJNPQRSUVW") + "".join(rng.choice("0123456789") for _ in range(7))
        candidates = [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" if valid_nif_es(body + c)]
        digit, letter = sorted(candidates)
        assert "JABCDEFGHI"[int(digit)] == letter, body


def test_every_mistyped_digit_and_neighbour_swap_is_caught() -> None:
    # What the README states: modulo 23 catches every mistyped digit and every
    # swap of neighbouring digits of a person's number (23 is prime and divides
    # neither d * 10**k nor 9 * d * 10**k for d from 1 to 9); Luhn catches every
    # mistyped digit and every swap of an entity's digits but 09 and 90.
    rng = random.Random("nif-es-mutations")
    values = [random_valid(rng, "0123456789XYZKLM") for _ in range(1_500)]
    values += [random_valid(rng, "ABCDEFGHJNPQRSUVW") for _ in range(1_500)]
    for value in values:
        for i in range(1, 8):
            for other in "0123456789":
                if other != value[i]:
                    assert not valid_nif_es(value[:i] + other + value[i + 1 :]), (value, i)
        for i in range(8):
            pair = value[i : i + 2]
            if pair[0] == pair[1] or not pair.isdigit():
                continue
            swapped = value[:i] + pair[::-1] + value[i + 2 :]
            entity = not value[0].isdigit() and value[0] not in "XYZKLM"
            if entity and pair in ("09", "90"):
                assert valid_nif_es(swapped), value  # the Luhn blind spot, as documented
            else:
                assert not valid_nif_es(swapped), (value, i)


def test_documented_blind_spots() -> None:
    # X stands for a leading 0 and K, L, M for nothing, so they share a letter;
    # an entity's first letter only names the kind of entity.
    assert all(map(valid_nif_es, ("01234567L", "X1234567L", "K1234567L")))
    assert valid_nif_es("B12345674") and valid_nif_es("A12345674")
    assert valid_nif_es("B10945673") and valid_nif_es("B19045673")


# --- through the profile and the command line --------------------------------------

DATA = (
    "Cliente;Provincia;NIF\n"
    "Distribuciones Levante S.L.;Valencia;B12345674\n"
    "María López García;Madrid;12345678Z\n"
    "Transportes del Norte S.A.;Bizkaia;A12345675\n"
    "Jan Kowalski;Málaga;X1234567L\n"
    "Sin dato;Sevilla;s/d\n"
)


def test_profile_counts_invalid_cells(write_csv: WriteCsv) -> None:
    report = profile_file(
        write_csv(DATA), delimiter=";", na_tokens=("s/d",), check_digits={"NIF": "nif-es"}
    )
    assert report.check_digits == (
        CheckDigitProfile(column="NIF", scheme="nif-es", invalid=1, examples=(("A12345675", 1),)),
    )
    (check,) = evaluate(report, check_digits={"NIF": "nif-es"})
    assert check.describe() == (
        "column 'NIF' has 1 cell that is not a valid Spanish NIF number: \"A12345675\" in 1 cell"
    )


def test_cli(write_csv: WriteCsv, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(write_csv(DATA))
    args = [path, "--delimiter", "auto", "--na", "s/d", "--format", "json"]
    assert main([*args, "--check-digit", "NIF=nif-es"]) == 8
    (check,) = json.loads(capsys.readouterr().out)["checks"]
    assert (check["column"], check["scheme"], check["value"], check["invalid"]) == (
        "NIF",
        "nif-es",
        1,
        {"A12345675": 1},
    )
    good = write_csv("NIF\n12345678Z\n b-1234567-4 \n", name="good.csv")
    assert main([str(good), "--check-digit", "NIF=nif-es"]) == 0
    assert "- pass: column 'NIF' has only valid Spanish NIF numbers" in capsys.readouterr().out
