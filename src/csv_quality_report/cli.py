"""Command-line entry point."""

from __future__ import annotations

import argparse
import io
import math
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unicodedata import category

from . import __version__
from .checkdigits import SCHEMES, check_scheme
from .checks import (
    CHECK_ALLOWED_VALUES,
    COLUMN_TYPES,
    Bound,
    TypeChangeRule,
    ValueRange,
    baseline_age_check,
    evaluate,
    mean_change_checks,
    missing_increase_checks,
    range_bounds_problem,
    row_drop_check,
    row_growth_check,
    schema_change_check,
)
from .clock import current_time, format_stamp
from .compare import compare_reports, load_baseline
from .errors import EXIT_CHECKS, CsvQualityError, OutputWriteError
from .inference import (
    DATE_ORDERS,
    bool_word_map,
    check_number_affixes,
    check_thousands,
    parse_datetime,
)
from .optionsfile import read_options_file
from .output import write_atomic
from .profile import (
    MAX_CODE_WIDTH,
    MAX_DECIMAL_PLACES,
    MIN_CODE_WIDTH,
    TOP_N,
    allowed_list,
    check_places,
    check_sum_tolerance,
    code_width,
    column_order,
    column_sum,
    compile_pattern,
    conditional_requirement,
    profile_file,
    required_list,
)
from .reader import (
    DEFAULT_ENCODING,
    DELIMITER_AUTO,
    PathArg,
    display_name,
    is_stdin,
    normalize_encoding,
)
from .render import render_json, render_markdown
from .valuesfile import ValuesFileError, read_values_file

OPTIONS_FILE = "--options-file"


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def _field_size_limit(text: str) -> int:
    """Keep the requested parser limit inside Python's C-sized integer range."""
    value = _positive_int(text)
    if value > sys.maxsize:
        raise argparse.ArgumentTypeError(f"must be <= {sys.maxsize}")
    return value


_DELIMITER_ALIASES = {"tab": "\t", "\\t": "\t", "comma": ",", "semicolon": ";", "pipe": "|"}


def _delimiter(text: str) -> str:
    """Accept one character, ``auto``, or an alias such as ``tab`` or ``semicolon``."""
    if text.lower() == DELIMITER_AUTO:
        return DELIMITER_AUTO
    value = _DELIMITER_ALIASES.get(text.lower(), text)
    if len(value) != 1:
        raise argparse.ArgumentTypeError(
            f"invalid delimiter: {text!r} (use one character, auto, or tab/comma/semicolon/pipe)"
        )
    if value in {'"', "\r", "\n"}:
        raise argparse.ArgumentTypeError(f"invalid delimiter: {text!r} (reserved character)")
    return value


def _na_tokens(text: str) -> tuple[str, ...]:
    """Parse ``NA,null,-`` into unique, stripped, non-empty tokens (order kept)."""
    tokens = tuple(dict.fromkeys(t.strip() for t in text.split(",") if t.strip()))
    if not tokens:
        raise argparse.ArgumentTypeError(f"invalid --na value: {text!r} (no tokens)")
    return tokens


def _percentage(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid percentage: {text!r}") from None
    if not 0.0 <= value <= 100.0:
        raise argparse.ArgumentTypeError("must be between 0 and 100")
    return value


def _growth(text: str) -> float:
    """A percentage of growth: finite and not negative, but it may exceed 100."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid percentage: {text!r}") from None
    if not 0.0 <= value < math.inf:
        raise argparse.ArgumentTypeError("must be a finite number of 0 or more")
    return value


_DURATION = re.compile(r"([0-9]+)([smhdw])")
_DURATION_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
# A duration needs at most a handful of digits for a realistic date range.
# Limit the raw option before regex matching or int() so adversarial values
# cannot hit Python's integer-string conversion cap or flood CLI diagnostics.
_MAX_DURATION_CHARS = 64


def _duration(text: str, option: str = "--max-baseline-age", shown: str | None = None) -> int:
    """Parse a duration such as ``36h`` or ``7d`` into seconds (a positive whole number)."""
    if len(text) > _MAX_DURATION_CHARS:
        raise argparse.ArgumentTypeError(
            f"invalid {option} value: duration exceeds {_MAX_DURATION_CHARS} characters (too long)"
        )
    match = _DURATION.fullmatch(text.strip())
    if match is None:
        raise argparse.ArgumentTypeError(
            f"invalid {option} value: {text if shown is None else shown!r} (use a positive "
            "whole number with s, m, h, d or w, such as 36h or 7d)"
        )
    count = int(match[1])
    if count == 0:
        raise argparse.ArgumentTypeError(
            f"invalid {option} value: {text if shown is None else shown!r} (use a positive "
            "whole number with s, m, h, d or w, such as 36h or 7d)"
        )
    return count * _DURATION_SECONDS[match[2]]


def _column_allowed(text: str) -> tuple[str, tuple[str, ...]]:
    """Parse ``NAME=V1,V2`` for --allowed-values (split at the last ``=``, values at commas)."""
    name, sep, values = text.rpartition("=")
    usage = f"invalid --allowed-values value: {text!r} (use NAME=VALUE,VALUE, such as "
    if not sep or not name:
        raise argparse.ArgumentTypeError(usage + "Moneda=PYG,USD)")
    try:
        return name, allowed_list(values.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(
            usage + "Moneda=PYG,USD; every value must be non-empty)"
        ) from None


def _column_allowed_file(text: str) -> tuple[str, tuple[str, ...], str]:
    """Parse ``NAME=FILE`` for --allowed-values-file (split at the last ``=``) and read FILE."""
    name, _, path = text.rpartition("=")
    if not name or not path:  # no "=" leaves the name empty
        raise argparse.ArgumentTypeError(
            f"invalid --allowed-values-file value: {text!r} (use NAME=FILE, such as "
            "SKU=productos.txt)"
        )
    try:
        return name, read_values_file(path), path
    except ValuesFileError as exc:
        # argparse already names the option.
        raise argparse.ArgumentTypeError(str(exc).removeprefix("--allowed-values-file ")) from None


def _column_required(text: str) -> tuple[str, tuple[str, ...]]:
    """Parse ``NAME=V1,V2`` for --require-values (split at the last ``=``, values at commas)."""
    name, sep, values = text.rpartition("=")
    usage = f"invalid --require-values value: {text!r} (use NAME=VALUE,VALUE, such as "
    if not sep or not name:
        raise argparse.ArgumentTypeError(usage + "Sucursal=La Paz,El Alto)")
    try:
        return name, required_list(values.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(
            usage + "Sucursal=La Paz,El Alto; every value must be non-empty)"
        ) from None


def _column_check_digit(text: str) -> tuple[str, str]:
    """Split ``NAME=SCHEME`` at the last '=' (scheme names have none, column names may)."""
    name, _, scheme = text.rpartition("=")
    if not name or not scheme:
        raise argparse.ArgumentTypeError(
            f"invalid --check-digit value: {text!r} (use NAME=SCHEME, such as CUIT=cuit; "
            f"schemes: {', '.join(SCHEMES)})"
        )
    try:
        check_scheme(scheme)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --check-digit value for {name!r}: {exc}"
        ) from None
    return name, scheme


def _column_pattern(text: str) -> tuple[str, str]:
    """Split at the first unescaped '='; headers may spell literal '=' as '\\='."""
    parts = re.split(r"(?<!\\)=", text, maxsplit=1)
    name, pattern = parts if len(parts) == 2 else ("", "")
    name = name.replace(r"\=", "=")
    if not name or not pattern:
        raise argparse.ArgumentTypeError(
            f"invalid --pattern value: {text!r} (use NAME=REGEX, such as CP=[0-9]{{4}})"
        )
    try:
        compile_pattern(pattern)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid --pattern value for {name!r}: {exc}") from None
    return name, pattern


def _column_age(text: str) -> tuple[str, int]:
    """Parse ``NAME=DURATION`` for --max-age (split at the last ``=``)."""
    name, sep, value = text.rpartition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(
            f"invalid --max-age value: {text!r} (use NAME=DURATION, such as Despacho=2d)"
        )
    return name, _duration(value, "--max-age", text)


def _column_ahead(text: str) -> tuple[str, int]:
    """Parse ``NAME=DURATION`` for --max-ahead (split at the last ``=``); 0 is allowed."""
    name, sep, value = text.rpartition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(
            f"invalid --max-ahead value: {text!r} (use NAME=DURATION, such as 'Fecha venta=0')"
        )
    if len(value) <= _MAX_DURATION_CHARS and _ZERO_DURATION.fullmatch(value.strip()):
        return name, 0  # no value may be later than the clock
    if len(value) <= _MAX_DURATION_CHARS and not _DURATION.fullmatch(value.strip()):
        raise argparse.ArgumentTypeError(
            f"invalid --max-ahead value: {text!r} (use 0 or a positive whole number with "
            "s, m, h, d or w, such as 0, 5m or 1d)"
        )
    return name, _duration(value, "--max-ahead", text)


# A zero duration for --max-ahead: 0, with or without a unit (0s, 00d).
_ZERO_DURATION = re.compile(r"0+[smhdw]?")


_UTC_OFFSET = re.compile(r"([+-])([0-9]{2}):([0-9]{2})")


def _utc_offset(text: str) -> timedelta:
    """Parse ``Z`` or ``±HH:MM`` (up to 14:00, minutes below 60) into a ``timedelta``."""
    if text.strip() in ("Z", "z"):
        return timedelta(0)
    match = _UTC_OFFSET.fullmatch(text.strip())
    if match is None or int(match[3]) >= 60 or (int(match[2]), int(match[3])) > (14, 0):
        raise argparse.ArgumentTypeError(
            f"invalid --utc-offset value: {text!r} (use Z or +HH:MM / -HH:MM, such as -04:00)"
        )
    offset = timedelta(hours=int(match[2]), minutes=int(match[3]))
    return -offset if match[1] == "-" else offset


def _non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {text!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return value


def _column_limit(text: str, option: str = "--max-missing-column") -> tuple[str, float]:
    """Parse ``NAME=PCT``; the last ``=`` separates them, so names may contain ``=``."""
    name, sep, value = text.rpartition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(f"invalid {option} value: {text!r} (use NAME=PCT)")
    return name, _percentage(value)


def _column_change(text: str) -> tuple[str, float]:
    """Parse ``NAME=PCT`` for --max-mean-change: a percentage of 0 or more, without a cap."""
    name, sep, value = text.rpartition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(
            f"invalid --max-mean-change value: {text!r} (use NAME=PCT, such as Importe=50)"
        )
    return name, _growth(value)


def _encoding(text: str) -> str:
    try:
        return normalize_encoding(text)
    except LookupError as exc:
        raise argparse.ArgumentTypeError(f"invalid --encoding value: {text!r} ({exc})") from None


_THOUSANDS_ALIASES = {".": ".", "dot": ".", ",": ",", "comma": ",", " ": " ", "space": " "}


def _thousands(text: str) -> str:
    value = _THOUSANDS_ALIASES.get(text.lower())
    if value is None:
        raise argparse.ArgumentTypeError(
            f"invalid --thousands value: {text!r} (use dot, comma or space)"
        )
    return value


def _bool_words(text: str) -> tuple[str, str]:
    """Parse ``sí,no`` into a (true word, false word) pair of stripped words."""
    words = [word.strip() for word in text.split(",")]
    if len(words) != 2 or not all(words):
        raise argparse.ArgumentTypeError(
            f"invalid --bool-words value: {text!r} (use TRUE,FALSE, e.g. sí,no)"
        )
    return words[0], words[1]


def _column_affixes(text: str) -> tuple[str, int]:
    """Parse ``NAME=N``; the last ``=`` separates them, so names may contain ``=``."""
    name, sep, value = text.rpartition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(f"invalid --max-affixes value: {text!r} (use NAME=N)")
    try:
        return name, _non_negative_int(value)
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError(f"invalid --max-affixes value: {text!r} ({exc})") from None


_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# The shape of an ISO 8601 date-time bound: date, time and an optional offset.
# Loose on purpose (any calendar values, any number of fraction digits), so
# _bound() can say why a value that looks like a date-time is not a valid one.
_ISO_DATETIME = (
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?"
    r"(?:Z|[+-][0-9]{2}(?::?[0-9]{2})?)?"
)
_ISO_DATETIME_RE = re.compile(_ISO_DATETIME)
# MIN:MAX, where a side is empty, a date-time (which contains colons) or any
# text without a colon. Date-times are tried first, so the colon that splits
# the range is the one between two bounds: 2026-10-01T08:00:2026-10-01T18:00.
_RANGE_SPEC_RE = re.compile(rf"\s*({_ISO_DATETIME}|[^:]*?)\s*:\s*({_ISO_DATETIME}|[^:]*?)\s*")


def _bound(text: str, option: str) -> Bound:
    """One side of a ``--range``: empty (open), an ISO date or date-time, or a finite number."""
    if not text:
        return None
    if _ISO_DATE_RE.fullmatch(text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"invalid --range value: {option!r} ({text!r} is not a valid date)"
            ) from None
    if _ISO_DATETIME_RE.fullmatch(text):
        moment = parse_datetime(text)
        if moment is None:
            raise argparse.ArgumentTypeError(
                f"invalid --range value: {option!r} ({text!r} is not a valid date-time)"
            )
        return moment
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid --range value: {option!r} ({text!r} is not a number, "
            "a YYYY-MM-DD date or an ISO 8601 date-time)"
        ) from None
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError(
            f"invalid --range value: {option!r} ({text!r} is not a finite number)"
        )
    return number


def _column_range(text: str) -> tuple[str, ValueRange]:
    """Parse ``NAME=MIN:MAX``; either bound may be empty, names may contain ``=``."""
    name, sep, spec = text.rpartition("=")
    match = _RANGE_SPEC_RE.fullmatch(spec)
    # A lone date-time would split inside its time (2026-10-01T08 and 00).
    if not sep or not name or match is None or _ISO_DATETIME_RE.fullmatch(spec.strip()):
        raise argparse.ArgumentTypeError(
            f"invalid --range value: {text!r} (use NAME=MIN:MAX; one side may be empty)"
        )
    low, high = _bound(match[1], text), _bound(match[2], text)
    if low is None and high is None:
        raise argparse.ArgumentTypeError(f"invalid --range value: {text!r} (give MIN, MAX or both)")
    problem = range_bounds_problem(low, high)
    if problem:
        raise argparse.ArgumentTypeError(f"invalid --range value: {text!r} ({problem})")
    if low is not None and high is not None and low > high:  # type: ignore[operator]
        raise argparse.ArgumentTypeError(
            f"invalid --range value: {text!r} (MIN is greater than MAX)"
        )
    return name, (low, high)


def _column_type(text: str) -> tuple[str, str]:
    """Parse ``NAME=TYPE``; the last ``=`` separates them, so names may contain ``=``."""
    name, sep, kind = text.rpartition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError(f"invalid --require-type value: {text!r} (use NAME=TYPE)")
    if kind not in COLUMN_TYPES:
        raise argparse.ArgumentTypeError(
            f"invalid type in --require-type: {kind!r} (use one of {', '.join(COLUMN_TYPES)})"
        )
    return name, kind


def _type_change_rule(text: str) -> TypeChangeRule:
    """Parse ``FROM:TO`` (any column) or ``NAME=FROM:TO``; names may contain ``=``."""
    name, sep, spec = text.rpartition("=")
    kinds = spec.split(":")
    if (sep and not name) or len(kinds) != 2:
        raise argparse.ArgumentTypeError(
            f"invalid --allow-type-change value: {text!r} (use FROM:TO or NAME=FROM:TO)"
        )
    try:
        return TypeChangeRule(kinds[0], kinds[1], name if sep else None)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --allow-type-change value: {text!r} ({exc})"
        ) from None


def _column_names(text: str, option: str = "--require-columns") -> tuple[str, ...]:
    """Parse ``id,date,weight`` into unique, stripped, non-empty names (order kept)."""
    names = tuple(dict.fromkeys(n.strip() for n in text.split(",") if n.strip()))
    if not names:
        raise argparse.ArgumentTypeError(f"invalid {option} value: {text!r} (no names)")
    return names


def _selected_column_names(text: str) -> tuple[str, ...]:
    """Require a name in every selected-column position."""
    if text.strip() and any(not part.strip() for part in text.split(",")):
        raise argparse.ArgumentTypeError(
            f"invalid --columns value: {text!r} (empty column; specify every selected column)"
        )
    return _column_names(text, "--columns")


def _required_column_names(text: str) -> tuple[str, ...]:
    """Reject omitted required-column positions rather than silently skipping a gate."""
    if not text.strip():
        return _column_names(text)
    if any(not part.strip() for part in text.split(",")):
        raise argparse.ArgumentTypeError(
            f"invalid --require-columns value: {text!r} "
            "(empty column; specify every required column)"
        )
    return _column_names(text)


def _column_name(text: str, option: str = "--unique") -> str:
    """One column name, exactly as written (commas and ``=`` are part of it)."""
    if not text.strip():
        raise argparse.ArgumentTypeError(f"invalid {option} value: {text!r} (no name)")
    return text


def _consistent_name(text: str) -> str:
    """The column name of --consistent-values, exactly as written."""
    return _column_name(text, "--consistent-values")


def _scientific_name(text: str) -> str:
    """The column name of --forbid-scientific, exactly as written."""
    return _column_name(text, "--forbid-scientific")


def _mojibake_name(text: str) -> str:
    """The column name of --forbid-mojibake, exactly as written."""
    return _column_name(text, "--forbid-mojibake")


def _date_serial_name(text: str) -> str:
    """The column name of --forbid-date-serial, exactly as written."""
    return _column_name(text, "--forbid-date-serial")


def _formula_name(text: str) -> str:
    """The column name of --forbid-formula, exactly as written."""
    return _column_name(text, "--forbid-formula")


def _untrimmed_name(text: str) -> str:
    """The column name of --forbid-untrimmed, exactly as written."""
    return _column_name(text, "--forbid-untrimmed")


_WIDTH = re.compile(r"[0-9]+")
_LONGEST_WIDTH = 20  # digits of a --forbid-lost-zeros width shown as a number in errors


def _column_code_width(text: str) -> tuple[str, int]:
    """Parse ``NAME=WIDTH`` for --forbid-lost-zeros (split at the last ``=``)."""
    name, sep, width = text.rpartition("=")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError(
            f"invalid --forbid-lost-zeros value: {text!r} (use NAME=WIDTH, such as "
            "CP=5 for postal codes of 5 digits)"
        )
    try:
        if _WIDTH.fullmatch(width) is None:
            raise ValueError(f"the code width must be a whole number, got {width!r}")
        number = width.lstrip("0")
        if len(number) > _LONGEST_WIDTH:  # int() refuses very long digit strings
            raise ValueError(
                f"the code width must be from {MIN_CODE_WIDTH} to {MAX_CODE_WIDTH} digits, "
                f"got a number of {len(number)} digits"
            )
        return name, code_width(int(width))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --forbid-lost-zeros value for {name!r}: {exc}"
        ) from None


def _column_places(text: str) -> tuple[str, int]:
    """Parse ``NAME=N`` for --max-decimals (split at the last ``=``)."""
    name, sep, places = text.rpartition("=")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError(
            f"invalid --max-decimals value: {text!r} (use NAME=N, such as "
            "Importe=2 for amounts in cents)"
        )
    try:
        if _WIDTH.fullmatch(places) is None:
            raise ValueError(f"the decimal places must be a whole number, got {places!r}")
        number = places.lstrip("0")
        if len(number) > _LONGEST_WIDTH:  # int() refuses very long digit strings
            raise ValueError(
                f"the decimal places must be from 0 to {MAX_DECIMAL_PLACES}, "
                f"got a number of {len(number)} digits"
            )
        return name, check_places(int(places))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --max-decimals value for {name!r}: {exc}"
        ) from None


def _key_names(text: str) -> tuple[str, ...]:
    """Reject omitted composite-key columns before checking their uniqueness."""
    names = _column_names(text, "--unique-key")
    if any(not part.strip() for part in text.split(",")):
        raise argparse.ArgumentTypeError(
            f"invalid --unique-key value: {text!r} (empty column; specify every key column)"
        )
    return names


def _column_order(text: str) -> tuple[str, str, str]:
    """Parse ``LEFT<=RIGHT`` or ``LEFT<RIGHT`` for --column-order.

    The operator is the first ``<`` (``<=`` when an ``=`` follows), so LEFT
    cannot contain ``<`` and RIGHT can; both names are stripped, so
    ``Despacho <= Entrega`` works.
    """
    left, sep, rest = text.partition("<")
    operator = "<=" if rest.startswith("=") else "<"
    right = rest[1:] if operator == "<=" else rest
    usage = (
        f"invalid --column-order value: {text!r} (use LEFT<=RIGHT or LEFT<RIGHT, such as "
        "'Fecha despacho<=Fecha entrega'"
    )
    if not sep or not left.strip() or not right.strip():
        raise argparse.ArgumentTypeError(usage + ")")
    try:
        return column_order(left.strip(), operator, right.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(usage + f"; {exc})") from None


def _column_sum(text: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Parse ``TOTAL=PART,PART,-PART`` for --column-sum.

    The total is split from the parts at the last ``=`` and the parts at
    commas, like --allowed-values, so TOTAL may contain ``=`` and the parts
    may not; a part that starts with ``-`` is subtracted. Every name is
    stripped, so ``Total = Subtotal, IVA, -Descuento`` works.
    """
    usage = (
        f"invalid --column-sum value: {text!r} (use TOTAL=PART,PART,-PART, such as "
        "'Total=Subtotal,IVA,-Descuento'"
    )
    total, sep, listed = text.rpartition("=")
    parts = [part.strip() for part in listed.split(",")]
    if not sep:
        raise argparse.ArgumentTypeError(usage + ")")
    add = [part for part in parts if not part.startswith("-")]
    subtract = [part[1:].strip() for part in parts if part.startswith("-")]
    try:
        return column_sum(total.strip(), add, subtract)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(usage + f"; {exc})") from None


def _sum_tolerance(text: str) -> Decimal:
    """Parse the --sum-tolerance amount, a decimal >= 0 written with ``.`` or ``,``."""
    try:
        return check_sum_tolerance(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --sum-tolerance value: {text!r} ({exc}; use an amount such as 0.01)"
        ) from None


def _require_when(name: str, condition: str) -> tuple[str, str, tuple[str, ...]]:
    """Parse ``NAME`` and ``COLUMN=V1,V2`` for --require-when.

    ``NAME`` is taken exactly as written, like the names of --unique; the
    condition is split at its last ``=`` and the values at commas, like
    --allowed-values, so ``COLUMN`` may contain ``=`` and the values may not.
    """
    usage = (
        f"invalid --require-when value: {name!r} {condition!r} (use NAME COLUMN=VALUE,VALUE, "
        "such as 'Fecha entrega' Estado=Entregado"
    )
    when, sep, values = condition.rpartition("=")
    if not name.strip() or not sep or not when.strip():
        raise argparse.ArgumentTypeError(usage + ")")
    try:
        return conditional_requirement(name, when, values.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(usage + f"; {exc})") from None


class _RequireWhenAction(argparse.Action):
    """Append the parsed ``(NAME, COLUMN, VALUES)`` of each --require-when."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[object] | None,
        option_string: str | None = None,
    ) -> None:
        assert isinstance(values, list) and len(values) == 2  # nargs=2
        try:
            rule = _require_when(values[0], values[1])
        except argparse.ArgumentTypeError as exc:
            parser.error(f"argument {option_string}: {exc}")
        setattr(namespace, self.dest, [*getattr(namespace, self.dest), rule])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m csv_quality_report",
        description="Quick data-quality report for a CSV file.",
    )
    parser.add_argument(
        "path",
        # Kept as typed, not as a Path, so reports and messages name the file
        # the same way on every platform (#120).
        type=str,
        help="CSV file to analyze (UTF-8 unless --encoding; gzip is detected); - reads stdin",
    )
    parser.add_argument("--version", action="version", version=f"csv-quality-report {__version__}")
    parser.add_argument(
        OPTIONS_FILE,
        action="append",
        metavar="FILE",
        # Expanded by _expand_options_files() before parsing; registered so
        # that --help lists it and abbreviations stay unambiguous (#323).
        help="read more options from FILE, inserted where this option appears: one or "
        "more per line, quotes group words, a line starting with # is a comment; "
        "repeatable (a file cannot include another one)",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="output format (default: markdown)",
    )
    parser.add_argument(
        "--max-rows",
        type=_positive_int,
        default=None,
        metavar="N",
        help="analyze only the first N data rows",
    )
    parser.add_argument(
        "--delimiter",
        type=_delimiter,
        default=",",
        metavar="CHAR",
        help="field separator: one character, auto (detect among , ; tab |), "
        "or tab/comma/semicolon/pipe (default: ,)",
    )
    parser.add_argument(
        "--skip-lines",
        type=_non_negative_int,
        default=0,
        metavar="N",
        help="skip the first N lines (title lines before the header; a sep= line is not counted)",
    )
    parser.add_argument(
        "--skip-footer",
        type=_non_negative_int,
        default=0,
        metavar="N",
        help="drop the last N records (a footer after the data: totals rows, a record count; "
        "blank lines are not counted)",
    )
    parser.add_argument(
        "--trailing-delimiter",
        action="store_true",
        help="the lines may end with the delimiter: drop an empty last header field and the "
        "empty extra last field of a row (A1;Yerba;3; for three columns)",
    )
    parser.add_argument(
        "--decimal-comma",
        action="store_true",
        help="numbers use ',' as decimal mark (10,5); values written with '.' are not floats",
    )
    parser.add_argument(
        "--thousands",
        type=_thousands,
        default=None,
        metavar="SEP",
        help="thousands separator in numbers: dot (needs --decimal-comma), comma or space",
    )
    parser.add_argument(
        "--date-order",
        choices=DATE_ORDERS,
        default=None,
        help="read dates such as 05/10/2026 (/ - or . separators, 4-digit years, optional "
        "time) as day/month/year (dmy), month/day/year (mdy) or year/month/day (ymd); "
        "never guessed",
    )
    parser.add_argument(
        "--month-names",
        action="store_true",
        help="with --date-order: also read Spanish or English month names and abbreviations "
        "in the month position, any case, e.g. 05-oct-2026, 05-oct.-2026, 5/setiembre/2026 "
        "or Oct-05-2026",
    )
    parser.add_argument(
        "--bool-words",
        type=_bool_words,
        action="append",
        default=[],
        metavar="TRUE,FALSE",
        help="also read these words as booleans, any case, e.g. sí,no or verdadero,falso "
        "(repeatable; true/false always count)",
    )
    parser.add_argument(
        "--number-affix",
        action="append",
        default=[],
        metavar="TEXT",
        help="text allowed before or after numbers, such as $, Gs., kg or %% (repeatable; "
        "removed only when the rest is a number; each column reports which it had)",
    )
    parser.add_argument(
        "--accounting-negatives",
        action="store_true",
        help="read (1.234,56) and 1.234,56- (trailing minus, as SAP writes it) as negative numbers",
    )
    parser.add_argument(
        "--na",
        type=_na_tokens,
        default=(),
        metavar="TOKENS",
        help="comma-separated cell values to count as missing, e.g. NA,null,- (case-sensitive "
        "unless --na-ignore-case)",
    )
    parser.add_argument(
        "--na-ignore-case",
        action="store_true",
        help="with --na: match its values in any case, so --na s/d also counts S/D and S/d "
        "as missing",
    )
    parser.add_argument(
        "--top",
        type=_non_negative_int,
        default=TOP_N,
        metavar="N",
        help=f"how many most frequent values to list per column (default: {TOP_N}; 0: none)",
    )
    parser.add_argument(
        "--encoding",
        type=_encoding,
        default=DEFAULT_ENCODING,
        metavar="NAME",
        help="text encoding of the file, e.g. cp1252, latin-1, utf-16 (default: utf-8)",
    )
    parser.add_argument(
        "--max-field-size",
        type=_field_size_limit,
        default=None,
        metavar="N",
        help="allow CSV fields up to N characters (Python's default limit is 131072)",
    )
    parser.add_argument(
        "--json-output",
        type=Path,
        default=None,
        metavar="FILE",
        help="also write the JSON report (with checks) to FILE; stdout keeps --format",
    )
    parser.add_argument(
        "--record-time",
        action="store_true",
        help='add the UTC time the run started ("generated_at") to the JSON report, so a '
        "later run can check its age with --max-baseline-age (SOURCE_DATE_EPOCH, when set, "
        "replaces the clock)",
    )
    gates = parser.add_argument_group(
        "quality gates", f"exit with code {EXIT_CHECKS} when a threshold is exceeded"
    )
    gates.add_argument(
        "--max-missing",
        type=_percentage,
        default=None,
        metavar="PCT",
        help="fail if any column has more than PCT %% missing values (0-100)",
    )
    gates.add_argument(
        "--max-missing-column",
        type=_column_limit,
        action="append",
        default=[],
        metavar="NAME=PCT",
        help="per-column missing limit, overrides --max-missing for NAME (repeatable)",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        metavar="REPORT",
        help="compare with an earlier JSON report of the same source (from --format json or "
        "--json-output): added, removed and retyped columns, missing-value and row changes",
    )
    parser.add_argument(
        "--check-baseline-missing-rate",
        action="store_true",
        help=(
            "with --baseline: reject a historical 'missing_pct' that contradicts "
            "its exact 'missing' count beyond one-decimal rounding"
        ),
    )
    parser.add_argument(
        "--columns",
        type=_selected_column_names,
        default=None,
        metavar="NAMES",
        help="profile only these comma-separated columns, in this order (rows are still read "
        "whole: duplicates compare full rows, --require-columns checks the full header)",
    )
    gates.add_argument(
        "--require-columns",
        type=_required_column_names,
        default=(),
        metavar="NAMES",
        help="fail if any of these comma-separated columns is missing (exact, case-sensitive)",
    )
    gates.add_argument(
        "--require-type",
        type=_column_type,
        action="append",
        default=[],
        metavar="NAME=TYPE",
        help="fail unless column NAME has TYPE (int, float, bool, date, datetime, string); "
        "repeatable",
    )
    gates.add_argument(
        "--max-affixes",
        type=_column_affixes,
        action="append",
        default=[],
        metavar="NAME=N",
        help="fail if column NAME mixes more than N distinct --number-affix texts, such as "
        "two currencies or units; NAME=1 allows one (repeatable)",
    )
    gates.add_argument(
        "--range",
        type=_column_range,
        action="append",
        default=[],
        metavar="NAME=MIN:MAX",
        help="fail if column NAME has values outside MIN..MAX (inclusive; numbers, "
        "YYYY-MM-DD dates for date or datetime columns, or ISO 8601 date-times; one side "
        "may be empty); repeatable",
    )
    gates.add_argument(
        "--unique",
        type=_column_name,
        action="append",
        default=[],
        metavar="NAME",
        help="fail if column NAME has a non-missing value more than once, such as a "
        "repeated invoice number (stripped text, case-sensitive); repeatable",
    )
    gates.add_argument(
        "--unique-key",
        type=_key_names,
        action="append",
        default=[],
        metavar="NAMES",
        help="fail if two rows share the values of all the comma-separated columns NAMES, "
        "such as invoice number and line (stripped text, case-sensitive; rows with a "
        "missing key cell are skipped); repeatable",
    )
    gates.add_argument(
        "--column-order",
        type=_column_order,
        action="append",
        default=[],
        metavar="LEFT<=RIGHT",
        help="fail if a row's value in column LEFT is greater than its value in column RIGHT "
        "(or equal, with LEFT<RIGHT), such as 'Fecha despacho<=Fecha entrega' or "
        "'Entregado<=Pedido'; numbers compare with numbers and dates or date-times with "
        "each other, read with the reading options; rows with a missing cell are skipped, "
        "and rows whose values cannot be compared fail; repeatable",
    )
    gates.add_argument(
        "--column-sum",
        type=_column_sum,
        action="append",
        default=[],
        metavar="TOTAL=PARTS",
        help="fail if a row's value in column TOTAL is not the sum of the comma-separated "
        "columns PARTS, where a part written -NAME is subtracted, such as "
        "'Total=Subtotal,IVA,-Descuento'; read with the reading options and added exactly; "
        "a missing part counts as 0, rows with a missing total are skipped, and rows with a "
        "value that is not a number fail; repeatable",
    )
    gates.add_argument(
        "--sum-tolerance",
        type=_sum_tolerance,
        default=None,
        metavar="AMOUNT",
        help="with --column-sum: accept a total that differs from the sum of its parts by at "
        "most AMOUNT, such as 0.01 for columns rounded to cents one by one (default 0)",
    )
    gates.add_argument(
        "--require-when",
        action=_RequireWhenAction,
        nargs=2,
        default=[],
        metavar=("NAME", "COLUMN=VALUES"),
        help="fail if a row whose column COLUMN holds one of the comma-separated VALUES has "
        "a missing cell (empty or --na) in column NAME, such as 'Fecha entrega' "
        "Estado=Entregado (stripped text, case-sensitive; other rows are not checked); "
        "repeatable",
    )
    gates.add_argument(
        "--allowed-values",
        type=_column_allowed,
        action="append",
        default=[],
        metavar="NAME=VALUES",
        help="fail if a non-missing cell of column NAME holds a value outside the "
        "comma-separated VALUES, such as Moneda=PYG,USD (stripped text, case-sensitive); "
        "repeatable",
    )
    gates.add_argument(
        "--allowed-values-file",
        type=_column_allowed_file,
        action="append",
        default=[],
        metavar="NAME=FILE",
        help="like --allowed-values, with the values read from FILE, one per line (UTF-8, "
        "stripped, no comments), such as a master's codes: SKU=productos.txt; repeatable",
    )
    gates.add_argument(
        "--consistent-values",
        type=_consistent_name,
        action="append",
        default=[],
        metavar="NAME",
        help="fail if column NAME has a value written in more than one way, differing only "
        "in case, accents or spacing, such as COCHABAMBA and Cochabamba; repeatable",
    )
    gates.add_argument(
        "--forbid-scientific",
        type=_scientific_name,
        action="append",
        default=[],
        metavar="NAME",
        help="fail if a non-missing cell of column NAME is written in scientific notation, "
        "such as 7,79E+12, as spreadsheets save identifiers of 12 or more digits; repeatable",
    )
    gates.add_argument(
        "--forbid-mojibake",
        type=_mojibake_name,
        action="append",
        default=[],
        metavar="NAME",
        help="fail if a non-missing cell of column NAME holds text garbled by a wrong "
        "encoding, such as PeÃ±a for Peña (UTF-8 read as Windows-1252) or a lost letter "
        "replaced by \ufffd; repeatable",
    )
    gates.add_argument(
        "--forbid-date-serial",
        type=_date_serial_name,
        action="append",
        default=[],
        metavar="NAME",
        help="fail if a non-missing cell of date column NAME is a spreadsheet date serial, "
        "such as 46331 for 05/11/2026 (a date column saved as a number); repeatable",
    )
    gates.add_argument(
        "--forbid-formula",
        type=_formula_name,
        action="append",
        default=[],
        metavar="NAME",
        help="fail if a spreadsheet would read a non-missing cell of column NAME as a "
        "formula: it starts with =, @, or + or - without being a number, such as "
        "=HYPERLINK(...) or +54 9 11 5555-1234 (CSV injection); repeatable",
    )
    gates.add_argument(
        "--forbid-untrimmed",
        type=_untrimmed_name,
        action="append",
        default=[],
        metavar="NAME",
        help="fail if a non-missing cell of column NAME has leading or trailing whitespace, "
        "such as a code padded with spaces from a fixed-width field or a pasted "
        "non-breaking space, which joins and lookups miss; repeatable",
    )
    gates.add_argument(
        "--forbid-lost-zeros",
        type=_column_code_width,
        action="append",
        default=[],
        metavar="NAME=WIDTH",
        help="fail if a non-missing cell of code column NAME is made of fewer than WIDTH "
        "digits (2 to 64), as a spreadsheet saves 05001 as 5001, such as CP=5; repeatable",
    )
    gates.add_argument(
        "--max-decimals",
        type=_column_places,
        action="append",
        default=[],
        metavar="NAME=N",
        help="fail if a number of column NAME, read with the reading options, needs more "
        "than N decimal places (0 to 64; trailing zeros do not count), such as float "
        "residue 3.3000000000000003 or an unrounded 1395.0528 in Importe=2; repeatable",
    )
    gates.add_argument(
        "--require-values",
        type=_column_required,
        action="append",
        default=[],
        metavar="NAME=VALUES",
        help="fail if one of the comma-separated VALUES is in no non-missing cell of column "
        "NAME, such as every branch of a consolidated export: Sucursal=La Paz,El Alto "
        "(stripped text, case-sensitive); repeatable",
    )
    gates.add_argument(
        "--pattern",
        type=_column_pattern,
        action="append",
        default=[],
        metavar="NAME=REGEX",
        help="fail if a non-missing cell of column NAME does not match the regular "
        "expression REGEX as a whole, such as CP=[0-9]{4} (stripped text, Python re "
        "syntax; NAME ends at the first = not preceded by \\, so SLA\\=met names SLA=met); "
        "repeatable",
    )
    gates.add_argument(
        "--check-digit",
        type=_column_check_digit,
        action="append",
        default=[],
        metavar="NAME=SCHEME",
        help="fail if a non-missing cell of column NAME is not a valid identifier of SCHEME: "
        "cuit (Argentina), rut (Chile), cpf or cnpj (Brazil), nit (Colombia), ruc (Peru), "
        "ruc-py (Paraguay), rut-uy (Uruguay), nif-es (Spain), gtin (EAN/UPC barcodes), "
        "such as CUIT=cuit (stripped text; the separators . - / and spaces are ignored); "
        "repeatable",
    )
    gates.add_argument(
        "--max-age",
        type=_column_age,
        action="append",
        default=[],
        metavar="NAME=DURATION",
        help="fail if the newest value of date or datetime column NAME is more than DURATION "
        "(36h, 2d, 1w) before the clock (SOURCE_DATE_EPOCH when set), for a stale export; "
        "repeatable",
    )
    gates.add_argument(
        "--max-ahead",
        type=_column_ahead,
        action="append",
        default=[],
        metavar="NAME=DURATION",
        help="fail if the newest value of date or datetime column NAME is more than DURATION "
        "(0, 5m, 1d) after the clock, for event columns that cannot hold future dates, such "
        "as a sale or delivery date (a date counts from the start of its day); repeatable",
    )
    gates.add_argument(
        "--utc-offset",
        type=_utc_offset,
        metavar="OFFSET",
        help="with --max-age or --max-ahead: the UTC offset (Z, +HH:MM or -HH:MM) of the "
        "dates and times written without one; write a negative one with =, as "
        "--utc-offset=-04:00; without it such columns fail the check",
    )
    gates.add_argument(
        "--fail-on-schema-change",
        action="store_true",
        help="with --baseline: fail if columns were added or removed or changed type",
    )
    gates.add_argument(
        "--allow-type-change",
        type=_type_change_rule,
        action="append",
        default=[],
        metavar="[NAME=]FROM:TO",
        help="with --fail-on-schema-change: do not count a change of column type FROM to "
        "TO, such as int:float, in any column or only in NAME (inferred types: int, float, "
        "bool, date, datetime, string); repeatable",
    )
    gates.add_argument(
        "--allow-added-column",
        type=lambda text: _column_name(text, "--allow-added-column"),
        action="append",
        default=[],
        metavar="NAME",
        help="with --fail-on-schema-change: do not count column NAME as added since the "
        "baseline (exact, case-sensitive name); repeatable",
    )
    gates.add_argument(
        "--allow-removed-column",
        type=lambda text: _column_name(text, "--allow-removed-column"),
        action="append",
        default=[],
        metavar="NAME",
        help="with --fail-on-schema-change: do not count column NAME as removed since the "
        "baseline (exact, case-sensitive name); repeatable",
    )
    gates.add_argument(
        "--max-row-drop",
        type=_percentage,
        default=None,
        metavar="PCT",
        help="with --baseline: fail if the row count fell by more than PCT %% of the "
        "baseline's rows (0-100)",
    )
    gates.add_argument(
        "--max-row-growth",
        type=_growth,
        default=None,
        metavar="PCT",
        help="with --baseline: fail if the row count rose by more than PCT %% of the "
        "baseline's rows (0 or more; 100 lets the file double)",
    )
    gates.add_argument(
        "--max-missing-increase",
        type=_percentage,
        default=None,
        metavar="PCT",
        help="with --baseline: fail if a column's missing values rose by more than PCT "
        "percentage points (0-100)",
    )
    gates.add_argument(
        "--max-missing-increase-column",
        type=lambda text: _column_limit(text, "--max-missing-increase-column"),
        action="append",
        default=[],
        metavar="NAME=PCT",
        help="with --baseline: per-column limit in percentage points, overrides "
        "--max-missing-increase for NAME (repeatable)",
    )
    gates.add_argument(
        "--max-mean-change",
        type=_column_change,
        action="append",
        default=[],
        metavar="NAME=PCT",
        help="with --baseline: fail if the mean of numeric column NAME changed by more than "
        "PCT %% of the baseline's mean, up or down (0 or more; repeatable)",
    )
    gates.add_argument(
        "--max-baseline-age",
        type=_duration,
        default=None,
        metavar="DURATION",
        help="with --baseline: fail if the baseline report is older than DURATION, a whole "
        "number with s, m, h, d or w (36h, 7d); the baseline needs the time --record-time "
        "writes",
    )
    gates.add_argument(
        "--max-duplicates",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="fail if the file has more than N duplicate rows (0: none allowed)",
    )
    gates.add_argument(
        "--min-rows",
        type=_positive_int,
        default=None,
        metavar="N",
        help="fail if the file has fewer than N data rows, such as an export that arrived "
        "with only its header",
    )
    return parser


def _check_selected(args: argparse.Namespace) -> None:
    """Raise ``ValueError`` when a per-column gate names a column left out by --columns."""
    if args.columns is None:
        return
    gates = (
        ("--max-missing-column", [name for name, _ in args.max_missing_column]),
        ("--require-type", [name for name, _ in args.require_type]),
        ("--max-affixes", [name for name, _ in args.max_affixes]),
        ("--range", [name for name, _ in args.range]),
        ("--max-missing-increase-column", [name for name, _ in args.max_missing_increase_column]),
        ("--max-mean-change", [name for name, _ in args.max_mean_change]),
        ("--unique", args.unique),
        ("--max-age", [name for name, _ in args.max_age]),
        ("--max-ahead", [name for name, _ in args.max_ahead]),
        ("--allowed-values", [name for name, _ in args.allowed_values]),
        ("--allowed-values-file", [name for name, _, _ in args.allowed_values_file]),
        ("--pattern", [name for name, _ in args.pattern]),
        ("--check-digit", [name for name, _ in args.check_digit]),
        ("--require-values", [name for name, _ in args.require_values]),
        ("--consistent-values", args.consistent_values),
        ("--forbid-scientific", args.forbid_scientific),
        ("--forbid-mojibake", args.forbid_mojibake),
        ("--forbid-date-serial", args.forbid_date_serial),
        ("--forbid-formula", args.forbid_formula),
        ("--forbid-untrimmed", args.forbid_untrimmed),
        ("--forbid-lost-zeros", [name for name, _ in args.forbid_lost_zeros]),
        ("--max-decimals", [name for name, _ in args.max_decimals]),
        ("--allow-type-change", [r.column for r in args.allow_type_change if r.column]),
        ("--allow-added-column", args.allow_added_column),
        ("--allow-removed-column", args.allow_removed_column),
    )
    for option, names in gates:
        for name in names:
            if name not in args.columns:
                raise ValueError(f"{option} checks column '{name}', which --columns leaves out")


def _same_file(first: Path, second: PathArg) -> bool:
    """Return whether two paths name the same existing file.

    Compares the device and inode numbers, so a different spelling of the path
    (``dir/../file``), a symbolic link and a hard link all count as the same file.
    A path that does not exist, or cannot be inspected, names no file to protect.
    """
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _check_output_path(args: argparse.Namespace) -> None:
    """Raise ``ValueError`` when --json-output would overwrite the input or the baseline."""
    if args.json_output is None:
        return
    inputs = (
        ("the input file", None if is_stdin(args.path) else args.path),
        ("the --baseline report", args.baseline),
    )
    for what, path in inputs:
        if path is not None and _same_file(args.json_output, path):
            raise ValueError(
                f"--json-output '{args.json_output}' is {what}; writing the report there "
                "would overwrite it (choose another file)"
            )


_MAX_CHECK_LOG_CHARS = 4096


def _safe_failed_check_message(message: str) -> str:
    """Keep diagnostics on one terminal line without altering JSON or Markdown.

    CSV identifiers and example values may contain newlines, ANSI controls,
    bidi overrides or invisible format characters. Check descriptions remain
    unchanged for report rendering; only stderr is escaped and length-bounded.
    """
    parts: list[str] = []
    size = 0
    for char in message:
        point = ord(char)
        if char == "\n":
            display = r"\n"
        elif char == "\r":
            display = r"\r"
        elif char == "\t":
            display = r"\t"
        elif point < 32 or 127 <= point <= 159:
            display = f"\\x{point:02x}"
        elif category(char) in {"Cf", "Cs", "Zl", "Zp"}:
            display = f"\\u{point:04x}" if point <= 0xFFFF else f"\\U{point:08x}"
        else:
            display = char
        if size + len(display) > _MAX_CHECK_LOG_CHARS:
            parts.append(" [truncated]")
            break
        parts.append(display)
        size += len(display)
    return "".join(parts)


def _use_utf8_streams() -> None:
    """Write stdout and stderr as UTF-8 with ``\\n`` line endings on every platform (#120).

    On Windows a redirected stream (a pipe, ``> report.json``) uses the ANSI
    code page and CRLF: a report would not be UTF-8, a character outside the
    code page would crash the run, and the bytes would differ from the same
    run on Linux or macOS. Streams that are not text wrappers (a test's
    ``StringIO``) are left as they are.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors=stream.errors, newline="\n")


def _long_options(parser: argparse.ArgumentParser) -> list[str]:
    return [option for option in parser._option_string_actions if option.startswith("--")]


def _options_file_matcher(parser: argparse.ArgumentParser) -> Callable[[str], bool]:
    """Tell whether a token is --options-file the way argparse reads it.

    argparse accepts an unambiguous prefix of a long option (``--opt``) and
    an attached value (``--options-file=FILE``), so the expansion must too:
    otherwise an abbreviation would reach argparse unexpanded.
    """
    others = [option for option in _long_options(parser) if option != OPTIONS_FILE]

    def matches(token: str) -> bool:
        name = token.partition("=")[0]
        if name == OPTIONS_FILE:
            return True
        if not OPTIONS_FILE.startswith(name):
            return False
        # "-" and "--" are prefixes of every other long option too, so they
        # never count as an unambiguous abbreviation.
        return parser.allow_abbrev and not any(option.startswith(name) for option in others)

    return matches


def _expand_options_files(argv: Sequence[str], parser: argparse.ArgumentParser) -> list[str]:
    """Replace each --options-file FILE with the options in FILE (#323).

    The options are inserted in place, so an option written after
    --options-file overrides a single-value option of the file and repeatable
    options add up. Tokens after a bare ``--`` are positional and left alone.
    Raises ``ValueError`` with a usage message.
    """
    is_options_file = _options_file_matcher(parser)
    expanded: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        index += 1
        if token == "--":
            expanded.extend(argv[index - 1 :])
            break
        if not is_options_file(token):
            expanded.append(token)
            continue
        _, equals, path = token.partition("=")
        if not equals:
            if index == len(argv) or (argv[index].startswith("-") and argv[index] != "-"):
                raise ValueError(f"argument {OPTIONS_FILE}: expected one argument")
            path = argv[index]
            index += 1
        expanded.extend(read_options_file(path, is_options_file=is_options_file))
    return expanded


def main(argv: Sequence[str] | None = None) -> int:
    _use_utf8_streams()
    parser = build_parser()
    try:
        argv = _expand_options_files(sys.argv[1:] if argv is None else argv, parser)
    except ValueError as exc:
        parser.error(str(exc))
    args = parser.parse_args(argv)
    bool_words = tuple(dict.fromkeys(args.bool_words))  # repeated pairs count once
    try:
        check_thousands(args.thousands, args.decimal_comma)
        bool_word_map(bool_words)
        check_number_affixes(args.number_affix)
        if args.max_affixes and not args.number_affix:
            raise ValueError(
                "--max-affixes needs --number-affix (otherwise no affix is ever found)"
            )
        _check_selected(args)
        _check_output_path(args)
        if args.baseline is None:
            for option, given in (
                ("--fail-on-schema-change", args.fail_on_schema_change),
                ("--max-row-drop", args.max_row_drop is not None),
                ("--max-row-growth", args.max_row_growth is not None),
                ("--max-missing-increase", args.max_missing_increase is not None),
                ("--max-missing-increase-column", bool(args.max_missing_increase_column)),
                ("--max-mean-change", bool(args.max_mean_change)),
                ("--allow-type-change", bool(args.allow_type_change)),
                ("--allow-added-column", bool(args.allow_added_column)),
                ("--allow-removed-column", bool(args.allow_removed_column)),
                ("--max-baseline-age", args.max_baseline_age is not None),
                ("--check-baseline-missing-rate", args.check_baseline_missing_rate),
            ):
                if given:
                    raise ValueError(f"{option} needs --baseline")
        if not args.fail_on_schema_change:
            for option, given, what in (
                ("--allow-type-change", args.allow_type_change, "type changes"),
                ("--allow-added-column", args.allow_added_column, "added columns"),
                ("--allow-removed-column", args.allow_removed_column, "removed columns"),
            ):
                if given:
                    raise ValueError(
                        f"{option} needs --fail-on-schema-change "
                        f"({what} only fail the run with that gate)"
                    )
        if args.min_rows is not None and args.max_rows is not None:
            if args.min_rows > args.max_rows:
                raise ValueError(
                    f"--min-rows {args.min_rows} can never pass with --max-rows {args.max_rows} "
                    "(only that many rows are read)"
                )
        if args.month_names and args.date_order is None:
            raise ValueError("--month-names needs --date-order (the order of day, month and year)")
        if args.sum_tolerance is not None and not args.column_sum:
            raise ValueError("--sum-tolerance needs --column-sum (it only applies to those checks)")
        inline = {name for name, _ in args.allowed_values}
        for name, _, path in args.allowed_values_file:
            if name in inline:
                raise ValueError(
                    f"column '{name}' has both --allowed-values and --allowed-values-file "
                    f"'{path}'; give its list one way"
                )
        if args.na_ignore_case and not args.na:
            raise ValueError("--na-ignore-case needs --na (the missing-value texts to match)")
        if args.utc_offset is not None and not (args.max_age or args.max_ahead):
            raise ValueError(
                "--utc-offset needs --max-age or --max-ahead (it only places times for those "
                "checks)"
            )
        if args.record_time and args.format != "json" and args.json_output is None:
            raise ValueError("--record-time needs a JSON report (--format json or --json-output)")
        # One reading of the clock: the stamp and the age check agree, and a
        # bad SOURCE_DATE_EPOCH is a usage error before the file is read.
        needs_clock = (
            args.record_time or args.max_baseline_age is not None or args.max_age or args.max_ahead
        )
        now = current_time() if needs_clock else None
    except ValueError as exc:
        parser.error(str(exc))
    # The last list for a name wins; a name has inline lists or files, not both.
    allowed_values = dict(args.allowed_values) | {
        name: values for name, values, _ in args.allowed_values_file
    }
    allowed_files = {name: path for name, _, path in args.allowed_values_file}
    try:
        # Read the baseline first: a wrong path should not cost a full profile.
        baseline = (
            None
            if args.baseline is None
            else load_baseline(args.baseline, check_missing_rate=args.check_baseline_missing_rate)
        )
        report = profile_file(
            args.path,
            max_rows=args.max_rows,
            delimiter=args.delimiter,
            decimal_comma=args.decimal_comma,
            na_tokens=args.na,
            top_n=args.top,
            encoding=args.encoding,
            max_field_size=args.max_field_size,
            thousands=args.thousands,
            date_order=args.date_order,
            bool_words=bool_words,
            number_affixes=tuple(args.number_affix),
            accounting_negatives=args.accounting_negatives,
            columns=args.columns,
            unique_keys=args.unique_key,
            allowed_values=allowed_values,
            patterns=dict(args.pattern),  # the last pattern for a name wins
            check_digits=dict(args.check_digit),  # the last scheme for a name wins
            required_values=dict(args.require_values),  # the last list for a name wins
            column_orders=args.column_order,  # a repeated order gives one check
            consistent_values=args.consistent_values,  # a repeated name gives one check
            forbid_scientific=args.forbid_scientific,  # a repeated name gives one check
            forbid_mojibake=args.forbid_mojibake,  # a repeated name gives one check
            forbid_date_serial=args.forbid_date_serial,  # a repeated name gives one check
            forbid_formula=args.forbid_formula,  # a repeated name gives one check
            forbid_untrimmed=args.forbid_untrimmed,  # a repeated name gives one check
            required_when=args.require_when,  # a repeated requirement gives one check
            forbid_lost_zeros=dict(args.forbid_lost_zeros),  # the last width for a name wins
            column_sums=args.column_sum,  # a repeated sum gives one check
            sum_tolerance=args.sum_tolerance or 0,
            max_decimals=dict(args.max_decimals),  # the last limit for a name wins
            skip_lines=args.skip_lines,
            skip_footer=args.skip_footer,
            trailing_delimiter=args.trailing_delimiter,
            month_names=args.month_names,
            na_ignore_case=args.na_ignore_case,
        )
    except CsvQualityError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return exc.exit_code
    checks = evaluate(
        report,
        max_missing=args.max_missing,
        max_duplicates=args.max_duplicates,
        min_rows=args.min_rows,
        allowed_values=allowed_values,
        patterns=dict(args.pattern),
        check_digits=dict(args.check_digit),
        required_values=dict(args.require_values),
        required_columns=args.require_columns,
        column_max_missing=dict(args.max_missing_column),  # the last limit for a name wins
        column_types=dict(args.require_type),  # the last type for a name wins
        column_max_affixes=dict(args.max_affixes),  # the last limit for a name wins
        column_ranges=dict(args.range),  # the last range for a name wins
        unique_columns=args.unique,  # a repeated name gives one check
        unique_keys=args.unique_key,  # a repeated key gives one check
        column_orders=args.column_order,  # a repeated order gives one check
        consistent_values=args.consistent_values,  # a repeated name gives one check
        forbid_scientific=args.forbid_scientific,  # a repeated name gives one check
        forbid_mojibake=args.forbid_mojibake,  # a repeated name gives one check
        forbid_date_serial=args.forbid_date_serial,  # a repeated name gives one check
        forbid_formula=args.forbid_formula,  # a repeated name gives one check
        forbid_untrimmed=args.forbid_untrimmed,  # a repeated name gives one check
        required_when=args.require_when,  # a repeated requirement gives one check
        forbid_lost_zeros=dict(args.forbid_lost_zeros),  # the last width for a name wins
        column_sums=args.column_sum,  # a repeated sum gives one check
        max_decimals=dict(args.max_decimals),  # the last limit for a name wins
        column_max_ages=dict(args.max_age),  # the last limit for a name wins
        column_max_aheads=dict(args.max_ahead),  # the last limit for a name wins
        now=now,
        utc_offset=args.utc_offset,
    )
    checks = [
        replace(check, allowed_file=allowed_files[check.column])
        if check.check == CHECK_ALLOWED_VALUES and check.column in allowed_files
        else check
        for check in checks
    ]
    comparison = None if baseline is None else compare_reports(baseline, report)
    if comparison is not None:
        if args.fail_on_schema_change:
            checks.append(
                schema_change_check(
                    comparison,
                    args.allow_type_change,
                    args.allow_added_column,
                    args.allow_removed_column,
                )
            )
        if args.max_row_drop is not None:
            checks.append(row_drop_check(comparison, args.max_row_drop))
        if args.max_row_growth is not None:
            checks.append(row_growth_check(comparison, args.max_row_growth))
        if args.max_missing_increase is not None or args.max_missing_increase_column:
            checks.extend(
                missing_increase_checks(
                    comparison,
                    args.max_missing_increase,
                    dict(args.max_missing_increase_column),  # the last limit for a name wins
                )
            )
        if args.max_mean_change:
            # the last limit for a name wins
            checks.extend(mean_change_checks(comparison, dict(args.max_mean_change)))
        if args.max_baseline_age is not None:
            assert now is not None  # read with the other usage checks
            checks.append(baseline_age_check(comparison, args.max_baseline_age, now))
    source = display_name(args.path)
    stamp = format_stamp(now) if args.record_time and now is not None else None
    if args.json_output is not None:
        try:
            write_atomic(args.json_output, render_json(report, source, checks, comparison, stamp))
        except OutputWriteError as exc:
            print(f"error: {exc.message}", file=sys.stderr)
            return exc.exit_code
    if args.format == "json":
        sys.stdout.write(render_json(report, source, checks, comparison, stamp))
    else:
        sys.stdout.write(render_markdown(report, source, checks, comparison))
    failed = [c for c in checks if not c.passed]
    for check in failed:
        print(f"check failed: {_safe_failed_check_message(check.describe())}", file=sys.stderr)
    return EXIT_CHECKS if failed else 0
