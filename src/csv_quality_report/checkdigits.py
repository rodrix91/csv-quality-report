"""Check-digit validation of identifiers (``--check-digit``).

A tax id or a barcode with a mistyped or swapped digit still has the right
format, so ``--pattern`` accepts it; its check digit does not match. Each
scheme here takes one value, as the report counts it (stripped of surrounding
whitespace), and says whether it is a valid identifier of that kind:

- ``cuit``: Argentine CUIT and CUIL, 11 digits, modulo 11 with the weights
  5, 4, 3, 2, 7, 6, 5, 4, 3, 2. A remainder that would need the check digit
  10 has no valid number (AFIP assigns another prefix instead).
- ``rut``: Chilean RUT and RUN, a body of 1 to 8 digits and a check digit
  ``0``-``9`` or ``K`` (either case), modulo 11 with the weights 2 to 7
  repeated from the right.
- ``cpf``: Brazilian CPF, 11 digits with two modulo-11 check digits.
- ``cnpj``: Brazilian CNPJ, 14 characters with two modulo-11 check digits.
  The first 12 may be digits or uppercase letters (the alphanumeric CNPJ the
  Receita Federal issues since July 2026), each worth its ASCII code minus
  48; the last 2 are digits.
- ``gtin``: GS1 barcodes (EAN-8, UPC-A, EAN-13 and GTIN-14), 8, 12, 13 or
  14 digits, modulo 10 with the weights 3 and 1 from the right.
- ``nit``: Colombian NIT, a body of 1 to 15 digits followed by its check
  digit, modulo 11 with DIAN's weights 3, 7, 13, 17, 19, 23, 29, 37, 41, 43,
  47, 53, 59, 67, 71 from the right of the body; a remainder of 0 or 1 is the
  check digit itself, any other ``r`` gives ``11 - r``.
- ``ruc``: Peruvian RUC, 11 digits whose first two are a SUNAT taxpayer
  prefix (``10``, ``15``, ``16``, ``17`` or ``20``), modulo 11 with the
  weights 5, 4, 3, 2, 7, 6, 5, 4, 3, 2; the check digit is ``11 - sum % 11``,
  written ``0`` for 10 and ``1`` for 11.
- ``ruc-py``: Paraguayan RUC (DNIT, formerly SET), a base of 1 to 8 digits
  (a person's cédula number, or a company's number from 80000000) followed by
  its check digit, modulo 11 with the weights 2, 3, 4, ... from the right of
  the base; a remainder ``r`` above 1 gives ``11 - r``, and 0 or 1 give 0.
  An 8-digit base needs the weights 2 to 9 only, so DNIT's restart of the
  weights after 11 never applies.
- ``rut-uy``: Uruguayan RUT (DGI), 12 digits: 2 digits, a 6-digit sequence
  number, ``001`` and the check digit, modulo 11 with the weights 4, 3, 2, 9,
  8, 7, 6, 5, 4, 3, 2; the check digit is ``-sum % 11``, and a result of 10
  has no valid number. The first two digits are not checked against DGI's
  list of registration types, which grows.
- ``nif-es``: Spanish NIF (AEAT), 9 characters in one of three layouts, the
  letters in either case. A DNI is 8 digits and a control letter, the letter
  of ``TRWAGMYFPDXBNJZSQVHLCKE`` at the number modulo 23; an NIE (foreigners)
  is ``X``, ``Y`` or ``Z``, 7 digits and the control letter of the 8-digit
  number that starts with 0, 1 or 2 in their place; the NIF of people
  without a DNI or an NIE is ``K``, ``L`` or ``M``, 7 digits and the control
  letter of those 7 digits. The NIF of an entity (formerly CIF) is a letter
  of ``ABCDEFGHJNPQRSUVW``, 7 digits and a control character: the Luhn check
  digit of the 7 digits, or the letter of ``JABCDEFGHI`` at that digit.
  Either form is accepted for every entity letter, since the published
  rules on which letter takes which form disagree. A DNI, NIE or K, L, M
  number of all zeros (``00000000T``, a common placeholder) is not issued.

The separators ``.``, ``-``, ``/`` and spaces are ignored wherever they
appear, so ``30-71000001-4``, ``30710000014`` and ``12.345.678-5`` are read
as written by hand or by an ERP; ``--pattern`` is the gate for a required
layout. CPF and CNPJ numbers made of one repeated digit (``111.111.111-11``)
pass the arithmetic but are not issued, so they are invalid.
"""

from __future__ import annotations

from collections.abc import Callable
from operator import mul

_SEPARATORS = str.maketrans("", "", ".-/ ")
_DIGITS = frozenset("0123456789")
_CNPJ_BASE = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _compact(value: str) -> str:
    """Remove allowed separators; treat malformed non-text identifiers as invalid.

    Public validators also receive direct Python calls, including nullable
    values from dataframes. Such values cannot be identifiers and must return
    False instead of failing with AttributeError or TypeError.
    """
    if not isinstance(value, str):
        return ""
    return value.translate(_SEPARATORS)


def _all_digits(text: str) -> bool:
    """Whether ``text`` is made only of the ASCII digits 0-9 (``str.isdigit`` takes more)."""
    return _DIGITS.issuperset(text)


def _weighted(values: list[int], weights: list[int]) -> int:
    return sum(v * w for v, w in zip(values, weights, strict=True))


def _brazil_digit(values: list[int], weights: list[int]) -> int:
    """The modulo-11 check digit of CPF and CNPJ: 0 for a remainder below 2."""
    remainder = _weighted(values, weights) % 11
    return 0 if remainder < 2 else 11 - remainder


def valid_cuit(value: str) -> bool:
    """Whether ``value`` is an Argentine CUIT or CUIL with a matching check digit."""
    text = _compact(value)
    if len(text) != 11 or not _all_digits(text):
        return False
    digits = [int(ch) for ch in text]
    check = 11 - _weighted(digits[:10], [5, 4, 3, 2, 7, 6, 5, 4, 3, 2]) % 11
    # 11 means 0; 10 matches no digit, so such a number is never valid.
    return (0 if check == 11 else check) == digits[10]


def valid_rut(value: str) -> bool:
    """Whether ``value`` is a Chilean RUT or RUN with a matching check digit."""
    text = _compact(value).upper()
    body, check = text[:-1], text[-1:]
    if not 1 <= len(body) <= 8 or not _all_digits(body):
        return False
    weights = [2, 3, 4, 5, 6, 7] * 2
    total = _weighted([int(ch) for ch in reversed(body)], weights[: len(body)])
    expected = 11 - total % 11
    return check == {11: "0", 10: "K"}.get(expected, str(expected))


def valid_cpf(value: str) -> bool:
    """Whether ``value`` is a Brazilian CPF with matching check digits."""
    text = _compact(value)
    if len(text) != 11 or not _all_digits(text) or len(set(text)) == 1:
        return False
    digits = [int(ch) for ch in text]
    # The CPF rule is 11 - (sum % 11), 0 when that is 10 or 11: the same as
    # the CNPJ rule, so both use _brazil_digit.
    first = _brazil_digit(digits[:9], list(range(10, 1, -1)))
    second = _brazil_digit(digits[:10], list(range(11, 1, -1)))
    return digits[9:] == [first, second]


def valid_cnpj(value: str) -> bool:
    """Whether ``value`` is a numeric or alphanumeric Brazilian CNPJ with matching check digits."""
    text = _compact(value)
    if len(text) != 14 or not _CNPJ_BASE.issuperset(text[:12]) or not _all_digits(text[12:]):
        return False
    if len(set(text)) == 1:
        return False
    values = [ord(ch) - 48 for ch in text]
    first = _brazil_digit(values[:12], [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    second = _brazil_digit(values[:13], [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    return values[12:] == [first, second]


def valid_gtin(value: str) -> bool:
    """Whether ``value`` is a GS1 barcode number (EAN-8, UPC-A, EAN-13, GTIN-14)."""
    text = _compact(value)
    if len(text) not in (8, 12, 13, 14) or not _all_digits(text):
        return False
    # From the right, the digit before the check digit weighs 3, the next 1, ...
    total = 3 * sum(map(int, text[-2::-2])) + sum(map(int, text[-3::-2]))
    return -total % 10 == int(text[-1])


# DIAN's weights, applied from the digit before the check digit leftwards.
_NIT_WEIGHTS = (3, 7, 13, 17, 19, 23, 29, 37, 41, 43, 47, 53, 59, 67, 71)
_RUC_WEIGHTS = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
# SUNAT's taxpayer prefixes: 10 people, 15 and 17 people without a DNI or
# foreigners, 16 the historical one, 20 companies.
_RUC_PREFIXES = frozenset({"10", "15", "16", "17", "20"})


def valid_nit(value: str) -> bool:
    """Whether ``value`` is a Colombian NIT whose last digit is its check digit."""
    text = _compact(value)
    # A body of 1 to 15 digits (DIAN's weights cover 15), then the check digit.
    if not 2 <= len(text) <= len(_NIT_WEIGHTS) + 1 or not _all_digits(text):
        return False
    remainder: int = sum(map(mul, map(int, text[-2::-1]), _NIT_WEIGHTS)) % 11
    return (remainder if remainder < 2 else 11 - remainder) == int(text[-1])


def valid_ruc(value: str) -> bool:
    """Whether ``value`` is a Peruvian RUC with a SUNAT prefix and a matching check digit."""
    text = _compact(value)
    if len(text) != 11 or not _all_digits(text) or text[:2] not in _RUC_PREFIXES:
        return False
    total: int = sum(map(mul, map(int, text[:10]), _RUC_WEIGHTS))
    # 11 - r is 1 to 11; 10 is written 0 and 11 is written 1.
    return (11 - total % 11) % 10 == int(text[10])


def valid_ruc_py(value: str) -> bool:
    """Whether ``value`` is a Paraguayan RUC whose last digit is its check digit."""
    text = _compact(value)
    # A base of 1 to 8 digits (a cédula or a company number), then the check digit.
    if not 2 <= len(text) <= 9 or not _all_digits(text):
        return False
    remainder: int = sum(map(mul, map(int, text[-2::-1]), range(2, 10))) % 11
    return (0 if remainder < 2 else 11 - remainder) == int(text[-1])


_RUT_UY_WEIGHTS = (4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)


def valid_rut_uy(value: str) -> bool:
    """Whether ``value`` is a Uruguayan RUT with ``001`` and a matching check digit."""
    text = _compact(value)
    if len(text) != 12 or not _all_digits(text) or text[8:11] != "001":
        return False
    # -sum % 11 is 0 to 10; 10 is never a check digit.
    total: int = sum(map(mul, map(int, text[:11]), _RUT_UY_WEIGHTS))
    return -total % 11 == int(text[11])


_NIF_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"
# What the first letter of a person's NIF stands for in the number: the NIE's
# X, Y and Z are the digits 0, 1 and 2; K, L and M are left out.
_NIF_PREFIXES = {"X": "0", "Y": "1", "Z": "2", "K": "", "L": "", "M": ""}
_CIF_LETTERS = frozenset("ABCDEFGHJNPQRSUVW")


def valid_nif_es(value: str) -> bool:
    """Whether ``value`` is a Spanish NIF (DNI, NIE or entity) with a matching control character."""
    text = _compact(value)
    # ASCII first: str.upper() turns some other letters into ASCII ones ("ſ" into "S").
    if len(text) != 9 or not text.isascii():
        return False
    text = text.upper()
    first, digits, control = text[0], text[1:8], text[8]
    if not _all_digits(digits):
        return False
    if _all_digits(first) or first in _NIF_PREFIXES:
        number = int(_NIF_PREFIXES.get(first, first) + digits)
        return number != 0 and control == _NIF_LETTERS[number % 23]
    if first not in _CIF_LETTERS:
        return False
    # Luhn over the 7 digits: the 1st, 3rd, 5th and 7th are doubled.
    total = sum(sum(divmod(2 * int(d), 10)) for d in digits[::2]) + sum(map(int, digits[1::2]))
    check = -total % 10
    return control in (str(check), "JABCDEFGHI"[check])


# Scheme name -> (validator, name used in messages).
SCHEMES: dict[str, tuple[Callable[[str], bool], str]] = {
    "cuit": (valid_cuit, "CUIT"),
    "rut": (valid_rut, "RUT"),
    "cpf": (valid_cpf, "CPF"),
    "cnpj": (valid_cnpj, "CNPJ"),
    "gtin": (valid_gtin, "GTIN"),
    "nit": (valid_nit, "NIT"),
    "ruc": (valid_ruc, "RUC"),
    "ruc-py": (valid_ruc_py, "Paraguayan RUC"),
    "rut-uy": (valid_rut_uy, "Uruguayan RUT"),
    "nif-es": (valid_nif_es, "Spanish NIF"),
}


def _scheme_error_label(value: object) -> str:
    """Keep untrusted scheme arguments short and safe for terminal/CI errors.

    Never call repr() on arbitrary non-string objects, whose user-defined
    methods may execute code or emit unbounded diagnostic text.
    """
    if not isinstance(value, str):
        return "<non-string>"
    # Slice before quoting to avoid allocating the representation of a
    # multi-megabyte input. repr() escapes newline and bidi/terminal controls.
    clipped = repr(value[:120])
    if len(clipped) > 180:
        return clipped[:180] + " [truncated]"
    return clipped + (" [truncated]" if len(value) > 120 else "")


def check_scheme(scheme: str) -> str:
    """``scheme`` if it names a known scheme; ``ValueError`` naming the known ones otherwise."""
    if not isinstance(scheme, str) or scheme not in SCHEMES:
        known = ", ".join(SCHEMES)
        raise ValueError(
            f"unknown check-digit scheme {_scheme_error_label(scheme)} (use one of: {known})"
        )
    return scheme


def scheme_label(scheme: str) -> str:
    """The validated identifier label, such as ``CUIT``; unknown schemes raise ValueError."""
    return SCHEMES[check_scheme(scheme)][1]


def validator(scheme: str) -> Callable[[str], bool]:
    """The function that validates one value of ``scheme`` (``ValueError`` if unknown)."""
    return SCHEMES[check_scheme(scheme)][0]
