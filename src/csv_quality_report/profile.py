"""Compute per-column statistics and the duplicate-row count in one streaming pass."""

from __future__ import annotations

import hashlib
import heapq
import math
import re
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, Context, Decimal, InvalidOperation, localcontext
from itertools import compress, islice, repeat
from operator import itemgetter
from typing import Any, cast
from unicodedata import category, combining, normalize

from .checkdigits import check_scheme, validator
from .errors import ColumnSelectionError
from .inference import (
    TYPE_BOOL,
    TYPE_DATE,
    TYPE_DATETIME,
    TYPE_FLOAT,
    TYPE_INT,
    TYPE_STRING,
    BoolWords,
    accounting_negative,
    bool_word_map,
    check_date_order,
    check_month_names,
    check_number_affixes,
    check_thousands,
    infer_type,
    normalize_bool,
    normalize_date,
    parse_datetime,
    parse_float,
    split_number_affix,
    strip_thousands,
    value_type,
)
from .reader import DEFAULT_ENCODING, PathArg, RowStream, Table, open_rows

TOP_N = 3  # default number of most frequent values per column (--top)
# A type hint needs at least 9/10 of the non-missing cells. Kept as integers:
# with floats, 10 * (1 - 0.9) is 0.9999999999999998 and exactly 90% would fail.
_HINT_SHARE_NUM, _HINT_SHARE_DEN = 9, 10
_HINT_EXAMPLES = 3  # nonconforming values shown in a type hint
_HINT_PROBE = 1_000  # distinct values checked one by one before bulk classification
# Candidate types for a hint, narrowest first, with the value types each covers.
_HINT_CANDIDATES = (
    (TYPE_BOOL, frozenset({TYPE_BOOL})),
    (TYPE_INT, frozenset({TYPE_INT})),
    (TYPE_FLOAT, frozenset({TYPE_INT, TYPE_FLOAT})),
    (TYPE_DATE, frozenset({TYPE_DATE})),
    (TYPE_DATETIME, frozenset({TYPE_DATE, TYPE_DATETIME})),
)
_BATCH_ROWS = 10_000  # rows profiled together; bounds the extra memory per batch


@dataclass(frozen=True)
class TypeHint:
    """A ``string`` column whose values mostly fit another type.

    ``conforming_pct`` is rounded down, so it never shows 100 while some
    values do not conform. ``examples`` are the most frequent nonconforming
    values (first seen on ties).
    """

    type: str
    conforming_pct: float
    nonconforming: int
    examples: tuple[str, ...]


@dataclass(frozen=True)
class ColumnProfile:
    name: str
    type: str
    missing: int
    missing_pct: float
    distinct: int
    # str for date/datetime: the ISO 8601 text as written, or as rewritten from
    # --date-order (``05/10/2026`` is reported as ``2026-10-05``)
    min: int | float | str | None
    max: int | float | str | None
    top_values: list[tuple[str, int]]
    untrimmed: int = 0  # non-missing cells with leading or trailing whitespace
    mean: float | None = None  # int and float columns only, 6 significant digits
    type_hint: TypeHint | None = None  # string columns that mostly fit another type
    min_length: int | None = None  # shortest non-missing stripped value, in characters
    max_length: int | None = None  # longest non-missing stripped value, in characters
    # (affix, cells) for --number-affix texts removed from this column's numbers,
    # most frequent first; several affixes can mean mixed currencies or units
    affixes: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class KeyProfile:
    """How unique a composite key (``--unique-key``) is over the rows read.

    Key cells compare as the report counts values: stripped of surrounding
    whitespace, case-sensitive, as text. A row with a missing key cell (empty
    or an ``na_tokens`` text) is not checked and counts as ``skipped``.
    ``repeated`` is the number of checked rows whose key equals an earlier
    row's key, exact for any number of rows. ``examples`` are the first
    ``top_n`` keys found repeated, with the rows that have each one, most
    rows first (first repeated first on ties); they are only a sample of the
    repeated keys, not the most repeated ones.
    """

    columns: tuple[str, ...]
    checked: int  # rows whose key cells are all present
    skipped: int  # rows with a missing key cell
    repeated: int  # checked rows whose key equals an earlier row's key
    examples: tuple[tuple[tuple[str, ...], int], ...] = ()  # (key values, rows)


@dataclass(frozen=True)
class DomainProfile:
    """Which values of a column fall outside an allowed list (``--allowed-values``).

    Values compare as the report counts them: stripped of surrounding
    whitespace, case-sensitive, as text; missing cells are not checked.
    ``unexpected`` is the exact number of non-missing cells whose value is
    not in ``allowed``; ``examples`` are the most frequent of those values,
    up to ``top_n``, with their cells (first seen on ties).
    """

    column: str
    allowed: tuple[str, ...]
    unexpected: int
    examples: tuple[tuple[str, int], ...] = ()


def required_list(values: Iterable[str]) -> tuple[str, ...]:
    """``values`` stripped, without repeats, in order; ``ValueError`` if one is empty or none."""
    listed = tuple(dict.fromkeys(value.strip() for value in values))
    if not listed or "" in listed:
        raise ValueError("a required-values list needs at least one value and no empty ones")
    return listed


def allowed_list(values: Iterable[str]) -> tuple[str, ...]:
    """``values`` stripped, without repeats, in order; ``ValueError`` if one is empty or none."""
    listed = tuple(dict.fromkeys(value.strip() for value in values))
    if not listed or "" in listed:
        raise ValueError("an allowed-values list needs at least one value and no empty ones")
    return listed


@dataclass(frozen=True)
class PatternProfile:
    """Which values of a column do not match a regular expression (``--pattern``).

    Values are matched as the report counts them: stripped of surrounding
    whitespace, as text, with ``re.fullmatch`` (the whole value must match);
    missing cells are not checked. ``mismatched`` is the exact number of
    non-missing cells whose value does not match ``pattern``; ``examples``
    are the most frequent of those values, up to ``top_n``, with their cells
    (first seen on ties).
    """

    column: str
    pattern: str
    mismatched: int
    examples: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class CheckDigitProfile:
    """Which values of a column are not valid identifiers of a scheme (``--check-digit``).

    ``scheme`` is a name from ``checkdigits.SCHEMES`` (``cuit``, ``rut``,
    ``cpf``, ``cnpj``, ``gtin``, ``nit``, ``ruc``, ``ruc-py``, ``rut-uy`` or ``nif-es``). Values are
    checked as the report counts them: stripped of surrounding whitespace, as
    text; missing cells are not checked. ``invalid`` is the exact number of
    non-missing cells whose value is not a valid identifier (wrong length,
    characters or check digit);
    ``examples`` are the most frequent of those values, up to ``top_n``, with
    their cells (first seen on ties).
    """

    column: str
    scheme: str
    invalid: int
    examples: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class PresenceProfile:
    """Which required values a column lacks (``--require-values``).

    Values compare as the report counts them: stripped of surrounding
    whitespace, case-sensitive, as text; missing cells never hold one.
    ``required`` is the list given (stripped, without repeats, in order) and
    ``absent`` the values of it that no non-missing cell holds, in the same
    order. Exact for any number of rows: each required value is looked up
    once in the counts the pass keeps.
    """

    column: str
    required: tuple[str, ...]
    absent: tuple[str, ...] = ()


@dataclass(frozen=True)
class VariantProfile:
    """Values of a column written in more than one way (``--consistent-values``).

    Two distinct values are spellings of the same value when their
    ``variant_key`` is equal: they differ only in case, accents (combining
    marks after compatibility decomposition, so ``ñ`` matches ``n``), runs
    of whitespace or invisible format characters. Values compare as the
    report counts them (stripped of surrounding whitespace); missing cells
    are not checked. ``groups`` is the number of values written in more than
    one way and ``cells`` the cells not written like the most common spelling
    of their value (the first seen on ties), both exact for any number of
    rows. ``examples`` holds the
    ``top_n`` groups with the most such cells (first seen on ties), each as
    its spellings with their cells, the most common first.
    """

    column: str
    groups: int
    cells: int
    examples: tuple[tuple[tuple[str, int], ...], ...] = ()


def variant_key(value: str) -> str:
    """The form under which ``--consistent-values`` compares ``value``.

    Compatibility-decomposed (NFKD), case-folded, without combining marks or
    invisible format characters (category ``Cf``, such as a zero-width space
    or a soft hyphen) and with each run of whitespace as one space, so ``"COCHABAMBA"``,
    ``"cochabamba"`` and ``"Cochabamba"`` share a key, as do ``"Ñuñoa"`` and
    ``"Nunoa"``, and ``"Santa  Cruz"`` (two spaces, or a non-breaking one) and
    ``"Santa Cruz"``.
    """
    if value.isascii():
        return " ".join(value.lower().split())
    # Case folding may produce characters that decompose further, hence NFKD twice.
    folded = normalize("NFKD", normalize("NFKD", value).casefold())
    return " ".join(folded.translate(_INVISIBLE).split())


class _InvisibleTable(dict[int, int | None]):
    """A ``str.translate`` table that drops combining marks and ``Cf`` characters.

    Each code point is classified once, the first time it is seen, so the
    table only holds the characters of the values folded so far.
    """

    def __missing__(self, point: int) -> int | None:
        char = chr(point)
        kept = None if combining(char) or category(char) == "Cf" else point
        self[point] = kept
        return kept


_INVISIBLE = _InvisibleTable()


@dataclass(frozen=True)
class ScientificProfile:
    """Which values of a column are written in scientific notation (``--forbid-scientific``).

    Spreadsheets save numbers of 12 or more digits as ``7,79E+12`` or
    ``1.23457E+11``, which loses every digit after the mantissa and can make
    two identifiers the same text. Values are checked as the report counts
    them: stripped of surrounding whitespace, as text, with ``is_scientific``;
    missing cells are not checked. ``cells`` is the exact number of
    non-missing cells in scientific notation; ``examples`` are the most
    frequent of those values, up to ``top_n``, with their cells (first seen
    on ties).
    """

    column: str
    cells: int
    examples: tuple[tuple[str, int], ...] = ()


# A mantissa with an optional decimal part (either mark), then E or e, an
# explicit sign and the exponent: how Excel, LibreOffice and pandas write it.
_SCIENTIFIC = re.compile(r"[+-]?(?:[0-9]+(?:[.,][0-9]*)?|[.,][0-9]+)[eE][+-][0-9]+")


def is_scientific(value: str) -> bool:
    """Whether ``value`` (already stripped) is a number written in scientific notation.

    The mantissa may use ``.`` or ``,`` as its decimal mark (``7,79E+12``,
    ``1.5e-05``, ``,5E+3``), and the exponent needs an explicit sign, as
    spreadsheets and pandas write it, so codes such as ``12E45`` do not
    count. Only ASCII digits are accepted. A value that is not a ``str``
    is not scientific.
    """
    return isinstance(value, str) and _SCIENTIFIC.fullmatch(value) is not None


@dataclass(frozen=True)
class MojibakeProfile:
    """Which values of a column hold text garbled by a wrong encoding (``--forbid-mojibake``).

    A UTF-8 export read as Windows-1252 and saved again turns ``Peña`` into
    ``PeÃ±a`` and ``Córdoba`` into ``CÃ³rdoba``; a Windows-1252 export read as
    UTF-8 with replacement turns ``Peña`` into ``Pe\ufffda``, losing the
    letter. Values are checked as the report counts them: stripped of
    surrounding whitespace, as text, with ``unmojibake``; missing cells are
    not checked. ``cells`` is the exact number of non-missing garbled cells;
    ``examples`` are the most frequent of those values, up to ``top_n``, with
    their cells (first seen on ties).
    """

    column: str
    cells: int
    examples: tuple[tuple[str, int], ...] = ()


REPLACEMENT_CHARACTER = "\ufffd"
# The characters Windows-1252 shows for bytes 0x80-0x9F (all but the five it
# leaves unassigned, 0x81, 0x8D, 0x8F, 0x90 and 0x9D), mapped back to the
# ISO-8859-1 character of the same byte, so that ``encode("latin-1")`` gives
# the bytes a Windows-1252 (or ISO-8859-1) reader displayed. Every other
# character up to U+00FF already is its own byte in both.
_CP1252_BYTES = {
    ord(char): byte
    for byte in range(0x80, 0xA0)
    for char in bytes([byte]).decode("cp1252", errors="ignore")
}

# A garbled value holds a character that a UTF-8 lead byte (C2-F4) displays
# followed by one that a continuation byte (80-BF) displays, or U+FFFD; a
# value without either cannot be garbled. Searching for this pair is about
# 10 times faster than trying to decode every value that is not ASCII.
_CONTINUATION = "\u0080-\u00bf" + "".join(re.escape(chr(char)) for char in _CP1252_BYTES)
_MAYBE_GARBLED = re.compile(f"[\u00c2-\u00f4][{_CONTINUATION}]|{REPLACEMENT_CHARACTER}")


def unmojibake(value: str) -> str | None:
    """The text ``value`` probably was before a wrong decode, or ``None`` if it was not garbled.

    ``value`` (already stripped) is garbled when it holds U+FFFD, the
    character a decoder writes for bytes it cannot read, which means letters
    are lost (the result is ``value`` itself, as nothing can be recovered);
    or when it is not plain ASCII and its characters, taken as the
    Windows-1252 bytes they display (ISO-8859-1 for the bytes Windows-1252
    leaves unassigned and for C1 controls), form strict UTF-8: the result is
    that UTF-8 text (``"PeÃ±a"`` gives ``"Peña"``), undone again while it
    is still garbled, for text that went through the wrong decode more than
    once (``"PeÃƒÂ±a"`` gives ``"Peña"`` too). Correct Spanish or
    Portuguese text never forms UTF-8 that way (``ñ`` is the byte ``F1``,
    which needs three continuation bytes; ``SÃO`` is ``C3 4F``), and a value
    that mixes correct accents with garbled ones is not taken as garbled.
    The one correct text that does form UTF-8 is a capital accented letter
    directly followed by a symbol such as ``»``, ``°`` or a curly quote, with
    no other accent in the value (``PERÚ»``), which is rare in a column. A
    value that is not a ``str`` is not garbled.
    """
    if not isinstance(value, str):
        return None
    if REPLACEMENT_CHARACTER in value:
        return value
    repaired = _redecode(value)
    if repaired is None:
        return None
    # Each round makes the text shorter, so this ends.
    while (again := _redecode(repaired)) is not None:
        repaired = again
    return repaired


def _redecode(value: str) -> str | None:
    """``value``'s characters as the Windows-1252 bytes they display, read as UTF-8."""
    if value.isascii():
        return None
    try:
        return value.translate(_CP1252_BYTES).encode("latin-1").decode("utf-8")
    except UnicodeError:  # a character beyond one byte, or bytes that are not UTF-8
        return None


@dataclass(frozen=True)
class DateSerialProfile:
    """Which values of a column are spreadsheet date serials (``--forbid-date-serial``).

    A date column that a spreadsheet saved formatted as a number holds the
    dates' serial numbers: ``46331`` for 2026-11-05, ``46336,5`` for
    2026-11-10 12:00. Values are checked as the report counts them: stripped
    of surrounding whitespace, as text, with ``is_date_serial``; missing cells
    are not checked. ``cells`` is the exact number of non-missing cells that
    are serials; ``examples`` are the most frequent of those values, up to
    ``top_n``, with their cells (first seen on ties).
    """

    column: str
    cells: int
    examples: tuple[tuple[str, int], ...] = ()


# The serial of 9999-12-31, the last date spreadsheets can show.
MAX_DATE_SERIAL = 2958465
# A whole number without sign, leading zero, spaces or thousands separators,
# then an optional time of day as a decimal part with either mark.
_DATE_SERIAL = re.compile(r"([1-9][0-9]{0,6})(?:[.,]([0-9]+))?")
_SECONDS_PER_DAY = 86400


def is_date_serial(value: str) -> bool:
    """Whether ``value`` (already stripped) is a spreadsheet date serial.

    A serial is a whole number from 1 to ``MAX_DATE_SERIAL`` (9999-12-31),
    written without sign, leading zero, spaces or thousands separators, with
    an optional decimal part written with ``.`` or ``,`` (a time of day):
    ``46331``, ``46336,5``, ``46336.75``. Compact dates such as ``20261105``
    are above the range and are not serials, and neither are ``0``, ``-5``,
    ``046331``, ``46.331,5`` (two marks) or ``1E+5``. A value
    that is not a ``str`` is not a serial.
    """
    if not isinstance(value, str):
        return False
    match = _DATE_SERIAL.fullmatch(value)
    return match is not None and int(match.group(1)) <= MAX_DATE_SERIAL


def serial_date(value: str) -> str | None:
    """The date (``2026-11-05``) or date-time (``2026-11-10 12:00``) serial ``value`` stands for.

    Uses the 1900 date system, the default of Excel and LibreOffice: serial
    1 is 1900-01-01 and, since Excel counts a 1900-02-29 that never existed,
    serials from 61 on are days after 1899-12-30. A decimal part is the time
    of day, rounded to the second and written as ``HH:MM`` (``HH:MM:SS`` when
    the seconds are not zero); a value without one gives a date. Returns
    ``None`` for a value that is not a serial (``is_date_serial``) and for 60,
    Excel's 1900-02-29. A workbook in the 1904 date system (an option of
    Excel for Mac) gives serials 1462 days smaller, so its real dates are 4
    years and 1 day after the ones given here.
    """
    if not is_date_serial(value):
        return None
    match = _DATE_SERIAL.fullmatch(value)
    assert match is not None  # is_date_serial matched it
    serial = int(match.group(1))
    if serial == 60:
        return None
    day = date(1899, 12, 31 if serial < 60 else 30) + timedelta(days=serial)
    fraction = match.group(2)
    if fraction is None:
        return day.isoformat()
    # Exact rounding of 0.<fraction> days to seconds, half up; a time that
    # rounds up to midnight moves to the next day, except after 9999-12-31.
    digits = 10 ** len(fraction)
    seconds = (2 * int(fraction) * _SECONDS_PER_DAY + digits) // (2 * digits)
    if seconds == _SECONDS_PER_DAY:
        if serial < MAX_DATE_SERIAL:
            day += timedelta(days=1)
            seconds = 0
        else:
            seconds -= 1
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    time = f"{hours:02d}:{minutes:02d}" + (f":{secs:02d}" if secs else "")
    return f"{day.isoformat()} {time}"


@dataclass(frozen=True)
class FormulaProfile:
    """Which values of a column a spreadsheet would read as formulas (``--forbid-formula``).

    Excel, and LibreOffice when it evaluates formulas on import, read a cell
    that starts with ``=``, ``+``, ``-`` or ``@`` as a formula, not as text:
    ``=HYPERLINK(...)`` is the classic CSV (formula) injection, and a phone
    such as ``+54 9 11 5555-1234`` or a handle such as ``@tienda.sur`` shows
    as an error. Values are checked as the report counts them: stripped of
    surrounding whitespace, as text; a value that starts with ``+`` or ``-``
    does not count when it is a number under the column's reading options
    (``--decimal-comma``, ``--thousands``, ``--number-affix``,
    ``--accounting-negatives``), and neither does a lone ``+`` or ``-``.
    Missing cells are not checked. ``cells`` is the exact number of such
    non-missing cells; ``examples`` are the most frequent of those values, up
    to ``top_n``, with their cells (first seen on ties).
    """

    column: str
    cells: int
    examples: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class UntrimmedProfile:
    """Which cells of a column have surrounding whitespace (``--forbid-untrimmed``).

    ERP and WMS exports often pad codes from fixed-width fields with spaces
    (``"ALM01     "``), and values pasted from web pages carry a leading or
    trailing non-breaking space (``"\u00a0SKU-1001"``). The report compares
    such cells after stripping them, but joins and lookups downstream do not.
    A cell counts when it is not missing and its text has leading or trailing
    whitespace, what ``str.strip()`` removes (spaces, tabs, non-breaking and
    other Unicode spaces); ``cells`` is the exact number of such cells, the
    column's ``ColumnProfile.untrimmed``. ``examples`` are the most frequent
    of those cells' texts as read, with their surrounding whitespace, up to
    ``top_n``, with their cells (first seen on ties).
    """

    column: str
    cells: int
    examples: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class LostZerosProfile:
    """Which values of a code column lost their leading zeros (``--forbid-lost-zeros``).

    Spreadsheets read a code such as ``05001`` (a Colombian DANE municipality
    code) or ``06600`` (a Mexican postal code) as a number and save it back
    without its leading zeros, as ``5001`` or ``6600``. ``width`` is the
    number of digits the column's codes have. Values are checked as the
    report counts them: stripped of surrounding whitespace, as text; a value
    counts when it is made of ASCII digits only and has fewer than ``width``
    of them (``has_lost_zeros``). Values with other characters, or with
    ``width`` digits or more, do not count, and missing cells are not
    checked. ``cells`` is the exact number of such non-missing cells;
    ``examples`` are the most frequent of those values, up to ``top_n``, with
    their cells (first seen on ties). ``value.zfill(width)`` is what a listed
    value probably was.
    """

    column: str
    width: int
    cells: int
    examples: tuple[tuple[str, int], ...] = ()


# The widths --forbid-lost-zeros accepts: a one-digit code cannot lose a
# zero, and the cap keeps the padded hints of a message bounded.
MIN_CODE_WIDTH = 2
MAX_CODE_WIDTH = 64
_ASCII_DIGITS = frozenset("0123456789")


def code_width(width: int) -> int:
    """Validate the code width of ``--forbid-lost-zeros``: a whole number from 2 to 64.

    Returns ``width``; raises ``ValueError`` for anything else, including
    ``bool`` values and numbers that are not ``int``.
    """
    if isinstance(width, bool) or not isinstance(width, int):
        raise ValueError(f"the code width must be a whole number, got {width!r}")
    if not MIN_CODE_WIDTH <= width <= MAX_CODE_WIDTH:
        raise ValueError(
            f"the code width must be from {MIN_CODE_WIDTH} to {MAX_CODE_WIDTH} digits, got {width}"
        )
    return width


def has_lost_zeros(value: str, width: int) -> bool:
    """Whether ``value`` (already stripped) is a code of ``width`` digits without its zeros.

    A value counts when it is a non-empty string of ASCII digits (``0`` to
    ``9``) with fewer than ``width`` of them: ``5001`` for a width of 5, but
    not ``05001``, ``123456``, ``5.001``, ``5001-A`` or ``٥٠٠١`` (other
    digits). ``width`` is validated as in ``code_width``. A value that is not
    a ``str`` does not count.
    """
    code_width(width)
    return isinstance(value, str) and 0 < len(value) < width and _ASCII_DIGITS.issuperset(value)


@dataclass(frozen=True)
class DecimalsProfile:
    """Which numbers of a column have more decimal places than it allows (``--max-decimals``).

    Amounts, prices and quantities have a fixed number of decimal places
    (cents, grams), but a script that computes them in binary floating point
    writes ``3.3000000000000003`` for ``1.1 * 3``, and a computed column saved
    without rounding writes ``1395.0528`` in a column of cents. ``places`` is
    the most decimal places a value may need. Values are checked as the
    report counts them (stripped of surrounding whitespace) and read with the
    reading rules (decimal comma, thousands separator, number affixes and
    accounting negatives), as ``--column-sum`` reads them; values that are
    not numbers and missing cells are not checked. A value counts when it
    needs more than ``places`` decimal places (``decimal_places``: trailing
    zeros do not count and an exponent is applied). ``cells`` is the exact
    number of such cells; ``examples`` are the most frequent of those values
    as written, up to ``top_n``, with their cells (first seen on ties).
    """

    column: str
    places: int
    cells: int
    examples: tuple[tuple[str, int], ...] = ()


# The most decimal places --max-decimals accepts as a limit.
MAX_DECIMAL_PLACES = 64


def check_places(places: int) -> int:
    """Validate the limit of ``--max-decimals``: a whole number from 0 to 64.

    Returns ``places``; raises ``ValueError`` for anything else, including
    ``bool`` values and numbers that are not ``int``.
    """
    if isinstance(places, bool) or not isinstance(places, int):
        raise ValueError(f"the decimal places must be a whole number, got {places!r}")
    if not 0 <= places <= MAX_DECIMAL_PLACES:
        raise ValueError(f"the decimal places must be from 0 to {MAX_DECIMAL_PLACES}, got {places}")
    return places


def decimal_places(number: Decimal) -> int:
    """The decimal places a finite ``number`` needs to be written exactly.

    Trailing zeros do not count and an exponent is applied: ``12.50`` needs
    1, ``1200`` and ``1.2E+3`` need 0, and ``1.5E-3`` needs 4. ``ValueError``
    for an infinity or a NaN, and ``TypeError`` for anything but a
    ``Decimal``.
    """
    if not isinstance(number, Decimal):
        raise TypeError(f"decimal_places needs a Decimal, not {type(number).__name__}")
    if not number.is_finite():
        raise ValueError(f"{number} has no decimal places")
    # Normalized in the exact context, so no digit is rounded away.
    exponent = cast(int, number.normalize(_EXACT).as_tuple().exponent)  # finite: an int
    return max(0, -exponent)


# The first characters that make a spreadsheet read a cell as a formula
# (OWASP's list, without the tab and carriage return that stripping removes).
_FORMULA_FIRST = frozenset("=+-@")
_SIGNS = frozenset("+-")
_NUMBER_TYPES = frozenset({TYPE_INT, TYPE_FLOAT})


def is_formula(value: str, decimal_comma: bool = False) -> bool:
    """Whether a spreadsheet would read ``value`` (already stripped) as a formula.

    A value counts when it starts with ``=`` or ``@``, or with ``+`` or
    ``-`` unless it is a lone sign or a number (``-12``, ``+3.5``, ``-1e5``;
    with ``decimal_comma``, ``-3,5`` instead of ``-3.5``). This function
    reads numbers plainly; the profile also accepts the numbers that the
    column's other reading options make (thousands separators, affixes,
    accounting negatives). A value that is not a ``str`` is not a formula.
    """
    if not isinstance(value, str) or value[:1] not in _FORMULA_FIRST:
        return False
    if value[0] in _SIGNS:
        return len(value) > 1 and value_type(value, decimal_comma) not in _NUMBER_TYPES
    return True


ORDER_OPERATORS = ("<=", "<")  # --column-order: LEFT <= RIGHT, or LEFT < RIGHT


@dataclass(frozen=True)
class OrderProfile:
    """How many rows break the order of two columns (``--column-order``).

    Each row's ``left`` and ``right`` cells are read as the report reads
    values (stripped, with the reading rules: decimal comma, thousands,
    date order, month names, number affixes, accounting negatives) and
    compared with ``operator`` (``"<="`` or ``"<"``). Numbers compare with
    numbers, and dates and date-times with each other (a date is midnight);
    date-times with a UTC offset compare as instants. A row with a missing
    cell (empty or an ``na_tokens`` text) is not checked and counts as
    ``skipped``. A row whose two values cannot be compared (text, a boolean,
    a number and a date, a time with an offset and one without, which would
    need a guessed time zone) counts as ``uncomparable``; one whose values
    break the order counts in ``violations``. ``examples`` and
    ``uncomparable_examples`` are the first ``top_n`` of those rows, as
    ``(data row, left value, right value)``, data rows counted from 1 after
    the header. All counts are exact for any number of rows.
    """

    left: str
    operator: str
    right: str
    checked: int  # rows whose two cells are present
    skipped: int  # rows with a missing cell
    violations: int  # checked rows that break the order
    uncomparable: int  # checked rows whose two values cannot be compared
    examples: tuple[tuple[int, str, str], ...] = ()
    uncomparable_examples: tuple[tuple[int, str, str], ...] = ()


def column_order(left: str, operator: str, right: str) -> tuple[str, str, str]:
    """``(left, operator, right)`` validated; ``ValueError`` when a part is not usable."""
    if not isinstance(left, str) or not isinstance(right, str) or not left or not right:
        raise ValueError(f"a column order needs two column names, not {left!r} and {right!r}")
    if left == right:
        raise ValueError(f"a column order needs two different columns, not {left!r} twice")
    if operator not in ORDER_OPERATORS:
        raise ValueError(
            f"a column order operator must be one of {', '.join(ORDER_OPERATORS)}, not {operator!r}"
        )
    return left, operator, right


@dataclass(frozen=True)
class ConditionalProfile:
    """How many rows lack a column that another column's value requires (``--require-when``).

    A row is checked when its ``when`` cell, stripped, is one of ``values``
    (case-sensitive, as text, like ``--allowed-values``); rows whose
    ``when`` cell holds another value or is missing are not checked. A
    checked row fails when its ``column`` cell is missing, as the report
    counts missing cells: empty or whitespace only, or an ``na_tokens`` text
    (after case folding with ``na_ignore_case``). ``checked`` and ``missing``
    are exact for any number of rows; ``examples`` are the first ``top_n``
    failing rows, as ``(data row, when value)``, data rows counted from 1
    after the header.
    """

    column: str
    when: str
    values: tuple[str, ...]
    checked: int  # rows whose ``when`` cell holds one of ``values``
    missing: int  # checked rows whose ``column`` cell is missing
    examples: tuple[tuple[int, str], ...] = ()


def conditional_requirement(
    column: str, when: str, values: Iterable[str]
) -> tuple[str, str, tuple[str, ...]]:
    """``(column, when, values)`` validated, values stripped and without repeats.

    ``ValueError`` when a name is empty, both names are the same column, or
    the list of values is empty or has an empty value.
    """
    if not isinstance(column, str) or not isinstance(when, str) or not column or not when:
        raise ValueError(
            f"a conditional requirement needs two column names, not {column!r} and {when!r}"
        )
    if column == when:
        raise ValueError(
            f"a conditional requirement needs two different columns, not {column!r} twice"
        )
    if isinstance(values, str):
        raise ValueError(
            f"the values of a conditional requirement are a list of texts, not the text {values!r}"
        )
    listed = tuple(dict.fromkeys(value.strip() for value in values))
    if not listed or "" in listed:
        raise ValueError("a conditional requirement needs at least one value and no empty ones")
    return column, when, listed


@dataclass(frozen=True)
class SumProfile:
    """How many rows have a total that is not the sum of its parts (``--column-sum``).

    Each row's cells are read as the report reads numbers (stripped, with the
    reading rules: decimal comma, thousands, number affixes, accounting
    negatives) and added exactly, as decimals: the ``add`` columns are added
    and the ``subtract`` columns subtracted. A row passes when its ``total``
    differs from that sum by at most ``tolerance`` (a decimal written plainly,
    such as ``"0.01"``). A missing part (empty or an ``na_tokens`` text) counts
    as 0; a row with a missing ``total`` is not checked and counts as
    ``skipped``. A row with a present cell that is not a number (text, a
    date, a boolean) counts as ``uncomparable``; one whose total differs
    counts in ``mismatches``. ``examples`` are the first ``top_n``
    mismatches as ``(data row, total as read, sum)``, and
    ``uncomparable_examples`` the first rows that could not be added as
    ``(data row, column, value)``, naming the first such cell; data rows are
    counted from 1 after the header. All counts are exact for any number of
    rows.
    """

    total: str
    add: tuple[str, ...]
    subtract: tuple[str, ...]
    tolerance: str
    checked: int  # rows whose total is present
    skipped: int  # rows with a missing total
    mismatches: int  # checked rows whose total is not the sum of the parts
    uncomparable: int  # checked rows with a cell that is not a number
    examples: tuple[tuple[int, str, str], ...] = ()
    uncomparable_examples: tuple[tuple[int, str, str], ...] = ()


def column_sum(
    total: str, add: Iterable[str], subtract: Iterable[str] = ()
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """``(total, add, subtract)`` validated; ``ValueError`` when a part is not usable.

    Every name must be a non-empty text, there must be at least one part,
    and no column may appear twice (the total among its parts included).
    """
    if isinstance(add, str) or isinstance(subtract, str):
        raise ValueError("the parts of a column sum are lists of column names, not a text")
    added, subtracted = tuple(add), tuple(subtract)
    names = (total, *added, *subtracted)
    if not all(isinstance(name, str) and name for name in names):
        raise ValueError(f"a column sum needs non-empty column names, not {names!r}")
    if len(names) < 2:
        raise ValueError(f"the column sum of {total!r} needs at least one part")
    repeated = next((name for name in names if names.count(name) > 1), None)
    if repeated is not None:
        raise ValueError(f"the column sum of {total!r} names the column {repeated!r} twice")
    return total, added, subtracted


def check_sum_tolerance(tolerance: str | int | Decimal) -> Decimal:
    """``tolerance`` as a ``Decimal``; ``ValueError`` unless it is a finite number >= 0.

    A text may use ``.`` or ``,`` as its decimal mark (``"0.01"``, ``"0,01"``);
    binary floats are refused, since ``0.1`` is not exactly a tenth.
    """
    if isinstance(tolerance, bool) or not isinstance(tolerance, str | int | Decimal):
        raise ValueError(
            f"a sum tolerance is a decimal text, an int or a Decimal, not {tolerance!r}"
        )
    text = tolerance.strip().replace(",", ".") if isinstance(tolerance, str) else tolerance
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"a sum tolerance must be a number, not {tolerance!r}") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"a sum tolerance must be a finite number >= 0, not {tolerance!r}")
    return amount if amount else Decimal(0)  # "-0" and "0.00" are written 0


def check_na_ignore_case(na_ignore_case: bool, na_tokens: Iterable[str]) -> None:
    """``ValueError`` if ``na_ignore_case`` is set without any non-blank ``na_tokens``."""
    if na_ignore_case and not any(token.strip() for token in na_tokens):
        raise ValueError("na_ignore_case needs na_tokens (the missing-value texts to match)")


def compile_pattern(pattern: str) -> re.Pattern[str]:
    """``pattern`` compiled; ``ValueError`` if it is empty or not a valid regular expression."""
    if not pattern:
        raise ValueError("a pattern must not be empty")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"invalid regular expression {pattern!r}: {exc}") from None


@dataclass(frozen=True)
class TrailingDelimiters:
    """What ``--trailing-delimiter`` dropped (#299): ``Report.trailing_delimiter``."""

    header: bool  # the header's empty last field
    rows: int  # data rows whose empty extra last field


@dataclass(frozen=True)
class Report:
    rows: int
    duplicate_rows: int
    truncated: bool
    columns: list[ColumnProfile]
    delimiter: str = ","
    delimiter_detected: bool = False
    na_tokens: tuple[str, ...] = ()  # extra cell texts counted as missing
    top_n: int = TOP_N  # how many most frequent values each column lists
    compressed: bool = False  # the input was gzip-compressed
    untrimmed_columns: tuple[str, ...] = ()  # header names with surrounding whitespace
    encoding: str = DEFAULT_ENCODING  # codec used to decode the input
    thousands: str | None = None  # thousands separator given (".", "," or " ")
    date_order: str | None = None  # order of non-ISO dates given ("dmy", "mdy" or "ymd")
    bool_words: BoolWords = ()  # extra (true, false) word pairs, as given
    sep_line: bool = False  # the input started with an Excel "sep=" line, which was skipped
    skipped_lines: int = 0  # --skip-lines: lines skipped before the header
    skipped_footer: int = 0  # --skip-footer: records dropped after the data
    trailing_delimiter: TrailingDelimiters | None = None  # None without --trailing-delimiter
    number_affixes: tuple[str, ...] = ()  # --number-affix texts, as validated
    accounting_negatives: bool = False  # (1.234,56) and 1.234,56- were read as negative
    month_names: bool = False  # --month-names: dates such as 05-oct-2026 were read
    # All column names of the file, after duplicate-name suffixes; ``columns``
    # holds only the selected ones when ``selected_columns`` is set.
    header: tuple[str, ...] = ()
    selected_columns: tuple[str, ...] | None = None  # --columns, in the order given
    keys: tuple[KeyProfile, ...] = ()  # --unique-key: one per key whose columns all exist
    domains: tuple[DomainProfile, ...] = ()  # --allowed-values: one per profiled column
    patterns: tuple[PatternProfile, ...] = ()  # --pattern: one per profiled column
    na_ignore_case: bool = False  # --na-ignore-case: na_tokens were matched in any case
    check_digits: tuple[CheckDigitProfile, ...] = ()  # --check-digit: one per profiled column
    presences: tuple[PresenceProfile, ...] = ()  # --require-values: one per profiled column
    orders: tuple[OrderProfile, ...] = ()  # --column-order: one per order whose columns exist
    variants: tuple[VariantProfile, ...] = ()  # --consistent-values: one per profiled column
    scientific: tuple[ScientificProfile, ...] = ()  # --forbid-scientific: one per profiled column
    mojibake: tuple[MojibakeProfile, ...] = ()  # --forbid-mojibake: one per profiled column
    date_serials: tuple[DateSerialProfile, ...] = ()  # --forbid-date-serial: one per column
    formulas: tuple[FormulaProfile, ...] = ()  # --forbid-formula: one per profiled column
    # --forbid-untrimmed: one per profiled column
    untrimmed_values: tuple[UntrimmedProfile, ...] = ()
    # --require-when: one per requirement whose two columns exist
    conditionals: tuple[ConditionalProfile, ...] = ()
    # --forbid-lost-zeros: one per profiled column
    lost_zeros: tuple[LostZerosProfile, ...] = ()
    sums: tuple[SumProfile, ...] = ()  # --column-sum: one per sum whose columns all exist
    decimals: tuple[DecimalsProfile, ...] = ()  # --max-decimals: one per profiled column


def _untrimmed_names(header: list[str]) -> tuple[str, ...]:
    """Header names, as reported, that have leading or trailing whitespace."""
    return tuple(name for name in header if name != name.strip())


def _row_digest(row: Sequence[str]) -> bytes:
    """128-bit fingerprint of a row's exact cell texts.

    The cell lengths are written first, so cell boundaries are unambiguous:
    ``["a,b"]`` and ``["a", "b"]`` get different fingerprints.
    """
    key = ",".join([str(len(cell)) for cell in row]) + ":" + "".join(row)
    return hashlib.blake2b(key.encode("utf-8", "surrogatepass"), digest_size=16).digest()


def _datetime_range(values: Iterable[str]) -> tuple[str | None, str | None]:
    """Earliest and latest of ``values``, returned as their original text.

    Values with a UTC offset are compared as instants. If the column mixes
    values with and without an offset there is no honest ordering (a naive
    time could be in any zone), so no range is reported.
    """
    parsed = {v: parse_datetime(v) for v in values}
    instants = {v: d for v, d in parsed.items() if d is not None}
    if len({d.tzinfo is None for d in instants.values()}) != 1:
        return None, None
    return min(instants, key=instants.__getitem__), max(instants, key=instants.__getitem__)


def _mean(values: list[int] | list[float], counts: list[int]) -> float | None:
    """Mean of ``values`` weighted by ``counts``, rounded to 6 significant digits.

    Integers are summed exactly; floats with ``math.fsum`` over each value's
    share, which avoids both the drift of naive summation and overflow for
    values near the float limit. Returns ``None`` when the result cannot be
    represented as a finite float (integers with hundreds of digits).
    """
    total = sum(counts)
    try:
        if all(isinstance(v, int) for v in values):
            mean = sum(v * n for v, n in zip(values, counts, strict=True)) / total
        else:
            # Weight by share, not by count: v * n could overflow near 1e308.
            mean = math.fsum(v * (n / total) for v, n in zip(values, counts, strict=True))
    except OverflowError:
        return None
    return float(f"{mean:.6g}") if math.isfinite(mean) else None


@dataclass(frozen=True)
class _Rules:
    """The validated reading rules that rewrite values before inference.

    Built once per run by ``_reading_rules``; every rewrite is applied once per
    distinct value, never per cell.
    """

    decimal_comma: bool = False
    thousands: str | None = None
    date_order: str | None = None
    bool_map: dict[str, str] | None = None
    affixes: tuple[str, ...] = ()  # longest first
    accounting: bool = False
    month_names: bool = False  # only with date_order

    @property
    def rewrites(self) -> bool:
        """True when some rule changes values before inference."""
        return (
            self.thousands is not None
            or self.date_order is not None
            or self.bool_map is not None
            or bool(self.affixes)
            or self.accounting
        )


_NO_RULES = _Rules()  # plain reading: no rewrites before inference


def _reading_rules(
    decimal_comma: bool,
    thousands: str | None,
    date_order: str | None,
    bool_words: BoolWords,
    number_affixes: tuple[str, ...],
    accounting_negatives: bool,
    month_names: bool = False,
) -> _Rules:
    """Validate the reading options; ``ValueError`` when unsupported or contradictory."""
    check_thousands(thousands, decimal_comma)
    check_date_order(date_order)
    check_month_names(month_names, date_order)
    return _Rules(
        decimal_comma=decimal_comma,
        thousands=thousands,
        date_order=date_order,
        bool_map=bool_word_map(bool_words) if bool_words else None,
        # Longer affixes first: when two would both leave a number, the longer wins.
        affixes=tuple(sorted(check_number_affixes(number_affixes), key=len, reverse=True)),
        accounting=accounting_negatives,
        month_names=month_names,
    )


def _signed(values: Iterable[str], rules: _Rules) -> list[str]:
    """``values`` with accounting negatives (``(5)``, ``5-``) given a leading minus."""
    return [
        accounting_negative(v, rules.affixes, rules.decimal_comma, rules.thousands) for v in values
    ]


def _normalized(values: Iterable[str], rules: _Rules) -> list[str]:
    """``values``, already without affixes, with thousands, dates and booleans rewritten.

    These rewrites never apply to the same value (a grouped number has
    three-digit groups, a date a one- or two-digit middle part, and boolean
    words cannot be numbers or dates), so their order does not matter.
    """
    plain = list(values)
    if rules.thousands is not None:
        plain = [strip_thousands(v, rules.thousands, rules.decimal_comma) for v in plain]
    if rules.date_order is not None:
        plain = [normalize_date(v, rules.date_order, rules.month_names) for v in plain]
    if rules.bool_map is not None:
        plain = [normalize_bool(v, rules.bool_map) for v in plain]
    return plain


def _plain_values(values: Iterable[str], rules: _Rules) -> list[str]:
    """``values`` as inference reads them: numbers without their affixes and
    thousands separators, dates rewritten as ISO 8601 and boolean words as
    true/false, when those options are given.

    Accounting negatives are rewritten with a leading minus first; then
    affixes are removed, only from values that are then numbers.
    """
    plain = _signed(values, rules) if rules.accounting else list(values)
    if rules.affixes:
        plain = [
            split_number_affix(v, rules.affixes, rules.decimal_comma, rules.thousands)[0]
            for v in plain
        ]
    return _normalized(plain, rules)


def _type_hint(counts: Counter[str], rules: _Rules) -> TypeHint | None:
    """Dominant non-string type of a ``string`` column, if one covers 90% of its cells.

    Each distinct value is classified once and weighted by its count. The
    first ``_HINT_PROBE`` distinct values are checked one by one and the
    search stops as soon as plain-text cells exceed 10% of the total, since
    then no type can reach 90%: ordinary text columns are rejected almost for
    free. The rest is classified in bulk, with the counting done by
    ``itertools.compress`` and ``sum`` so it runs in C.
    """
    keys = list(counts)
    weights = list(counts.values())
    # Classify values in their plain form (numbers without affixes or
    # thousands separators, dates in ISO form), but report strays as written.
    plain = _plain_values(keys, rules)
    decimal_comma = rules.decimal_comma
    total = sum(weights)
    kinds: list[str] = []
    text_cells = 0
    for value, count in zip(plain[:_HINT_PROBE], weights, strict=False):
        kind = value_type(value, decimal_comma)
        if kind == TYPE_STRING:
            text_cells += count
            # More than 1/10 plain text: no type can reach 9/10.
            if text_cells * _HINT_SHARE_DEN > total * (_HINT_SHARE_DEN - _HINT_SHARE_NUM):
                return None
        kinds.append(kind)
    kinds.extend(map(value_type, plain[_HINT_PROBE:], repeat(decimal_comma)))
    cells = {kind: sum(compress(weights, map(kind.__eq__, kinds))) for kind in set(kinds)}
    best, members, covered = "", frozenset[str](), 0
    for candidate, covers in _HINT_CANDIDATES:
        share = sum(cells.get(kind, 0) for kind in covers)
        if share > covered:  # strict: the narrowest candidate wins ties
            best, members, covered = candidate, covers, share
    if not best or covered * _HINT_SHARE_DEN < total * _HINT_SHARE_NUM or covered == total:
        return None
    others = frozenset(cells) - members
    stray = sorted(
        compress(zip(keys, weights, strict=True), map(others.__contains__, kinds)),
        key=lambda item: -item[1],  # stable: first-seen order on ties
    )
    return TypeHint(
        type=best,
        conforming_pct=math.floor(10_000 * covered / total) / 100,
        nonconforming=total - covered,
        examples=tuple(v for v, _ in stray[:_HINT_EXAMPLES]),
    )


def _split_affixes(
    values: Iterable[str], counts: Iterable[int], rules: _Rules
) -> tuple[list[str], tuple[tuple[str, int], ...]]:
    """Distinct ``values`` without their affixes, and the cells per removed affix.

    ``counts`` are the cells of each value, in the same order. The values
    keep their order; the affixes are listed most frequent first (first seen
    on ties). One pass, without an intermediate list of pairs, so the extra
    memory is one string per distinct value.
    """
    numbers: list[str] = []
    found: Counter[str] = Counter()
    for value, count in zip(values, counts, strict=True):
        number, affix = split_number_affix(
            value, rules.affixes, rules.decimal_comma, rules.thousands
        )
        numbers.append(number)
        if affix is not None:
            found[affix] += count
    return numbers, tuple(found.most_common())


def _fold_missing(value: str) -> str:
    """Compare opt-in missing markers under Unicode case and NFC equivalence.

    Both the configured tokens and CSV cells use the same normalization.
    Values retained in reports and unique-key fingerprints remain unmodified.
    """
    return normalize("NFC", value.casefold())


class _ColumnAccumulator:
    """Statistics for one column: missing count and value frequencies.

    Memory grows with the number of distinct values, not with the row count.
    """

    __slots__ = ("counts", "missing", "name", "padded", "untrimmed")

    def __init__(self, name: str) -> None:
        self.name = name
        self.missing = 0
        self.untrimmed = 0
        self.counts: Counter[str] = Counter()
        # With strip_counts(keep_padded=True): untrimmed cell texts as read.
        self.padded: Counter[str] = Counter()

    def strip_counts(self, na: set[str], fold: bool = False, keep_padded: bool = False) -> None:
        """Turn raw cell-text counts into stripped-value counts.

        The pass counts cells exactly as read; this merges them by stripped
        text once per distinct value, counting as ``untrimmed`` the non-missing
        cells that had surrounding whitespace, then moves missing cells (empty
        or in ``na``) out of the counter. First-seen order, which decides ties
        in top values, is kept: each stripped value takes the position of its
        first raw spelling.

        With ``fold`` (``--na-ignore-case``), ``na`` holds case-folded tokens
        and a value is missing when its case-folded NFC form is one of them.

        With ``keep_padded`` (``--forbid-untrimmed``), the untrimmed cell texts
        as read are kept in ``padded`` with their counts, in first-seen order.
        """
        raw = self.counts
        if any(key != key.strip() for key in raw):
            merged: Counter[str] = Counter()
            for key, count in raw.items():
                value = key.strip()
                merged[value] += count
                if value != key and (_fold_missing(value) if fold else value) not in na:
                    self.untrimmed += count
                    if keep_padded:
                        self.padded[key] = count
            self.counts = merged
        if fold:
            tokens = [value for value in self.counts if _fold_missing(value) in na]
            self.missing = sum(self.counts.pop(token) for token in tokens)
        else:
            self.missing = sum(self.counts.pop(token, 0) for token in na)

    def finish(self, total: int, top_n: int = TOP_N, rules: _Rules = _NO_RULES) -> ColumnProfile:
        decimal_comma = rules.decimal_comma
        # Inference, min and max only depend on which values occur, so looking
        # at distinct values gives the same answer as looking at every cell.
        distinct = self.counts.keys()
        # With reading rules, values are inferred and measured in their plain
        # form (1234,5, 2026-10-05, true); top values and lengths keep the
        # text as written. Accounting negatives get a leading minus first, so
        # their affixes are found too; affixes are split once, in one pass
        # that also counts them.
        values: Iterable[str] = distinct
        affix_counts: tuple[tuple[str, int], ...] = ()
        if rules.rewrites:
            signed = _signed(distinct, rules) if rules.accounting else distinct
            if rules.affixes:
                signed, affix_counts = _split_affixes(signed, self.counts.values(), rules)
            values = _normalized(signed, rules)
        col_type = infer_type(values, decimal_comma)
        low: int | float | str | None = None
        high: int | float | str | None = None
        mean: float | None = None
        if distinct and col_type in (TYPE_INT, TYPE_FLOAT):
            nums = [
                int(v) if col_type == TYPE_INT else parse_float(v, decimal_comma) for v in values
            ]
            low, high = min(nums), max(nums)
            mean = _mean(nums, list(self.counts.values()))
        elif distinct and col_type == TYPE_DATE:
            # Inference guarantees strict YYYY-MM-DD, whose text order is date order.
            low, high = min(values), max(values)
        elif distinct and col_type == TYPE_DATETIME:
            low, high = _datetime_range(values)
        return ColumnProfile(
            name=self.name,
            type=col_type,
            missing=self.missing,
            missing_pct=round(100.0 * self.missing / total, 1) if total else 0.0,
            distinct=len(self.counts),
            min=low,
            max=high,
            # most_common is stable: ties keep first-seen order.
            top_values=self.counts.most_common(top_n),
            untrimmed=self.untrimmed,
            mean=mean,
            type_hint=_type_hint(self.counts, rules) if col_type == TYPE_STRING else None,
            min_length=min(map(len, distinct)) if distinct else None,
            max_length=max(map(len, distinct)) if distinct else None,
            affixes=affix_counts,
        )


class _KeyAccumulator:
    """Uniqueness of one composite key, updated batch by batch.

    Each checked row adds one 128-bit fingerprint of its stripped key cells
    (lengths first, as for duplicate rows), so memory grows with the number of
    distinct keys, not with the size of the values. The texts of the first
    ``limit`` repeated keys are kept, since a fingerprint cannot be read back.
    """

    __slots__ = ("columns", "examples", "limit", "positions", "repeated", "seen", "skipped")

    def __init__(self, columns: tuple[str, ...], positions: list[int], limit: int) -> None:
        self.columns = columns
        self.positions = positions
        self.limit = limit
        self.seen: set[bytes] = set()
        self.skipped = 0
        self.repeated = 0
        self.examples: dict[bytes, list[Any]] = {}  # fingerprint -> [key, rows]

    def update(self, batch: list[list[str]], na: set[str], fold: bool = False) -> None:
        # Hashing the keys is most of the cost; a C-level fast path for
        # batches without repeats measured within 5% of this loop.
        cells = [[row[position].strip() for row in batch] for position in self.positions]
        if fold:  # --na-ignore-case: ``na`` holds case-folded tokens
            keys = [
                key
                for key in zip(*cells, strict=True)
                if na.isdisjoint([_fold_missing(cell) for cell in key])
            ]
        else:
            keys = [key for key in zip(*cells, strict=True) if na.isdisjoint(key)]
        self.skipped += len(batch) - len(keys)
        seen, examples = self.seen, self.examples
        for key in keys:
            digest = _row_digest(key)
            if digest not in seen:
                seen.add(digest)
                continue
            self.repeated += 1
            example = examples.get(digest)
            if example is not None:
                example[1] += 1
            elif len(examples) < self.limit:
                examples[digest] = [key, 2]

    def finish(self, total: int) -> KeyProfile:
        examples = sorted(self.examples.values(), key=lambda item: -item[1])  # stable
        return KeyProfile(
            columns=self.columns,
            checked=total - self.skipped,
            skipped=self.skipped,
            repeated=self.repeated,
            examples=tuple((tuple(key), rows) for key, rows in examples),
        )


def key_columns(names: Iterable[str]) -> tuple[str, ...]:
    """The columns of a composite key, repeated names once; ``ValueError`` when empty.

    A key is a sequence of names: one string would be read letter by letter,
    so it raises ``ValueError`` too.
    """
    if isinstance(names, str):
        raise ValueError(f"a unique key is a sequence of column names, not a string: {names!r}")
    columns = tuple(dict.fromkeys(names))
    if not columns:
        raise ValueError("a unique key needs at least one column")
    return columns


def _key_accumulators(
    header: list[str], unique_keys: Iterable[Iterable[str]], limit: int
) -> list[_KeyAccumulator]:
    """One accumulator per distinct key whose columns are all in ``header``.

    Keys naming an unknown column are left out here: ``evaluate`` reports
    those names as missing required columns.
    """
    position = {name: i for i, name in enumerate(header)}
    keys = dict.fromkeys(key_columns(key) for key in unique_keys)
    return [
        _KeyAccumulator(key, [position[name] for name in key], limit)
        for key in keys
        if all(name in position for name in key)
    ]


# Kinds of comparable keys for --column-order: values compare only within one
# kind. Negative kinds never compare: a missing cell skips the row, text makes
# it uncomparable.
_MISSING_KIND, _TEXT_KIND, _NUMBER_KIND, _NAIVE_KIND, _AWARE_KIND = -2, -1, 0, 1, 2
_OrderKey = tuple[int, int | float | datetime | None]
_MISSING_KEY: _OrderKey = (_MISSING_KIND, None)
_TEXT_KEY: _OrderKey = (_TEXT_KIND, None)


def _order_key(value: str, rules: _Rules) -> _OrderKey:
    """The comparable key of one stripped, non-missing value, read with ``rules``."""
    plain = _plain_values([value], rules)[0]
    kind = value_type(plain, rules.decimal_comma)
    if kind == TYPE_INT:
        return _NUMBER_KIND, int(plain)
    if kind == TYPE_FLOAT:
        return _NUMBER_KIND, parse_float(plain, rules.decimal_comma)
    if kind in (TYPE_DATE, TYPE_DATETIME):
        moment = parse_datetime(plain)
        assert moment is not None, plain  # value_type guarantees it
        return (_NAIVE_KIND if moment.tzinfo is None else _AWARE_KIND), moment
    return _TEXT_KEY


class _OrderKeys:
    """Comparable keys of one column's cells; each distinct cell text is read once.

    Memory grows with the number of distinct texts of the column, like its
    value counts.
    """

    __slots__ = ("cache", "fold", "na", "rules")

    def __init__(self, rules: _Rules, na: set[str], fold: bool) -> None:
        self.rules = rules
        self.na = na
        self.fold = fold
        self.cache: dict[str, _OrderKey] = {}

    def keys(self, cells: Iterable[str]) -> list[_OrderKey]:
        cache = self.cache
        found = []
        for cell in cells:
            key = cache.get(cell)
            if key is None:
                value = cell.strip()
                missing = (_fold_missing(value) if self.fold else value) in self.na
                key = cache[cell] = _MISSING_KEY if missing else _order_key(value, self.rules)
            found.append(key)
        return found


class _OrderAccumulator:
    """Rows that break the order of two columns (``--column-order``), batch by batch."""

    __slots__ = (
        "examples",
        "left",
        "lefts",
        "limit",
        "operator",
        "positions",
        "right",
        "rights",
        "skipped",
        "strict",
        "uncomparable",
        "uncomparable_examples",
        "violations",
    )

    def __init__(
        self,
        order: tuple[str, str, str],
        positions: tuple[int, int],
        keys: tuple[_OrderKeys, _OrderKeys],
        limit: int,
    ) -> None:
        self.left, self.operator, self.right = order
        self.strict = self.operator == "<"
        self.positions = positions
        self.lefts, self.rights = keys
        self.limit = limit
        self.skipped = 0
        self.violations = 0
        self.uncomparable = 0
        self.examples: list[tuple[int, str, str]] = []
        self.uncomparable_examples: list[tuple[int, str, str]] = []

    def update(self, batch: list[list[str]], start: int) -> None:
        """Check the rows of ``batch``, the first of which is data row ``start + 1``."""
        first, second = self.positions
        lefts = self.lefts.keys([row[first] for row in batch])
        rights = self.rights.keys([row[second] for row in batch])
        strict = self.strict
        for offset, ((left_kind, low), (right_kind, high)) in enumerate(
            zip(lefts, rights, strict=True)
        ):
            if left_kind == _MISSING_KIND or right_kind == _MISSING_KIND:
                self.skipped += 1
            elif left_kind != right_kind or left_kind == _TEXT_KIND:
                self.uncomparable += 1
                self._note(self.uncomparable_examples, batch[offset], start + offset + 1)
            # Same kind of number or moment: the values compare (ints and floats exactly).
            elif low > high or (strict and low == high):  # type: ignore[operator]
                self.violations += 1
                self._note(self.examples, batch[offset], start + offset + 1)

    def _note(self, examples: list[tuple[int, str, str]], row: list[str], number: int) -> None:
        if len(examples) < self.limit:
            first, second = self.positions
            examples.append((number, row[first].strip(), row[second].strip()))

    def finish(self, total: int) -> OrderProfile:
        return OrderProfile(
            left=self.left,
            operator=self.operator,
            right=self.right,
            checked=total - self.skipped,
            skipped=self.skipped,
            violations=self.violations,
            uncomparable=self.uncomparable,
            examples=tuple(self.examples),
            uncomparable_examples=tuple(self.uncomparable_examples),
        )


def _order_accumulators(
    header: list[str],
    orders: Iterable[tuple[str, str, str]],
    rules: _Rules,
    na: set[str],
    fold: bool,
    limit: int,
) -> list[_OrderAccumulator]:
    """One accumulator per distinct order whose two columns are in ``header``.

    Orders naming an unknown column are left out here: ``evaluate`` reports
    those names as missing required columns. Orders on the same column share
    its cache of keys.
    """
    position = {name: i for i, name in enumerate(header)}
    caches: dict[int, _OrderKeys] = {}
    accumulators = []
    for order in orders:
        left, _, right = order
        if left not in position or right not in position:
            continue
        positions = position[left], position[right]
        keys = tuple(caches.setdefault(p, _OrderKeys(rules, na, fold)) for p in positions)
        accumulators.append(_OrderAccumulator(order, positions, (keys[0], keys[1]), limit))
    return accumulators


class _ConditionalAccumulator:
    """Rows that lack a column another column's value requires (``--require-when``)."""

    __slots__ = (
        "checked",
        "examples",
        "fold",
        "limit",
        "missing",
        "na",
        "positions",
        "rule",
        "values",
    )

    def __init__(
        self,
        rule: tuple[str, str, tuple[str, ...]],
        positions: tuple[int, int],
        na: set[str],
        fold: bool,
        limit: int,
    ) -> None:
        self.rule = rule
        self.values = frozenset(rule[2])
        self.positions = positions
        self.na = na
        self.fold = fold
        self.limit = limit
        self.checked = 0
        self.missing = 0
        self.examples: list[tuple[int, str]] = []

    def update(self, batch: list[list[str]], start: int) -> None:
        """Check the rows of ``batch``, the first of which is data row ``start + 1``."""
        target, condition = self.positions
        values = self.values
        na = self.na
        fold = self.fold
        for offset, row in enumerate(batch):
            when = row[condition].strip()
            if when not in values:
                continue
            self.checked += 1
            value = row[target].strip()
            if (_fold_missing(value) if fold else value) in na:
                self.missing += 1
                if len(self.examples) < self.limit:
                    self.examples.append((start + offset + 1, when))

    def finish(self) -> ConditionalProfile:
        column, when, values = self.rule
        return ConditionalProfile(
            column=column,
            when=when,
            values=values,
            checked=self.checked,
            missing=self.missing,
            examples=tuple(self.examples),
        )


def _conditional_accumulators(
    header: list[str],
    rules: Iterable[tuple[str, str, tuple[str, ...]]],
    na: set[str],
    fold: bool,
    limit: int,
) -> list[_ConditionalAccumulator]:
    """One accumulator per distinct requirement whose two columns are in ``header``.

    Requirements naming an unknown column are left out here: ``evaluate``
    reports those names as missing required columns.
    """
    position = {name: i for i, name in enumerate(header)}
    return [
        _ConditionalAccumulator(rule, (position[rule[0]], position[rule[1]]), na, fold, limit)
        for rule in rules
        if rule[0] in position and rule[1] in position
    ]


# --column-sum: a context large enough that adding the numbers read below
# never rounds.
_EXACT = Context(prec=MAX_PREC, Emax=MAX_EMAX, Emin=MIN_EMIN)
_NOT_A_NUMBER = object()  # a present cell that is not a number
_ZERO = Decimal(0)
_SumValue = Decimal | object | None  # None: a missing cell
# Numbers as inference reads them (an int is a float without a decimal part),
# with an exponent of at most three digits: an exact sum with 1e-999999999
# would need a billion digits, so such values are not added.
_SUM_NUMBER_RE = {
    mark: re.compile(rf"^[+-]?(\d+{mark}\d*|{mark}\d+|\d+)([eE][+-]?\d{{1,3}})?$", re.ASCII)
    for mark in (r"\.", ",")
}


def _sum_values(cells: list[str], rules: _Rules, na: set[str], fold: bool) -> list[_SumValue]:
    """The exact numbers of one column's ``cells``, read with ``rules``.

    Missing cells (empty or ``na``) are ``None``, and present cells that are
    not numbers ``_NOT_A_NUMBER``. Nothing is cached, so memory does not grow
    with the number of distinct amounts.
    """
    stripped = [cell.strip() for cell in cells]
    keys = map(_fold_missing, stripped) if fold else stripped
    present = [key not in na for key in keys]
    plain = _plain_values(list(compress(stripped, present)), rules)
    if rules.decimal_comma:
        number = _SUM_NUMBER_RE[","].match
        parsed = iter([Decimal(v.replace(",", ".")) if number(v) else _NOT_A_NUMBER for v in plain])
    else:
        number = _SUM_NUMBER_RE[r"\."].match
        parsed = iter([Decimal(v) if number(v) else _NOT_A_NUMBER for v in plain])
    return [next(parsed) if here else None for here in present]


class _SumAccumulator:
    """Rows whose total is not the sum of its parts (``--column-sum``), batch by batch."""

    __slots__ = (
        "added",
        "columns",
        "examples",
        "limit",
        "mismatches",
        "positions",
        "skipped",
        "spec",
        "tolerance",
        "uncomparable",
        "uncomparable_examples",
    )

    def __init__(
        self,
        spec: tuple[str, tuple[str, ...], tuple[str, ...]],
        positions: tuple[int, ...],
        tolerance: Decimal,
        limit: int,
    ) -> None:
        self.spec = spec
        total, add, subtract = spec
        self.columns = (total, *add, *subtract)  # the name of each position
        self.positions = positions  # the total's, then the parts'
        self.added = len(add)  # the parts after the total that are added
        self.tolerance = tolerance
        self.limit = limit
        self.skipped = 0
        self.mismatches = 0
        self.uncomparable = 0
        self.examples: list[tuple[int, str, str]] = []
        self.uncomparable_examples: list[tuple[int, str, str]] = []

    def update(
        self,
        batch: list[list[str]],
        start: int,
        read: Mapping[int, list[_SumValue]],
        unreadable: Mapping[int, set[int]],
    ) -> None:
        """Check the rows of ``batch``, the first of which is data row ``start + 1``.

        ``read`` holds the numbers of each column of the batch and
        ``unreadable`` the offsets of its cells that are not numbers, by
        position (``_NOT_A_NUMBER`` is found by identity: comparing it with a
        ``Decimal`` would be slow).
        """
        first, *others = self.positions
        bad = set().union(*(unreadable[p] for p in self.positions))
        totals = read[first]
        # A missing part counts as 0.
        parts = [[_ZERO if v is None else v for v in read[p]] for p in others]
        added = self.added
        tolerance = self.tolerance
        with localcontext(_EXACT):
            for offset, cells in enumerate(zip(totals, *parts, strict=True)):
                total = cells[0]
                if total is None:
                    self.skipped += 1
                elif offset in bad:
                    self.uncomparable += 1
                    if len(self.uncomparable_examples) < self.limit:
                        index = next(i for i, c in enumerate(cells) if c is _NOT_A_NUMBER)
                        value = batch[offset][self.positions[index]].strip()
                        self.uncomparable_examples.append(
                            (start + offset + 1, self.columns[index], value)
                        )
                else:
                    amount = sum(cells[1 : added + 1]) - sum(cells[added + 1 :])
                    if abs(total - amount) > tolerance:
                        self.mismatches += 1
                        if len(self.examples) < self.limit:
                            value = batch[offset][first].strip()
                            self.examples.append((start + offset + 1, value, str(amount)))

    def finish(self, total: int) -> SumProfile:
        name, add, subtract = self.spec
        return SumProfile(
            total=name,
            add=add,
            subtract=subtract,
            tolerance=str(self.tolerance),
            checked=total - self.skipped,
            skipped=self.skipped,
            mismatches=self.mismatches,
            uncomparable=self.uncomparable,
            examples=tuple(self.examples),
            uncomparable_examples=tuple(self.uncomparable_examples),
        )


class _SumChecks:
    """Every ``--column-sum`` of a pass; each column is read once per batch."""

    __slots__ = ("accumulators", "fold", "na", "positions", "rules")

    def __init__(
        self,
        header: list[str],
        sums: Iterable[tuple[str, tuple[str, ...], tuple[str, ...]]],
        tolerance: Decimal,
        rules: _Rules,
        na: set[str],
        fold: bool,
        limit: int,
    ) -> None:
        """One accumulator per distinct sum whose columns are all in ``header``.

        Sums naming an unknown column are left out here: ``evaluate`` reports
        those names as missing required columns.
        """
        position = {name: i for i, name in enumerate(header)}
        self.accumulators = []
        for spec in sums:
            total, add, subtract = spec
            names = (total, *add, *subtract)
            if all(name in position for name in names):
                positions = tuple(position[name] for name in names)
                self.accumulators.append(_SumAccumulator(spec, positions, tolerance, limit))
        self.positions = sorted({p for acc in self.accumulators for p in acc.positions})
        self.rules = rules
        self.na = na
        self.fold = fold

    def update(self, batch: list[list[str]], start: int) -> None:
        """Check the rows of ``batch``, the first of which is data row ``start + 1``."""
        read = {
            p: _sum_values([row[p] for row in batch], self.rules, self.na, self.fold)
            for p in self.positions
        }
        unreadable = {
            p: {i for i, v in enumerate(values) if v is _NOT_A_NUMBER} for p, values in read.items()
        }
        for accumulator in self.accumulators:
            accumulator.update(batch, start, read, unreadable)

    def finish(self, total: int) -> tuple[SumProfile, ...]:
        return tuple(accumulator.finish(total) for accumulator in self.accumulators)


@dataclass(frozen=True)
class _Profiled:
    columns: list[ColumnProfile]
    rows: int
    duplicate_rows: int
    keys: tuple[KeyProfile, ...] = ()
    domains: tuple[DomainProfile, ...] = ()
    patterns: tuple[PatternProfile, ...] = ()
    check_digits: tuple[CheckDigitProfile, ...] = ()
    presences: tuple[PresenceProfile, ...] = ()
    orders: tuple[OrderProfile, ...] = ()
    variants: tuple[VariantProfile, ...] = ()
    scientific: tuple[ScientificProfile, ...] = ()
    mojibake: tuple[MojibakeProfile, ...] = ()
    date_serials: tuple[DateSerialProfile, ...] = ()
    formulas: tuple[FormulaProfile, ...] = ()
    untrimmed_values: tuple[UntrimmedProfile, ...] = ()
    conditionals: tuple[ConditionalProfile, ...] = ()
    lost_zeros: tuple[LostZerosProfile, ...] = ()
    sums: tuple[SumProfile, ...] = ()
    decimals: tuple[DecimalsProfile, ...] = ()


def _columns(
    batch: list[list[str]],
    selected: list[int] | None,
    pick: Callable[[list[str]], tuple[str, ...]] | None,
) -> Iterable[Sequence[str]]:
    """The cells of ``batch`` column by column: every column, or the ``selected`` ones."""
    if selected is None:
        return zip(*batch, strict=True)
    if pick is None:  # a single selected column: itemgetter would return bare values
        return [[row[selected[0]] for row in batch]]
    return zip(*map(pick, batch), strict=True)


_MAX_LISTED = 10  # header names listed in a column selection error


def _selection(header: list[str], columns: Sequence[str] | None) -> list[int] | None:
    """Positions of the selected ``columns`` in ``header``, in the order given.

    ``None`` selects every column. Repeated names count once. A name that is
    not in the header raises ``ColumnSelectionError``, which names the header
    columns and a column that only differs by surrounding whitespace.
    """
    if columns is None:
        return None
    names = list(dict.fromkeys(columns))
    if not names:
        raise ColumnSelectionError("no columns selected")
    position = {name: i for i, name in enumerate(header)}
    missing = [name for name in names if name not in position]
    if missing:
        quoted = ", ".join(f"'{name}'" for name in missing)
        noun = "column" if len(missing) == 1 else "columns"
        verb = "is" if len(missing) == 1 else "are"
        listed = ", ".join(header[:_MAX_LISTED]) + (", ..." if len(header) > _MAX_LISTED else "")
        message = f"selected {noun} {quoted} {verb} not in the header (columns: {listed})"
        near = [h for h in header if h.strip() in {name.strip() for name in missing}]
        raise ColumnSelectionError(message + (f"; did you mean '{near[0]}'?" if near else ""))
    return [position[name] for name in names]


def _validate_top_n(top_n: int) -> None:
    """Validate the public API top-N limit before consuming input iterables."""
    if isinstance(top_n, bool) or not isinstance(top_n, int):
        raise ValueError("top_n must be a non-negative integer")
    if top_n < 0:
        raise ValueError("top_n must be 0 or greater")


def profile_rows(
    header: list[str],
    rows: Iterable[list[str]],
    decimal_comma: bool = False,
    na_tokens: Iterable[str] = (),
    top_n: int = TOP_N,
    thousands: str | None = None,
    date_order: str | None = None,
    bool_words: BoolWords = (),
    number_affixes: tuple[str, ...] = (),
    accounting_negatives: bool = False,
    columns: Sequence[str] | None = None,
    unique_keys: Iterable[Iterable[str]] = (),
    allowed_values: Mapping[str, Iterable[str]] | None = None,
    patterns: Mapping[str, str] | None = None,
    month_names: bool = False,
    na_ignore_case: bool = False,
    check_digits: Mapping[str, str] | None = None,
    required_values: Mapping[str, Iterable[str]] | None = None,
    column_orders: Iterable[tuple[str, str, str]] = (),
    consistent_values: Iterable[str] = (),
    forbid_scientific: Iterable[str] = (),
    forbid_mojibake: Iterable[str] = (),
    forbid_date_serial: Iterable[str] = (),
    forbid_formula: Iterable[str] = (),
    forbid_untrimmed: Iterable[str] = (),
    required_when: Iterable[tuple[str, str, Iterable[str]]] = (),
    forbid_lost_zeros: Mapping[str, int] | None = None,
    column_sums: Iterable[tuple[str, Iterable[str], Iterable[str]]] = (),
    sum_tolerance: str | int | Decimal = 0,
    max_decimals: Mapping[str, int] | None = None,
) -> _Profiled:
    """Profile ``rows`` in a single pass; each row must have ``len(header)`` cells.

    Cells whose stripped text is one of ``na_tokens`` count as missing, like
    empty cells. They are removed from the counters once, after the pass, so
    they cost nothing per row.

    ``duplicate_rows`` counts rows that exactly repeat an earlier row. Rows are
    compared by a 128-bit BLAKE2b fingerprint of their cell texts instead of
    being stored, so a false match would need a hash collision (probability
    below 1e-20 even for billions of rows).

    ``thousands``, ``date_order``, ``bool_words``, ``number_affixes`` and
    ``month_names`` are validated before any row is read and raise
    ``ValueError`` when unsupported or contradictory (``month_names`` needs a
    ``date_order``).

    ``columns`` limits the profile to those header names, in that order; a
    name that is not in the header raises ``ColumnSelectionError`` before any
    row is read. Duplicate rows still compare whole rows.

    ``unique_keys`` are composite keys, each a sequence of column names, whose
    uniqueness is measured in the same pass (see ``KeyProfile``). Rows are
    read whole, so a key may use columns that ``columns`` leaves out. A key
    with an unknown name is skipped (``evaluate`` reports it); an empty key
    raises ``ValueError``. Without keys the pass does no extra work.

    ``allowed_values`` maps column names to the values their non-missing
    cells may hold (see ``DomainProfile``). It is checked after the pass,
    once per distinct value, so it costs neither a pass nor memory. A name
    that is not profiled is skipped (``evaluate`` reports it); an empty list
    or value raises ``ValueError`` before any row is read.

    ``patterns`` maps column names to regular expressions their non-missing
    values must match as a whole (see ``PatternProfile``). Like
    ``allowed_values``, each distinct value is matched once after the pass;
    a name that is not profiled is skipped, and an empty or invalid pattern
    raises ``ValueError`` before any row is read.

    ``na_ignore_case`` matches ``na_tokens`` after Unicode case folding and NFC,
    so ``S/D`` and ``s/d`` are both missing for the token ``s/d``; without
    ``na_tokens`` it raises ``ValueError`` before any row is read.

    ``check_digits`` maps column names to a check-digit scheme from
    ``checkdigits.SCHEMES`` (see ``CheckDigitProfile``). Like ``patterns``,
    each distinct value is checked once after the pass; a name that is not
    profiled is skipped, and an unknown scheme raises ``ValueError`` before
    any row is read.

    ``required_values`` maps column names to values that at least one
    non-missing cell must hold (see ``PresenceProfile``). Each listed value is
    looked up once after the pass; a name that is not profiled is skipped,
    and an empty list or value raises ``ValueError`` before any row is read.

    ``column_orders`` are ``(left, operator, right)`` triples, such as
    ``("Despacho", "<=", "Entrega")``: each row's two values must keep that
    order (see ``OrderProfile``). They are checked in the same pass, one
    comparison per row, and each distinct cell text of the two columns is
    read once. Rows are read whole, so the columns may be left out by
    ``columns``. An order with an unknown name is skipped (``evaluate``
    reports it); an invalid one raises ``ValueError`` before any row is read.
    Without orders the pass does no extra work.

    ``consistent_values`` names columns whose values must each be written one
    way (see ``VariantProfile``). Each distinct value is folded once after the
    pass, so it costs no extra pass; a name that is not profiled is skipped.

    ``forbid_scientific`` names columns whose values must not be written in
    scientific notation (see ``ScientificProfile``). Like ``patterns``, each
    distinct value is tested once after the pass; a name that is not profiled
    is skipped.

    ``forbid_mojibake`` names columns whose values must not hold text garbled
    by a wrong encoding (see ``MojibakeProfile``). Only the distinct values
    that could be garbled are decoded, once, after the pass; a name that is
    not profiled is skipped.

    ``forbid_date_serial`` names columns whose values must not be spreadsheet
    date serials (see ``DateSerialProfile``). Only the distinct values that
    start with a digit are matched, once, after the pass; a name that is not
    profiled is skipped.

    ``forbid_formula`` names columns whose values must not be read as
    formulas by a spreadsheet (see ``FormulaProfile``). Only the distinct
    values that start with ``=``, ``+``, ``-`` or ``@`` are tested, once,
    after the pass; a name that is not profiled is skipped.

    ``forbid_untrimmed`` names columns whose non-missing cells must not have
    surrounding whitespace (see ``UntrimmedProfile``). Their padded cell texts
    are kept while the counts are stripped after the pass, with no extra pass;
    a name that is not profiled is skipped.

    ``required_when`` are ``(column, when, values)`` triples, such as
    ``("Fecha entrega", "Estado", ["Entregado"])``: every row whose ``when``
    cell holds one of ``values`` must have a non-missing ``column`` cell (see
    ``ConditionalProfile``). They are checked in the same pass, one set
    lookup per row and a strip of ``column`` on the rows that match. Rows are
    read whole, so the columns may be left out by ``columns``. A requirement
    with an unknown name is skipped (``evaluate`` reports it); an invalid one
    raises ``ValueError`` before any row is read. Without requirements the
    pass does no extra work.

    ``forbid_lost_zeros`` maps column names to the number of digits of their
    codes (2 to 64, see ``LostZerosProfile``): a value made of fewer digits
    lost its leading zeros. The widths are validated before any row is read;
    the distinct values are tested once, after the pass; a name that is not
    profiled is skipped.

    ``column_sums`` are ``(total, add, subtract)`` triples, such as
    ``("Total", ["Subtotal", "IVA"], ["Descuento"])``: each row's ``total``
    must be the sum of its ``add`` columns minus its ``subtract`` columns,
    within ``sum_tolerance`` (a decimal text such as ``"0.01"``, an int or a
    ``Decimal``; 0 by default), added exactly (see ``SumProfile``). They are
    checked in the same pass, and each distinct cell text of the columns is
    read once. Rows are read whole, so the columns may be left out by
    ``columns``. A sum with an unknown name is skipped (``evaluate`` reports
    it); an invalid sum or tolerance raises ``ValueError`` before any row is
    read. Without sums the pass does no extra work.

    ``max_decimals`` maps column names to the most decimal places their
    numbers may need (0 to 64, see ``DecimalsProfile``). The limits are
    validated before any row is read; the distinct values are read once,
    after the pass, with the reading rules; a name that is not profiled is
    skipped.
    """
    _validate_top_n(top_n)
    # Materialize one-shot iterables before validation and missing-cell accounting.
    na_tokens = tuple(na_tokens)
    check_na_ignore_case(na_ignore_case, na_tokens)
    rules = _reading_rules(
        decimal_comma,
        thousands,
        date_order,
        bool_words,
        number_affixes,
        accounting_negatives,
        month_names,
    )
    domains = {name: allowed_list(values) for name, values in (allowed_values or {}).items()}
    formats = {name: compile_pattern(pattern) for name, pattern in (patterns or {}).items()}
    schemes = {name: check_scheme(scheme) for name, scheme in (check_digits or {}).items()}
    presences = {name: required_list(values) for name, values in (required_values or {}).items()}
    orders = list(dict.fromkeys(column_order(*order) for order in column_orders))
    conditions = list(dict.fromkeys(conditional_requirement(*rule) for rule in required_when))
    sums = list(dict.fromkeys(column_sum(*spec) for spec in column_sums))
    tolerance = check_sum_tolerance(sum_tolerance)
    consistent = set(consistent_values)
    exact = set(forbid_scientific)
    garbled = set(forbid_mojibake)
    serials = set(forbid_date_serial)
    formulas = set(forbid_formula)
    padded = set(forbid_untrimmed)
    widths = {name: code_width(width) for name, width in (forbid_lost_zeros or {}).items()}
    limits = {name: check_places(places) for name, places in (max_decimals or {}).items()}
    selected = _selection(header, columns)
    accumulators = [
        _ColumnAccumulator(name)
        for name in (header if selected is None else [header[i] for i in selected])
    ]
    counters = [acc.counts for acc in accumulators]
    # Selected cells of each row, as a tuple (itemgetter returns a bare value
    # for one position, hence the one-element case).
    pick = None if selected is None or len(selected) < 2 else itemgetter(*selected)
    seen: set[bytes] = set()
    na = {token.strip() for token in na_tokens} | {""}
    if na_ignore_case:
        na = {_fold_missing(token) for token in na}
    keys = _key_accumulators(header, unique_keys, top_n)
    order_checks = _order_accumulators(header, orders, rules, na, na_ignore_case, top_n)
    condition_checks = _conditional_accumulators(header, conditions, na, na_ignore_case, top_n)
    sum_checks = _SumChecks(header, sums, tolerance, rules, na, na_ignore_case, top_n)
    total = 0
    # Work on batches of rows transposed into columns, so counting runs inside
    # Counter.update (implemented in C) instead of one Python step per cell.
    # Cells are counted as read; stripping, untrimmed counts and missing cells
    # are resolved afterwards, once per distinct value (see strip_counts).
    # Only one batch is held in memory at a time.
    it = iter(rows)
    while batch := list(islice(it, _BATCH_ROWS)):
        for order in order_checks:
            order.update(batch, total)
        for condition in condition_checks:
            condition.update(batch, total)
        sum_checks.update(batch, total)
        total += len(batch)
        seen.update(map(_row_digest, batch))
        for key in keys:
            key.update(batch, na, na_ignore_case)
        # The transposed batch is built inside the loop header, so nothing keeps
        # it alive while the next batch is read (one batch in memory at a time).
        for counter, column in zip(counters, _columns(batch, selected, pick), strict=True):
            counter.update(column)
    for acc in accumulators:
        acc.strip_counts(na, na_ignore_case, keep_padded=acc.name in padded)
    return _Profiled(
        columns=[acc.finish(total, top_n, rules) for acc in accumulators],
        rows=total,
        duplicate_rows=total - len(seen),
        keys=tuple(key.finish(total) for key in keys),
        domains=tuple(
            _domain(acc, domains[acc.name], top_n) for acc in accumulators if acc.name in domains
        ),
        patterns=tuple(
            _pattern(acc, formats[acc.name], top_n) for acc in accumulators if acc.name in formats
        ),
        check_digits=tuple(
            _check_digit(acc, schemes[acc.name], top_n)
            for acc in accumulators
            if acc.name in schemes
        ),
        presences=tuple(
            _presence(acc, presences[acc.name]) for acc in accumulators if acc.name in presences
        ),
        orders=tuple(order.finish(total) for order in order_checks),
        variants=tuple(_variants(acc, top_n) for acc in accumulators if acc.name in consistent),
        scientific=tuple(_scientific(acc, top_n) for acc in accumulators if acc.name in exact),
        mojibake=tuple(_mojibake(acc, top_n) for acc in accumulators if acc.name in garbled),
        date_serials=tuple(
            _date_serials(acc, top_n) for acc in accumulators if acc.name in serials
        ),
        formulas=tuple(
            _formulas(acc, rules, top_n) for acc in accumulators if acc.name in formulas
        ),
        untrimmed_values=tuple(
            _untrimmed(acc, top_n) for acc in accumulators if acc.name in padded
        ),
        conditionals=tuple(condition.finish() for condition in condition_checks),
        lost_zeros=tuple(
            _lost_zeros(acc, widths[acc.name], top_n) for acc in accumulators if acc.name in widths
        ),
        sums=sum_checks.finish(total),
        decimals=tuple(
            _decimals(acc, limits[acc.name], rules, top_n)
            for acc in accumulators
            if acc.name in limits
        ),
    )


def _domain(acc: _ColumnAccumulator, allowed: tuple[str, ...], top_n: int) -> DomainProfile:
    """The cells of ``acc`` (stripped, without missing ones) whose value is not ``allowed``."""
    permitted = set(allowed)
    unexpected, examples = _outside(acc.counts, permitted.__contains__, top_n)
    return DomainProfile(column=acc.name, allowed=allowed, unexpected=unexpected, examples=examples)


def _presence(acc: _ColumnAccumulator, required: tuple[str, ...]) -> PresenceProfile:
    """The ``required`` values that no cell of ``acc`` (stripped, non-missing) holds."""
    # After strip_counts, the counts hold only stripped, non-missing values,
    # each with a positive count.
    absent = tuple(value for value in required if value not in acc.counts)
    return PresenceProfile(column=acc.name, required=required, absent=absent)


def _variants(acc: _ColumnAccumulator, top_n: int) -> VariantProfile:
    """The values of ``acc`` (stripped, non-missing) that share a ``variant_key``."""
    # One key per distinct value; a list only for the keys with a second spelling.
    first: dict[str, str] = {}
    spellings: dict[str, list[str]] = {}
    for value in acc.counts:
        key = variant_key(value)
        seen = first.setdefault(key, value)
        if seen is not value:
            spellings.setdefault(key, [seen]).append(value)
    counts = acc.counts
    groups: list[tuple[tuple[str, int], ...]] = []
    cells = 0
    # In the order of each group's first spelling; the most common spelling
    # first in each group, first seen on ties (sorted is stable).
    for key in (key for key in first if key in spellings):
        group = sorted(((value, counts[value]) for value in spellings[key]), key=_minus_cells)
        groups.append(tuple(group))
        cells += sum(count for _, count in group[1:])
    examples = heapq.nlargest(top_n, groups, key=_cells_to_fix)
    return VariantProfile(
        column=acc.name, groups=len(groups), cells=cells, examples=tuple(examples)
    )


def _minus_cells(spelling: tuple[str, int]) -> int:
    return -spelling[1]


def _cells_to_fix(group: tuple[tuple[str, int], ...]) -> int:
    """The cells of ``group`` not written like its first (most common) spelling."""
    return sum(count for _, count in group[1:])


def _pattern(acc: _ColumnAccumulator, pattern: re.Pattern[str], top_n: int) -> PatternProfile:
    """The cells of ``acc`` (stripped, without missing ones) whose value does not match."""
    mismatched, examples = _outside(acc.counts, pattern.fullmatch, top_n)
    return PatternProfile(
        column=acc.name, pattern=pattern.pattern, mismatched=mismatched, examples=examples
    )


def _scientific(acc: _ColumnAccumulator, top_n: int) -> ScientificProfile:
    """The cells of ``acc`` (stripped, without missing ones) written in scientific notation."""
    # Only values with an E can match: selecting them first is about 15 times
    # faster than matching every distinct value (dicts keep the order of the
    # counts, so ties still list the first seen value first).
    candidates = Counter({v: n for v, n in acc.counts.items() if "E" in v or "e" in v})
    cells, examples = _outside(candidates, _not_scientific, top_n)
    return ScientificProfile(column=acc.name, cells=cells, examples=examples)


def _not_scientific(value: str) -> bool:
    return _SCIENTIFIC.fullmatch(value) is None


def _mojibake(acc: _ColumnAccumulator, top_n: int) -> MojibakeProfile:
    """The cells of ``acc`` (stripped, without missing ones) garbled by a wrong encoding."""
    # Only values with a lead and a continuation character in a row, or
    # U+FFFD, can be garbled; selecting them first decodes nothing for most
    # values (dicts keep the order of the counts, so ties still list the first
    # seen value first).
    candidates = Counter({v: n for v, n in acc.counts.items() if _MAYBE_GARBLED.search(v)})
    cells, examples = _outside(candidates, _not_mojibake, top_n)
    return MojibakeProfile(column=acc.name, cells=cells, examples=examples)


def _not_mojibake(value: str) -> bool:
    return unmojibake(value) is None


def _date_serials(acc: _ColumnAccumulator, top_n: int) -> DateSerialProfile:
    """The cells of ``acc`` (stripped, without missing ones) that are spreadsheet date serials."""
    # Only values that start with a digit from 1 to 9 can be serials:
    # selecting them first matches nothing for text and for dates written
    # with a leading zero (05/11/2026); dicts keep the order of the counts, so
    # ties still list the first seen value first.
    candidates = Counter({v: n for v, n in acc.counts.items() if "1" <= v[:1] <= "9"})
    cells, examples = _outside(candidates, _not_date_serial, top_n)
    return DateSerialProfile(column=acc.name, cells=cells, examples=examples)


def _not_date_serial(value: str) -> bool:
    return not is_date_serial(value)


def _formulas(acc: _ColumnAccumulator, rules: _Rules, top_n: int) -> FormulaProfile:
    """The cells of ``acc`` (stripped, without missing ones) a spreadsheet reads as formulas."""
    # Only values that start with = + - or @ can be formulas: selecting them
    # first tests nothing for most text (dicts keep the order of the counts,
    # so ties still list the first seen value first). Signed values are
    # numbers when the column's reading rules make them int or float.
    candidates = Counter({v: n for v, n in acc.counts.items() if v[:1] in _FORMULA_FIRST})
    signed = [v for v in candidates if v[0] in _SIGNS]
    plain = _plain_values(signed, rules)
    decimal_comma = rules.decimal_comma
    safe = {
        value
        for value, number in zip(signed, plain, strict=True)
        if len(value) == 1 or value_type(number, decimal_comma) in _NUMBER_TYPES
    }
    cells, examples = _outside(candidates, safe.__contains__, top_n)
    return FormulaProfile(column=acc.name, cells=cells, examples=examples)


def _check_digit(acc: _ColumnAccumulator, scheme: str, top_n: int) -> CheckDigitProfile:
    """The cells of ``acc`` (stripped, without missing ones) that are not valid ``scheme`` ids."""
    invalid, examples = _outside(acc.counts, validator(scheme), top_n)
    return CheckDigitProfile(column=acc.name, scheme=scheme, invalid=invalid, examples=examples)


def _lost_zeros(acc: _ColumnAccumulator, width: int, top_n: int) -> LostZerosProfile:
    """The cells of ``acc`` (stripped, without missing ones) that lost their leading zeros."""
    # Inlined has_lost_zeros (the width is already valid): one length test and
    # one set test per distinct value, with no regular expression.
    digits = _ASCII_DIGITS.issuperset

    def kept(value: str) -> bool:
        return len(value) >= width or not digits(value)

    cells, examples = _outside(acc.counts, kept, top_n)
    return LostZerosProfile(column=acc.name, width=width, cells=cells, examples=examples)


def _decimals(acc: _ColumnAccumulator, places: int, rules: _Rules, top_n: int) -> DecimalsProfile:
    """The cells of ``acc`` (stripped, without missing ones) with more than ``places`` decimals."""
    values = list(acc.counts)
    plain = _plain_values(values, rules)
    mark = "," if rules.decimal_comma else "."
    number = _SUM_NUMBER_RE["," if rules.decimal_comma else r"\."].match
    excess = set()
    for value, text in zip(values, plain, strict=True):
        match = number(text)
        if match is None:
            continue  # not a number: --require-type's business
        if match[2] is None:
            # Without an exponent, the places are the written decimals
            # without trailing zeros (decimal_places would say the same,
            # about three times slower).
            needed = len(text.partition(mark)[2].rstrip("0"))
        else:
            needed = decimal_places(Decimal(text.replace(mark, ".")))
        if needed > places:
            excess.add(value)
    cells, examples = _outside(acc.counts, lambda value: value not in excess, top_n)
    return DecimalsProfile(column=acc.name, places=places, cells=cells, examples=examples)


def _untrimmed(acc: _ColumnAccumulator, top_n: int) -> UntrimmedProfile:
    """The non-missing cells of ``acc`` with surrounding whitespace, as read."""
    # strip_counts(keep_padded=True) kept exactly the cells it counted as
    # untrimmed; most_common is stable, so ties list the first seen text first.
    return UntrimmedProfile(
        column=acc.name, cells=acc.untrimmed, examples=tuple(acc.padded.most_common(top_n))
    )


def _outside(
    counts: Counter[str], accepts: Callable[[str], object], top_n: int
) -> tuple[int, tuple[tuple[str, int], ...]]:
    """The cells of ``counts`` whose value ``accepts`` rejects (returns a falsy result for).

    Returns their exact number and the ``top_n`` most frequent of their values
    with their cells, first seen on ties (``Counter.most_common`` order). Each
    distinct value is tested once, and the rejected values are streamed into
    ``heapq.nlargest`` instead of being copied, so a column whose values are
    all rejected needs no second copy of its counts.
    """
    cells = 0

    def rejected() -> Iterator[tuple[str, int]]:
        nonlocal cells
        for value, count in counts.items():
            if not accepts(value):
                cells += count
                yield value, count

    values = rejected()
    # nlargest is documented as sorted(..., reverse=True)[:n], stable on ties
    # like most_common; with n == 0 it reads nothing, hence the drain after it.
    examples = tuple(heapq.nlargest(top_n, values, key=itemgetter(1)))
    deque(values, maxlen=0)
    return cells, examples


def _report(
    result: _Profiled,
    source: Table | RowStream,
    na_tokens: tuple[str, ...],
    top_n: int,
    thousands: str | None,
    date_order: str | None,
    bool_words: BoolWords,
    number_affixes: tuple[str, ...],
    accounting_negatives: bool,
    columns: Sequence[str] | None,
    month_names: bool = False,
    na_ignore_case: bool = False,
) -> Report:
    """The ``Report`` of a profiled ``Table`` or ``RowStream`` and the options used."""
    return Report(
        rows=result.rows,
        duplicate_rows=result.duplicate_rows,
        truncated=source.truncated,
        columns=result.columns,
        delimiter=source.delimiter,
        delimiter_detected=source.delimiter_detected,
        na_tokens=na_tokens,
        top_n=top_n,
        compressed=source.compressed,
        untrimmed_columns=_untrimmed_names(source.header),
        encoding=source.encoding,
        sep_line=source.sep_line,
        skipped_lines=source.skipped_lines,
        skipped_footer=source.skipped_footer,
        trailing_delimiter=TrailingDelimiters(source.trailing_header, source.trailing_rows)
        if source.trailing_delimiter
        else None,
        thousands=thousands,
        date_order=date_order,
        bool_words=bool_words,
        number_affixes=check_number_affixes(number_affixes),
        accounting_negatives=accounting_negatives,
        month_names=month_names,
        header=tuple(source.header),
        selected_columns=None if columns is None else tuple(dict.fromkeys(columns)),
        keys=result.keys,
        domains=result.domains,
        patterns=result.patterns,
        na_ignore_case=na_ignore_case,
        check_digits=result.check_digits,
        presences=result.presences,
        orders=result.orders,
        variants=result.variants,
        scientific=result.scientific,
        mojibake=result.mojibake,
        date_serials=result.date_serials,
        formulas=result.formulas,
        untrimmed_values=result.untrimmed_values,
        conditionals=result.conditionals,
        lost_zeros=result.lost_zeros,
        sums=result.sums,
        decimals=result.decimals,
    )


def build_report(
    table: Table,
    decimal_comma: bool = False,
    na_tokens: Iterable[str] = (),
    top_n: int = TOP_N,
    thousands: str | None = None,
    date_order: str | None = None,
    bool_words: BoolWords = (),
    number_affixes: tuple[str, ...] = (),
    accounting_negatives: bool = False,
    columns: Sequence[str] | None = None,
    unique_keys: Iterable[Iterable[str]] = (),
    allowed_values: Mapping[str, Iterable[str]] | None = None,
    patterns: Mapping[str, str] | None = None,
    month_names: bool = False,
    na_ignore_case: bool = False,
    check_digits: Mapping[str, str] | None = None,
    required_values: Mapping[str, Iterable[str]] | None = None,
    column_orders: Iterable[tuple[str, str, str]] = (),
    consistent_values: Iterable[str] = (),
    forbid_scientific: Iterable[str] = (),
    forbid_mojibake: Iterable[str] = (),
    forbid_date_serial: Iterable[str] = (),
    forbid_formula: Iterable[str] = (),
    forbid_untrimmed: Iterable[str] = (),
    required_when: Iterable[tuple[str, str, Iterable[str]]] = (),
    forbid_lost_zeros: Mapping[str, int] | None = None,
    column_sums: Iterable[tuple[str, Iterable[str], Iterable[str]]] = (),
    sum_tolerance: str | int | Decimal = 0,
    max_decimals: Mapping[str, int] | None = None,
) -> Report:
    """Profile every column of an in-memory ``table``.

    ``decimal_comma`` makes float inference expect ``,`` as the decimal mark;
    ``na_tokens`` are extra cell texts counted as missing; ``top_n`` is how
    many most frequent values each column lists; ``thousands`` is the
    thousands separator of numbers; ``date_order`` (``"dmy"``, ``"mdy"`` or
    ``"ymd"``) reads dates such as ``05/10/2026`` in that order;
    ``bool_words`` are extra ``(true, false)`` word pairs such as
    ``("sí", "no")``; ``number_affixes`` are texts such as ``"$"`` or ``"kg"``
    removed from around numbers; ``accounting_negatives`` reads ``(1.234,56)``
    and ``1.234,56-`` as negative numbers; ``columns`` profiles only those
    header names, in that order; ``unique_keys`` are composite keys whose
    uniqueness is measured (``Report.keys``); ``allowed_values`` maps column
    names to the values they may hold (``Report.domains``); ``patterns``
    maps column names to regular expressions their values must match
    (``Report.patterns``); ``month_names``, with a ``date_order``, also reads
    Spanish or English month names such as ``05-oct-2026``; ``na_ignore_case``
    matches ``na_tokens`` after case folding and NFC (``Report.na_ignore_case``);
    ``check_digits`` maps column names to check-digit schemes such as
    ``"cuit"`` or ``"gtin"`` their values must satisfy (``Report.check_digits``);
    ``required_values`` maps column names to values that must each appear in
    at least one cell (``Report.presences``); ``column_orders`` are
    ``(left, operator, right)`` triples such as ``("Despacho", "<=", "Entrega")``
    whose order every row must keep (``Report.orders``); ``consistent_values``
    names columns whose values must each be written one way, not in several
    cases, accents or spacings (``Report.variants``); ``forbid_scientific``
    names columns whose values must not be written in scientific notation,
    as spreadsheets save long numbers (``Report.scientific``);
    ``forbid_mojibake`` names columns whose values must not hold text garbled
    by a wrong encoding, such as ``PeÃ±a`` for ``Peña`` (``Report.mojibake``);
    ``forbid_date_serial`` names date columns whose values must not be
    spreadsheet date serials, such as ``46331`` for 2026-11-05
    (``Report.date_serials``); ``forbid_formula`` names columns whose
    values a spreadsheet must not read as formulas, such as
    ``=HYPERLINK(...)`` (``Report.formulas``); ``forbid_untrimmed`` names
    columns whose non-missing cells must not have leading or trailing
    whitespace, such as ``"ALM01   "`` (``Report.untrimmed_values``);
    ``required_when`` are ``(column, when, values)`` triples such as
    ``("Fecha entrega", "Estado", ["Entregado"])``: a row whose ``when`` cell
    holds one of ``values`` must have ``column`` (``Report.conditionals``);
    ``forbid_lost_zeros`` maps code columns to their number of digits,
    such as ``{"Código DANE": 5}``: a value of fewer digits, such as
    ``5001`` for ``05001``, lost its leading zeros (``Report.lost_zeros``);
    ``column_sums`` are ``(total, add, subtract)`` triples such as
    ``("Total", ["Subtotal", "IVA"], [])``: each row's total must be the sum
    of its parts, within ``sum_tolerance`` (``Report.sums``); and
    ``max_decimals`` maps number columns to the most decimal places their
    values may need, such as ``{"Importe": 2}``: ``3.3000000000000003`` or
    ``1395.0528`` needs more (``Report.decimals``).
    """
    _validate_top_n(top_n)
    tokens = tuple(na_tokens)
    result = profile_rows(
        table.header,
        table.rows,
        decimal_comma,
        tokens,
        top_n,
        thousands,
        date_order,
        bool_words,
        number_affixes,
        accounting_negatives,
        columns,
        unique_keys,
        allowed_values,
        patterns,
        month_names,
        na_ignore_case,
        check_digits=check_digits,
        required_values=required_values,
        column_orders=column_orders,
        consistent_values=consistent_values,
        forbid_scientific=forbid_scientific,
        forbid_mojibake=forbid_mojibake,
        forbid_date_serial=forbid_date_serial,
        forbid_formula=forbid_formula,
        forbid_untrimmed=forbid_untrimmed,
        required_when=required_when,
        forbid_lost_zeros=forbid_lost_zeros,
        column_sums=column_sums,
        sum_tolerance=sum_tolerance,
        max_decimals=max_decimals,
    )
    return _report(
        result,
        table,
        tokens,
        top_n,
        thousands,
        date_order,
        bool_words,
        number_affixes,
        accounting_negatives,
        columns,
        month_names,
        na_ignore_case,
    )


def profile_file(
    path: PathArg,
    max_rows: int | None = None,
    delimiter: str = ",",
    decimal_comma: bool = False,
    na_tokens: Iterable[str] = (),
    top_n: int = TOP_N,
    encoding: str = DEFAULT_ENCODING,
    max_field_size: int | None = None,
    thousands: str | None = None,
    date_order: str | None = None,
    bool_words: BoolWords = (),
    number_affixes: tuple[str, ...] = (),
    accounting_negatives: bool = False,
    columns: Sequence[str] | None = None,
    unique_keys: Iterable[Iterable[str]] = (),
    allowed_values: Mapping[str, Iterable[str]] | None = None,
    patterns: Mapping[str, str] | None = None,
    skip_lines: int = 0,
    skip_footer: int = 0,
    month_names: bool = False,
    na_ignore_case: bool = False,
    check_digits: Mapping[str, str] | None = None,
    required_values: Mapping[str, Iterable[str]] | None = None,
    column_orders: Iterable[tuple[str, str, str]] = (),
    consistent_values: Iterable[str] = (),
    trailing_delimiter: bool = False,
    forbid_scientific: Iterable[str] = (),
    forbid_mojibake: Iterable[str] = (),
    forbid_date_serial: Iterable[str] = (),
    forbid_formula: Iterable[str] = (),
    forbid_untrimmed: Iterable[str] = (),
    required_when: Iterable[tuple[str, str, Iterable[str]]] = (),
    forbid_lost_zeros: Mapping[str, int] | None = None,
    column_sums: Iterable[tuple[str, Iterable[str], Iterable[str]]] = (),
    sum_tolerance: str | int | Decimal = 0,
    max_decimals: Mapping[str, int] | None = None,
) -> Report:
    """Stream ``path`` and profile it without loading the whole file into memory.

    ``path`` is a ``str`` or any path-like object; ``"-"`` reads standard input.

    Same rules and errors as ``reader.open_rows``; same result as
    ``build_report(read_table(...))``. ``skip_lines`` lines before the header
    are skipped (``Report.skipped_lines``), and ``skip_footer`` records after
    the data are dropped (``Report.skipped_footer``). With ``trailing_delimiter``
    lines may end with the delimiter (``reader.open_rows``; counted in
    ``Report.trailing_delimiter``). ``month_names``,
    ``na_ignore_case``, ``check_digits``, ``required_values``,
    ``column_orders``, ``consistent_values``, ``forbid_scientific``,
    ``forbid_mojibake``, ``forbid_date_serial``, ``forbid_formula``,
    ``forbid_untrimmed``, ``required_when``, ``forbid_lost_zeros``,
    ``column_sums``, ``sum_tolerance`` and ``max_decimals`` are as in
    ``build_report``.
    """
    _validate_top_n(top_n)
    tokens = tuple(na_tokens)
    with open_rows(
        path,
        max_rows=max_rows,
        delimiter=delimiter,
        encoding=encoding,
        max_field_size=max_field_size,
        skip_lines=skip_lines,
        skip_footer=skip_footer,
        trailing_delimiter=trailing_delimiter,
    ) as stream:
        result = profile_rows(
            stream.header,
            stream,
            decimal_comma,
            tokens,
            top_n,
            thousands,
            date_order,
            bool_words,
            number_affixes,
            accounting_negatives,
            columns,
            unique_keys,
            allowed_values,
            patterns,
            month_names,
            na_ignore_case,
            check_digits=check_digits,
            required_values=required_values,
            column_orders=column_orders,
            consistent_values=consistent_values,
            forbid_scientific=forbid_scientific,
            forbid_mojibake=forbid_mojibake,
            forbid_date_serial=forbid_date_serial,
            forbid_formula=forbid_formula,
            forbid_untrimmed=forbid_untrimmed,
            required_when=required_when,
            forbid_lost_zeros=forbid_lost_zeros,
            column_sums=column_sums,
            sum_tolerance=sum_tolerance,
            max_decimals=max_decimals,
        )
        return _report(
            result,
            stream,
            tokens,
            top_n,
            thousands,
            date_order,
            bool_words,
            number_affixes,
            accounting_negatives,
            columns,
            month_names,
            na_ignore_case,
        )
