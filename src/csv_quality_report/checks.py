"""Optional quality gates evaluated on a finished ``Report``.

Thresholds turn the report into a pass/fail signal for pipelines: the CLI
still prints the full report, lists failed checks on stderr and exits with
``EXIT_CHECKS`` when at least one check fails.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from typing import Any
from unicodedata import category

from .checkdigits import check_scheme, scheme_label
from .clock import format_stamp, parse_stamp
from .compare import ColumnMean, Comparison, TypeChange
from .inference import parse_datetime
from .profile import (
    REPLACEMENT_CHARACTER,
    CheckDigitProfile,
    ColumnProfile,
    ConditionalProfile,
    DateSerialProfile,
    DecimalsProfile,
    DomainProfile,
    FormulaProfile,
    KeyProfile,
    LostZerosProfile,
    MojibakeProfile,
    OrderProfile,
    PatternProfile,
    PresenceProfile,
    Report,
    ScientificProfile,
    SumProfile,
    UntrimmedProfile,
    VariantProfile,
    allowed_list,
    check_places,
    code_width,
    column_order,
    column_sum,
    compile_pattern,
    conditional_requirement,
    key_columns,
    required_list,
    serial_date,
    unmojibake,
)

CHECK_MAX_MISSING = "max_missing"
CHECK_MAX_DUPLICATES = "max_duplicates"
CHECK_REQUIRED_COLUMN = "required_column"
CHECK_COLUMN_TYPE = "column_type"
CHECK_MAX_AFFIXES = "max_affixes"
CHECK_VALUE_RANGE = "value_range"
CHECK_SCHEMA_CHANGE = "schema_change"
CHECK_ROW_DROP = "row_drop"
CHECK_ROW_GROWTH = "row_growth"
CHECK_MISSING_INCREASE = "missing_increase"
CHECK_MEAN_CHANGE = "mean_change"
CHECK_UNIQUE = "unique"
CHECK_UNIQUE_KEY = "unique_key"
CHECK_BASELINE_AGE = "baseline_age"
CHECK_MAX_AGE = "max_age"
CHECK_MAX_AHEAD = "max_ahead"
CHECK_MIN_ROWS = "min_rows"
CHECK_ALLOWED_VALUES = "allowed_values"
CHECK_PATTERN = "pattern"
CHECK_CHECK_DIGIT = "check_digit"
CHECK_REQUIRED_VALUES = "required_values"
CHECK_COLUMN_ORDER = "column_order"
CHECK_CONSISTENT_VALUES = "consistent_values"
CHECK_SCIENTIFIC_NOTATION = "scientific_notation"
CHECK_MOJIBAKE = "mojibake"
CHECK_DATE_SERIAL = "date_serial"
CHECK_FORMULA = "formula"
CHECK_UNTRIMMED = "untrimmed"
CHECK_LOST_ZEROS = "lost_zeros"
CHECK_REQUIRED_WHEN = "required_when"
CHECK_COLUMN_SUM = "column_sum"
CHECK_MAX_DECIMALS = "max_decimals"
# A baseline stamped up to this many seconds after the clock counts as 0
# seconds old (clocks of two machines differ a little); later is an error.
CLOCK_SKEW_TOLERANCE = 300
# A bound of a --range check: a number for int/float columns, a date for date
# and datetime columns, a datetime for date and datetime columns, None for an
# open side.
Bound = int | float | date | datetime | None
ValueRange = tuple[Bound, Bound]
Observed = tuple[int | float | str | None, int | float | str | None]  # column min, max
COLUMN_TYPES = ("int", "float", "bool", "date", "datetime", "string")
# Inferred column types that satisfy each required type.
_SATISFIES = {
    "int": {"int"},
    "float": {"int", "float"},
    "bool": {"bool"},
    "date": {"date"},
    "datetime": {"date", "datetime"},
    "string": set(COLUMN_TYPES),
}
_MAX_LISTED = 10  # columns named in a "missing column" message
_NO_BASELINE_COUNT = "the baseline has no 'missing' count for it"
# Why a column named by a per-column missing_increase limit cannot be compared.
_NOT_IN_BASELINE = "the baseline has no column of that name"
_NOT_IN_FILE = "the file no longer has it"
_IN_NEITHER = "neither the file nor the baseline has it"
_UNCOMPARABLE = (_NO_BASELINE_COUNT, _NOT_IN_BASELINE, _NOT_IN_FILE, _IN_NEITHER)
# Why a column named by --max-mean-change has no relative change to measure.
_NO_BASELINE_MEAN = "the baseline has no mean for it"
_NO_MEAN_NOW = "the file has no mean for it"
_ZERO_BASELINE_MEAN = "the baseline's mean is 0, so a relative change cannot be measured"
_MEAN_UNCOMPARABLE = (
    _NO_BASELINE_MEAN,
    _NO_MEAN_NOW,
    _ZERO_BASELINE_MEAN,
    _NOT_IN_BASELINE,
    _NOT_IN_FILE,
    _IN_NEITHER,
)


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one threshold on one column (or on the whole file)."""

    check: str
    column: str | None  # None for file-level checks
    limit: float
    value: float
    passed: bool
    detail: str = ""  # extra context for messages (not part of the JSON output)
    hint: str = ""  # a present column that matches after stripping whitespace
    expected: str = ""  # column_type checks: the required type
    actual: str = ""  # column_type checks: the inferred type
    found: tuple[tuple[str, int], ...] = ()  # max_affixes checks: (affix, cells)
    bounds: ValueRange = (None, None)  # value_range checks: the allowed range
    observed: Observed = (None, None)  # value_range checks: the column's min and max
    repeated: tuple[tuple[str, int], ...] = ()  # unique checks: most repeated (value, cells)
    key: tuple[str, ...] = ()  # unique_key checks: the key's columns
    repeated_keys: tuple[tuple[tuple[str, ...], int], ...] = ()  # unique_key: (values, rows)
    skipped: int = 0  # unique_key checks: rows with a missing key cell, not checked
    # schema_change checks with --allow-type-change: the rules given and the
    # type changes they tolerated (not counted in ``value``).
    allowed_rules: tuple[TypeChangeRule, ...] = ()
    tolerated: tuple[TypeChange, ...] = ()
    # schema_change checks with --allow-added-column / --allow-removed-column:
    # the names given and the added or removed columns they tolerated.
    allowed_added: tuple[str, ...] = ()
    tolerated_added: tuple[str, ...] = ()
    allowed_removed: tuple[str, ...] = ()
    tolerated_removed: tuple[str, ...] = ()
    generated_at: str | None = None  # baseline_age checks: the baseline's stamp
    newest: str | None = None  # max_age and max_ahead checks: the column's newest value
    allowed: tuple[str, ...] = ()  # allowed_values checks: the values given
    unexpected: tuple[tuple[str, int], ...] = ()  # allowed_values: most frequent (value, cells)
    # allowed_values checks from --allowed-values-file: the file the values came from
    allowed_file: str | None = None
    pattern: str = ""  # pattern checks: the regular expression given
    mismatched: tuple[tuple[str, int], ...] = ()  # pattern checks: most frequent (value, cells)
    scheme: str = ""  # check_digit checks: the scheme given, such as "cuit"
    invalid: tuple[tuple[str, int], ...] = ()  # check_digit: most frequent (value, cells)
    mean_before: int | float | None = None  # mean_change checks: the baseline's mean
    mean_after: float | None = None  # mean_change checks: the current mean
    required: tuple[str, ...] = ()  # required_values checks: the values given
    absent: tuple[str, ...] = ()  # required_values checks: the values no cell holds
    # column_order checks: (left, operator, right), the rows checked, the rows
    # that break the order and those whose values cannot be compared, with the
    # first of each as (data row, left value, right value); ``skipped`` counts
    # the rows with a missing cell.
    order: tuple[str, str, str] | None = None
    checked: int = 0
    violations: int = 0
    uncomparable: int = 0
    out_of_order: tuple[tuple[int, str, str], ...] = ()
    uncomparable_rows: tuple[tuple[int, str, str], ...] = ()
    # consistent_values checks: the values written in more than one way and
    # the groups listed, each as its spellings with their cells, most common first.
    variant_groups: int = 0
    variants: tuple[tuple[tuple[str, int], ...], ...] = ()
    # scientific_notation checks: most frequent (value, cells) in scientific notation
    scientific: tuple[tuple[str, int], ...] = ()
    # mojibake checks: most frequent garbled (value, cells)
    mojibake: tuple[tuple[str, int], ...] = ()
    # date_serial checks: most frequent (value, cells) written as date serials
    serials: tuple[tuple[str, int], ...] = ()
    # formula checks: most frequent (value, cells) a spreadsheet reads as formulas
    formulas: tuple[tuple[str, int], ...] = ()
    # untrimmed checks: most frequent (cell text as read, cells) with surrounding whitespace
    untrimmed_values: tuple[tuple[str, int], ...] = ()
    # lost_zeros checks: the code width, and most frequent (value, cells) shorter than it
    width: int = 0
    lost_zeros: tuple[tuple[str, int], ...] = ()
    # max_decimals checks: the places allowed, and most frequent (value, cells) needing more
    places: int = 0
    decimals: tuple[tuple[str, int], ...] = ()
    # required_when checks: the condition column and its values; ``checked``
    # counts the rows that hold one of them, ``value`` those that lack the
    # column, and ``missing_rows`` lists the first as (data row, condition value).
    when: str = ""
    when_values: tuple[str, ...] = ()
    missing_rows: tuple[tuple[int, str], ...] = ()
    # column_sum checks: (total, added columns, subtracted columns) and the
    # tolerance; ``checked``, ``skipped``, ``violations`` (the rows that do not
    # add up) and ``uncomparable`` count rows, and the first of each are listed
    # as (data row, total as read, sum) and (data row, column, value).
    column_sum: tuple[str, tuple[str, ...], tuple[str, ...]] | None = None
    tolerance: str = ""
    mismatched_rows: tuple[tuple[int, str, str], ...] = ()
    unaddable_rows: tuple[tuple[int, str, str], ...] = ()

    def describe(self) -> str:
        """One-line, human-readable explanation used on stderr and in Markdown."""
        if self.check == CHECK_MAX_MISSING:
            return (
                f"column '{self.column}' has {_fmt(self.value)}% missing values "
                f"(limit {_fmt(self.limit)}%)"
            )
        if self.check == CHECK_REQUIRED_COLUMN:
            if self.passed:
                return f"required column '{self.column}' is present"
            message = f"required column '{self.column}' is missing (columns: {self.detail})"
            return message + (f"; did you mean '{self.hint}'?" if self.hint else "")
        if self.check == CHECK_COLUMN_TYPE:
            if self.passed:
                return f"column '{self.column}' is {self.actual}, as required ({self.expected})"
            message = f"column '{self.column}' is {self.actual}, expected {self.expected}"
            return message + (f" ({self.detail})" if self.detail else "")
        if self.check == CHECK_MAX_AFFIXES:
            count = int(self.value)
            noun = "number affix" if count == 1 else "number affixes"
            verb = "mixes" if count > 1 else "has"
            found = ", ".join(f'"{a}" in {n} cell' + ("s" if n != 1 else "") for a, n in self.found)
            return f"column '{self.column}' {verb} {count} {noun}" + (
                f": {found} (limit {int(self.limit)})" if found else f" (limit {int(self.limit)})"
            )
        if self.check == CHECK_VALUE_RANGE:
            return self._describe_range()
        if self.check == CHECK_SCHEMA_CHANGE:
            return self._describe_schema_change()
        if self.check == CHECK_ROW_DROP:
            change = f"fell {_fmt(self.value)}%" if self.value > 0 else "did not fall"
            return (
                f"row count {change} since the baseline "
                f"({self.detail} rows; limit {_fmt(self.limit)}%)"
            )
        if self.check == CHECK_ROW_GROWTH:
            return self._describe_row_growth()
        if self.check == CHECK_MISSING_INCREASE:
            return self._describe_missing_increase()
        if self.check == CHECK_MEAN_CHANGE:
            return self._describe_mean_change()
        if self.check == CHECK_UNIQUE:
            return self._describe_unique()
        if self.check == CHECK_UNIQUE_KEY:
            return self._describe_unique_key()
        if self.check == CHECK_BASELINE_AGE:
            return self.detail
        if self.check == CHECK_MAX_AGE:
            return self._describe_max_age()
        if self.check == CHECK_MAX_AHEAD:
            return self._describe_max_ahead()
        if self.check == CHECK_ALLOWED_VALUES:
            return self._describe_allowed_values()
        if self.check == CHECK_PATTERN:
            return self._describe_pattern()
        if self.check == CHECK_CHECK_DIGIT:
            return self._describe_check_digit()
        if self.check == CHECK_REQUIRED_VALUES:
            return self._describe_required_values()
        if self.check == CHECK_COLUMN_ORDER:
            return self._describe_column_order()
        if self.check == CHECK_CONSISTENT_VALUES:
            return self._describe_consistent_values()
        if self.check == CHECK_SCIENTIFIC_NOTATION:
            return self._describe_scientific()
        if self.check == CHECK_MOJIBAKE:
            return self._describe_mojibake()
        if self.check == CHECK_DATE_SERIAL:
            return self._describe_date_serial()
        if self.check == CHECK_FORMULA:
            return self._describe_formula()
        if self.check == CHECK_UNTRIMMED:
            return self._describe_untrimmed()
        if self.check == CHECK_LOST_ZEROS:
            return self._describe_lost_zeros()
        if self.check == CHECK_MAX_DECIMALS:
            return self._describe_max_decimals()
        if self.check == CHECK_REQUIRED_WHEN:
            return self._describe_required_when()
        if self.check == CHECK_COLUMN_SUM:
            return self._describe_column_sum()
        if self.check == CHECK_MIN_ROWS:
            rows = int(self.value)
            noun = "data row" if rows == 1 else "data rows"
            return f"the file has {rows} {noun} (at least {int(self.limit)} required)"
        return f"{_fmt(self.value)} duplicate rows (limit {_fmt(self.limit)})"

    def _describe_row_growth(self) -> str:
        before = self.detail.split(" -> ", 1)[0]
        if before == "0" and self.detail != "0 -> 0":
            return (
                "row count rose since the baseline, which had no rows, so the growth cannot "
                f"be measured ({self.detail} rows; limit {_fmt(self.limit)}%)"
            )
        change = f"rose {_fmt(self.value)}%" if self.value > 0 else "did not rise"
        return (
            f"row count {change} since the baseline ({self.detail} rows; limit {_fmt(self.limit)}%)"
        )

    def _describe_schema_change(self) -> str:
        allowed = ""
        tolerated = [
            *(f"added '{name}'" for name in self.tolerated_added),
            *(f"removed '{name}'" for name in self.tolerated_removed),
            *(_type_change(t) for t in self.tolerated),
        ]
        if tolerated:
            allowed = " (allowed: " + "; ".join(tolerated) + ")"
        if self.passed:
            if tolerated:
                return "no schema changes since the baseline" + allowed
            return "no columns added, removed or retyped since the baseline"
        noun = "change" if self.value == 1 else "changes"
        return f"{int(self.value)} schema {noun} since the baseline: {self.detail}" + allowed

    def _describe_unique(self) -> str:
        if self.passed:
            return f"column '{self.column}' has no repeated values"
        count = int(self.value)
        verb = "cell repeats" if count == 1 else "cells repeat"
        examples = ", ".join(f'"{value}" in {cells} cells' for value, cells in self.repeated)
        return f"column '{self.column}' is not unique: {count} {verb} an earlier value" + (
            f" ({examples})" if examples else ""
        )

    def _describe_consistent_values(self) -> str:
        if self.passed:
            return f"column '{self.column}' has every value written one way"
        groups = self.variant_groups
        cells = int(self.value)
        noun = "value" if groups == 1 else "values"
        differ = "cell differs" if cells == 1 else "cells differ"
        listed = "; ".join(_spellings(group) for group in self.variants)
        return (
            f"column '{self.column}' has {groups} {noun} written in more than one way "
            f"({cells} {differ} from the most common spelling)" + (f": {listed}" if listed else "")
        )

    def _describe_scientific(self) -> str:
        if self.passed:
            return f"column '{self.column}' has no values in scientific notation"
        count = int(self.value)
        noun = "cell" if count == 1 else "cells"
        examples = ", ".join(
            f'"{value}" in {cells} cell' + ("s" if cells != 1 else "")
            for value, cells in self.scientific
        )
        return (
            f"column '{self.column}' has {count} {noun} written in scientific notation, "
            "as spreadsheets save long numbers (only the digits of the mantissa are kept; "
            "export the column as text)" + (f": {examples}" if examples else "")
        )

    def _describe_mojibake(self) -> str:
        if self.passed:
            return f"column '{self.column}' has no text garbled by a wrong encoding"
        count = int(self.value)
        noun = "cell" if count == 1 else "cells"
        examples = ", ".join(
            f'"{_visible(value)}" in {cells} cell'
            + ("s" if cells != 1 else "")
            + f" ({_repair_hint(value)})"
            for value, cells in self.mojibake
        )
        return (
            f"column '{self.column}' has {count} {noun} with text garbled by a wrong encoding "
            "(UTF-8 read as Windows-1252, or characters replaced by U+FFFD; fix the step "
            "that converted the file)" + (f": {examples}" if examples else "")
        )

    def _describe_date_serial(self) -> str:
        if self.passed:
            return f"column '{self.column}' has no spreadsheet date serials"
        count = int(self.value)
        noun = "cell" if count == 1 else "cells"
        examples = ", ".join(
            f'"{_visible(value)}" in {cells} cell'
            + ("s" if cells != 1 else "")
            + f" ({_serial_hint(value)})"
            for value, cells in self.serials
        )
        return (
            f"column '{self.column}' has {count} {noun} written as spreadsheet date serials "
            "(the column was saved as a number; format it as a date before exporting)"
            + (f": {examples}" if examples else "")
        )

    def _describe_lost_zeros(self) -> str:
        if self.passed:
            return f"column '{self.column}' has no codes shorter than {self.width} digits"
        count = int(self.value)
        noun = "cell that lost its" if count == 1 else "cells that lost their"
        examples = ", ".join(
            f'"{value}" in {cells} cell'
            + ("s" if cells != 1 else "")
            + f' (probably "{value.zfill(self.width)}")'
            for value, cells in self.lost_zeros
        )
        return (
            f"column '{self.column}' has {count} {noun} leading zeros (shorter than "
            f"{self.width} digits, as a spreadsheet saves codes as numbers; export the column "
            "as text)" + (f": {examples}" if examples else "")
        )

    def _describe_max_decimals(self) -> str:
        unit = "decimal place" if self.places == 1 else "decimal places"
        if self.passed:
            return f"column '{self.column}' has no numbers with more than {self.places} {unit}"
        count = int(self.value)
        noun = "cell" if count == 1 else "cells"
        examples = ", ".join(
            f'"{value}" in {cells} cell' + ("s" if cells != 1 else "")
            for value, cells in self.decimals
        )
        return (
            f"column '{self.column}' has {count} {noun} with more than {self.places} {unit} "
            "(round the column before exporting)" + (f": {examples}" if examples else "")
        )

    def _describe_untrimmed(self) -> str:
        if self.passed:
            return f"column '{self.column}' has no cells with leading or trailing whitespace"
        count = int(self.value)
        examples = ", ".join(
            f'"{_visible(value)}" in {cells} cell' + ("s" if cells != 1 else "")
            for value, cells in self.untrimmed_values
        )
        return (
            f"column '{self.column}' has {count} {'cell' if count == 1 else 'cells'} with "
            "leading or trailing whitespace (joins and lookups on the column miss them; trim "
            "the column before exporting)" + (f": {examples}" if examples else "")
        )

    def _describe_column_sum(self) -> str:
        assert self.column_sum is not None
        total, add, subtract = self.column_sum
        terms = [f"'{name}'" for name in add]
        expression = " + ".join(terms) if terms else ""
        for name in subtract:
            expression += f" - '{name}'" if expression else f"-'{name}'"
        names = f"columns '{total}' = {expression}"
        if self.tolerance != "0":
            names += f" (tolerance {self.tolerance})"
        skipped = ""
        if self.skipped:
            noun = (
                "row with a missing total was"
                if self.skipped == 1
                else "rows with a missing total were"
            )
            skipped = f"; {self.skipped} {noun} skipped"
        noun = "row" if self.checked == 1 else "rows"
        if self.passed:
            if not self.checked:
                return f"{names} have no rows with a total to check{skipped}"
            every = "the checked row" if self.checked == 1 else f"all {self.checked} checked rows"
            return f"{names} add up in {every}{skipped}"
        parts = []
        if self.violations:
            rows = "; ".join(
                f'data row {number}: "{_visible(value)}" but the parts add up to {added}'
                for number, value, added in self.mismatched_rows
            )
            more = ", ..." if self.violations > len(self.mismatched_rows) and rows else ""
            parts.append(
                f"{self.violations} {'does' if self.violations == 1 else 'do'} not add up"
                + (f" ({rows}{more})" if rows else "")
            )
        if self.uncomparable:
            rows = "; ".join(
                f"data row {number}: '{name}' is \"{_visible(value)}\""
                for number, name, value in self.unaddable_rows
            )
            more = ", ..." if self.uncomparable > len(self.unaddable_rows) and rows else ""
            parts.append(
                f"{self.uncomparable} cannot be added" + (f" ({rows}{more})" if rows else "")
            )
        return (
            f"{names} fail in {int(self.value)} of {self.checked} checked {noun}: "
            + "; ".join(parts)
            + skipped
        )

    def _describe_required_when(self) -> str:
        shown = [f'"{_visible(value)}"' for value in self.when_values[:_MAX_LISTED]]
        if len(self.when_values) > _MAX_LISTED:
            shown.append(f"... ({len(self.when_values)} values)")
        if len(self.when_values) == 1:
            condition = f"'{self.when}' is {shown[0]}"
        else:
            condition = f"'{self.when}' is one of {', '.join(shown)}"
        if self.passed:
            if not self.checked:
                return f"column '{self.column}' was not checked: no row where {condition}"
            every = "the row" if self.checked == 1 else f"all {self.checked} rows"
            return f"column '{self.column}' is present in {every} where {condition}"
        noun = "row" if self.checked == 1 else "rows"
        if len(self.when_values) == 1:
            listed = ", ".join(str(number) for number, _ in self.missing_rows)
        else:
            listed = ", ".join(
                f'{number} ("{_visible(value)}")' for number, value in self.missing_rows
            )
        rows = ""
        if listed:
            rows = f" (data row{'s' if len(self.missing_rows) != 1 else ''} {listed}"
            rows += ", ..." if int(self.value) > len(self.missing_rows) else ""
            rows += ")"
        return (
            f"column '{self.column}' is missing in {int(self.value)} of {self.checked} "
            f"{noun} where {condition}{rows}"
        )

    def _describe_formula(self) -> str:
        if self.passed:
            return f"column '{self.column}' has no values a spreadsheet would read as formulas"
        count = int(self.value)
        noun, read_as = ("cell", "a formula") if count == 1 else ("cells", "formulas")
        examples = ", ".join(
            f'"{_visible(value)}" in {cells} cell' + ("s" if cells != 1 else "")
            for value, cells in self.formulas
        )
        return (
            f"column '{self.column}' has {count} {noun} that a spreadsheet would read as "
            f"{read_as} (CSV injection; clean them or prefix them with an apostrophe before "
            "opening the file in a spreadsheet)" + (f": {examples}" if examples else "")
        )

    def _describe_unique_key(self) -> str:
        names = " + ".join(f"'{name}'" for name in self.key)
        skipped = ""
        if self.skipped:
            noun = (
                "row with a missing key cell was"
                if self.skipped == 1
                else ("rows with a missing key cell were")
            )
            skipped = f"; {self.skipped} {noun} skipped"
        if self.passed:
            return f"key {names} has no repeated values{skipped}"
        count = int(self.value)
        verb = "row repeats" if count == 1 else "rows repeat"
        examples = ", ".join(
            " + ".join(f'"{value}"' for value in values) + f" in {rows} rows"
            for values, rows in self.repeated_keys
        )
        return (
            f"key {names} is not unique: {count} {verb} an earlier key"
            + (f" ({examples})" if examples else "")
            + skipped
        )

    def _describe_missing_increase(self) -> str:
        if self.detail in _UNCOMPARABLE:
            return f"column '{self.column}' cannot be compared with the baseline ({self.detail})"
        if self.value > 0:
            change = f"rose {_fmt(self.value)} points"
        else:
            change = "did not rise"
        return (
            f"column '{self.column}' missing values {change} since the baseline "
            f"({self.detail}; limit {_fmt(self.limit)} points)"
        )

    def _describe_mean_change(self) -> str:
        if self.detail in _MEAN_UNCOMPARABLE:
            return f"column '{self.column}' cannot be compared with the baseline ({self.detail})"
        if not self.value:
            change = "did not change"
        else:
            direction = "rose" if self.detail == "rose" else "fell"
            # The 4 decimals of JSON without an exponent (94857.6923%), except
            # for a change too small for them, which must not read as 0.
            shown = f"{self.value:.4f}".rstrip("0").rstrip(".")
            change = f"{direction} {shown if shown != '0' else f'{self.value:.2g}'}%"
        assert self.mean_before is not None and self.mean_after is not None
        return (
            f"column '{self.column}' mean {change} since the baseline "
            f"({_mean_text(self.mean_before)} -> {_mean_text(self.mean_after)}; "
            f"limit {_fmt(self.limit)}%)"
        )

    def _describe_allowed_values(self) -> str:
        listed = ", ".join(self.allowed[:_MAX_LISTED])
        if len(self.allowed) > _MAX_LISTED:
            listed += f", ... ({len(self.allowed)} values)"
        if self.passed:
            return f"column '{self.column}' has only allowed values ({listed})"
        count = int(self.value)
        noun = "cell" if count == 1 else "cells"
        examples = ", ".join(
            f'"{value}" in {cells} cell' + ("s" if cells != 1 else "")
            for value, cells in self.unexpected
        )
        return (
            f"column '{self.column}' has {count} {noun} outside the allowed values ({listed})"
            + (f": {examples}" if examples else "")
        )

    def _describe_required_values(self) -> str:
        total = len(self.required)
        noun = "value" if total == 1 else "values"
        if self.passed:
            listed = ", ".join(self.required[:_MAX_LISTED])
            if total > _MAX_LISTED:
                listed += ", ..."
            every = "the required value" if total == 1 else f"all {total} required values"
            return f"column '{self.column}' has {every} ({listed})"
        absent = ", ".join(f'"{value}"' for value in self.absent[:_MAX_LISTED])
        if len(self.absent) > _MAX_LISTED:
            absent += f", ... ({len(self.absent)} values)"
        return (
            f"column '{self.column}' lacks {len(self.absent)} of {total} required {noun}: {absent}"
        )

    def _describe_column_order(self) -> str:
        assert self.order is not None
        left, operator, right = self.order
        names = f"columns '{left}' {operator} '{right}'"
        skipped = ""
        if self.skipped:
            noun = (
                "row with a missing cell was"
                if self.skipped == 1
                else "rows with a missing cell were"
            )
            skipped = f"; {self.skipped} {noun} skipped"
        noun = "row" if self.checked == 1 else "rows"
        if self.passed:
            if not self.checked:
                return f"{names} have no rows with both values to check{skipped}"
            every = "the checked row" if self.checked == 1 else f"all {self.checked} checked rows"
            return f"{names} hold in {every}{skipped}"
        broken = ">" if operator == "<=" else ">="
        parts = []
        if self.violations:
            rows = "; ".join(
                f'data row {number}: "{low}" {broken} "{high}"'
                for number, low, high in self.out_of_order
            )
            parts.append(f"{self.violations} out of order" + (f" ({rows})" if rows else ""))
        if self.uncomparable:
            rows = "; ".join(
                f'data row {number}: "{low}", "{high}"'
                for number, low, high in self.uncomparable_rows
            )
            parts.append(f"{self.uncomparable} cannot be compared" + (f" ({rows})" if rows else ""))
        return (
            f"{names} fail in {int(self.value)} of {self.checked} checked {noun}: "
            + "; ".join(parts)
            + skipped
        )

    def _describe_pattern(self) -> str:
        shown = code_span(self.pattern)
        if self.passed:
            return f"column '{self.column}' matches the pattern {shown}"
        count = int(self.value)
        noun = "cell that does" if count == 1 else "cells that do"
        examples = ", ".join(
            f'"{value}" in {cells} cell' + ("s" if cells != 1 else "")
            for value, cells in self.mismatched
        )
        return f"column '{self.column}' has {count} {noun} not match the pattern {shown}" + (
            f": {examples}" if examples else ""
        )

    def _describe_check_digit(self) -> str:
        label = scheme_label(self.scheme)
        if self.passed:
            return f"column '{self.column}' has only valid {label} numbers"
        count = int(self.value)
        noun = (
            f"cell that is not a valid {label} number"
            if count == 1
            else (f"cells that are not valid {label} numbers")
        )
        examples = ", ".join(
            f'"{value}" in {cells} cell' + ("s" if cells != 1 else "")
            for value, cells in self.invalid
        )
        return f"column '{self.column}' has {count} {noun}" + (f": {examples}" if examples else "")

    def _describe_max_age(self) -> str:
        limit = format_duration(int(self.limit))
        if self.detail == _NO_VALUES:
            return f"column '{self.column}' has no values, so it has no newest value to check"
        if self.actual not in _AGE_TYPES:
            message = (
                f"column '{self.column}' is {self.actual}, an age needs date or datetime values"
            )
            return message + (f" ({self.detail})" if self.detail else "")
        if self.detail:  # values whose time cannot be placed without a guess
            return f"column '{self.column}' cannot be checked for its age ({self.detail})"
        if self.value < 0:
            ahead = format_duration(-int(self.value))
            return (
                f"column '{self.column}' is fresh: its newest value {self.newest} is {ahead} "
                f"ahead of the clock (limit {limit})"
            )
        state = "is fresh" if self.passed else "is stale"
        return (
            f"column '{self.column}' {state}: its newest value {self.newest} is "
            f"{format_duration(int(self.value))} old (limit {limit})"
        )

    def _describe_max_ahead(self) -> str:
        limit = format_duration(int(self.limit))
        if self.detail == _NO_VALUES:
            return f"column '{self.column}' has no values, so none is ahead of the clock"
        if self.actual not in _AGE_TYPES:
            message = (
                f"column '{self.column}' is {self.actual}, a time ahead of the clock needs "
                "date or datetime values"
            )
            return message + (f" ({self.detail})" if self.detail else "")
        if self.detail:  # values whose time cannot be placed without a guess
            return f"column '{self.column}' cannot be checked for values ahead ({self.detail})"
        if self.value <= 0:
            # A date is a day that began at midnight; a date-time is an instant.
            verb = "began" if self.actual == "date" else "is"
            return (
                f"column '{self.column}' is not ahead of the clock: its newest value "
                f"{self.newest} {verb} {format_duration(-int(self.value))} before it "
                f"(limit {limit})"
            )
        state = "is within the limit" if self.passed else "is too far ahead"
        return (
            f"column '{self.column}' {state}: its newest value {self.newest} is "
            f"{format_duration(int(self.value))} ahead of the clock (limit {limit})"
        )

    def _describe_range(self) -> str:
        # Open sides stay empty, as in the option: 0.., ..5000, 0..5000.
        span = "..".join("" if bound is None else _exact(bound) for bound in self.bounds)
        if self.actual not in _RANGE_TYPES[self.expected]:
            if self.passed:
                return f"column '{self.column}' has no values to check against {span}"
            message = (
                f"column '{self.column}' is {self.actual}, a range needs {self.expected} values"
            )
            return message + (f" ({self.detail})" if self.detail else "")
        if self.detail:  # values of the right type that cannot be compared with the bounds
            return f"column '{self.column}' cannot be checked against {span} ({self.detail})"
        verb = "is within" if self.passed else "has values outside"
        first, last = (_exact(v) for v in self.observed)
        return f"column '{self.column}' {verb} {span} (min {first}, max {last})"


# Column types a --max-age check applies to.
_AGE_TYPES = {"date", "datetime"}
_NO_VALUES = "it has no values"

# Column types a range applies to, by the kind of its bounds. Dates and
# date-times apply to both temporal types; see docs/decisions/0003.
_RANGE_TYPES = {
    "int or float": {"int", "float"},
    "date": {"date", "datetime"},
    "datetime": {"date", "datetime"},
}


# CSV and check metadata can contain terminal escape/control characters.
# Render them as numeric references instead of silently passing them into
# Markdown job summaries. JSON representations remain completely unchanged.
_CONTROL_ENTITIES = {
    codepoint: f"&#{codepoint};" for codepoint in (*range(9), *range(10, 32), *range(127, 160))
}
# These invisible Unicode characters can disguise distinct CSV identifiers,
# change bidirectional display order or split rendered lines. Unlike numeric
# HTML references, plain ASCII markers remain visible after Markdown parsing.
# Preserve ordinary RTL and Indic script joiners (U+200C/U+200D).
_INVISIBLE_FORMAT_CHARS = (
    0x00AD,  # soft hyphen
    0x034F,  # combining grapheme joiner
    0x061C,  # Arabic letter mark
    0x180E,  # Mongolian vowel separator
    0x200B,  # zero-width space
    0x200E,  # left-to-right mark
    0x200F,  # right-to-left mark
    *range(0x202A, 0x202F),  # bidirectional embedding / overrides
    0x2028,  # Unicode line separator
    0x2029,  # Unicode paragraph separator
    *range(0x2060, 0x2065),  # word joiner and invisible mathematical separators
    *range(0x2066, 0x2070),  # bidirectional isolates and deprecated controls
    0xFEFF,  # embedded byte-order mark
)
_CONTROL_ENTITIES.update(
    {codepoint: f"[U+{codepoint:04X}]" for codepoint in _INVISIBLE_FORMAT_CHARS}
)


def escape_control_chars(text: str) -> str:
    """Make invisible formatting and dangerous controls visible; retain ordinary tabs."""
    return text.translate(_CONTROL_ENTITIES)


def code_span(text: str) -> str:
    """``text`` as one Markdown code span, so the backslashes of ``\\d`` or ``\\.`` show as written.

    The fence is one backtick longer than the longest run of backticks in
    ``text`` (padded with spaces when ``text`` starts or ends with one), and
    line breaks become spaces, so the span stays on one line.
    """
    text = escape_control_chars(text.replace("\r", " ").replace("\n", " "))
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _exact(value: int | float | str | date | None) -> str:
    """A bound or an observed value as written: 80000.0 as 80000, 1234.56 as 1234.56."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e16:
        return str(int(value))
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _fmt(number: float) -> str:
    """Print 10.0 as 10 and keep real decimals (12.5, 33.3333)."""
    return f"{number:g}" if number == int(number) else f"{number:.4g}"


@dataclass(frozen=True)
class TypeChangeRule:
    """A type change that ``schema_change_check`` tolerates (``--allow-type-change``).

    ``before`` and ``after`` are inferred column types (``COLUMN_TYPES``);
    ``column`` limits the rule to one column, ``None`` applies it to every
    column. The pair is matched exactly: ``int -> float`` says nothing about
    ``int -> string``.
    """

    before: str
    after: str
    column: str | None = None

    def __post_init__(self) -> None:
        for kind in (self.before, self.after):
            if kind not in COLUMN_TYPES:
                raise ValueError(
                    f"unknown column type {kind!r}; use one of {', '.join(COLUMN_TYPES)}"
                )
        if self.before == self.after:
            raise ValueError(f"{self.before}:{self.after} is not a type change")
        if self.column is not None and not self.column:
            raise ValueError("a type change rule needs a column name or None")

    def matches(self, change: TypeChange) -> bool:
        """Whether this rule tolerates ``change``."""
        return (
            change.before == self.before
            and change.after == self.after
            and (self.column is None or change.column == self.column)
        )

    def __str__(self) -> str:
        rule = f"{self.before}:{self.after}"
        return rule if self.column is None else f"{self.column}={rule}"


def _type_change(change: TypeChange) -> str:
    return f"'{change.column}' {change.before} -> {change.after}"


def _column_names(names: Iterable[str], parameter: str) -> tuple[str, ...]:
    """Validated, unique column names for ``schema_change_check`` (order kept)."""
    if isinstance(names, str):
        raise TypeError(f"{parameter} takes column names, not one string {names!r}")
    unique = tuple(dict.fromkeys(names))
    for name in unique:
        if not isinstance(name, str):
            raise TypeError(f"{parameter} takes column names, not {name!r}")
        if not name:
            raise ValueError(f"{parameter} takes non-empty column names")
    return unique


def schema_change_check(
    comparison: Comparison,
    allowed_type_changes: Iterable[TypeChangeRule] = (),
    allowed_added_columns: Iterable[str] = (),
    allowed_removed_columns: Iterable[str] = (),
) -> CheckResult:
    """A check that fails when columns were added, removed or changed type since the baseline.

    A type change matched by one of ``allowed_type_changes`` is tolerated:
    it is not counted in ``value`` and is listed in ``tolerated``. Likewise an
    added column named in ``allowed_added_columns`` (``tolerated_added``) and
    a removed column named in ``allowed_removed_columns``
    (``tolerated_removed``); names match exactly. Repeated rules and names
    count once.
    """
    rules = tuple(dict.fromkeys(allowed_type_changes))
    for rule in rules:
        if not isinstance(rule, TypeChangeRule):
            raise TypeError(f"allowed_type_changes takes TypeChangeRule items, not {rule!r}")
    allowed_added = _column_names(allowed_added_columns, "allowed_added_columns")
    allowed_removed = _column_names(allowed_removed_columns, "allowed_removed_columns")
    tolerated = tuple(
        change for change in comparison.type_changes if any(rule.matches(change) for rule in rules)
    )
    counted = [change for change in comparison.type_changes if change not in tolerated]
    tolerated_added = tuple(name for name in comparison.added_columns if name in allowed_added)
    tolerated_removed = tuple(
        name for name in comparison.removed_columns if name in allowed_removed
    )
    added = [name for name in comparison.added_columns if name not in tolerated_added]
    removed = [name for name in comparison.removed_columns if name not in tolerated_removed]
    parts = []
    if added:
        parts.append("added " + ", ".join(f"'{name}'" for name in added))
    if removed:
        parts.append("removed " + ", ".join(f"'{name}'" for name in removed))
    parts.extend(_type_change(change) for change in counted)
    changes = (
        comparison.schema_changes - len(tolerated) - len(tolerated_added) - len(tolerated_removed)
    )
    return CheckResult(
        check=CHECK_SCHEMA_CHANGE,
        column=None,
        limit=0,
        value=changes,
        passed=changes == 0,
        detail="; ".join(parts),
        allowed_rules=rules,
        tolerated=tolerated,
        allowed_added=allowed_added,
        tolerated_added=tolerated_added,
        allowed_removed=allowed_removed,
        tolerated_removed=tolerated_removed,
    )


def _limit(limit: float) -> Fraction:
    """A percentage limit as the exact decimal written (``0.1`` is 1/10, not a binary float)."""
    return Fraction(str(limit))


def _shown(value: Fraction) -> float:
    """A percentage for reports: 4 decimals, but never 0 for a value that is not 0."""
    rounded = round(float(value), 4)
    return rounded if rounded or not value else float(value)


def _share(missing: int, rows: int) -> Fraction:
    """Missing cells as an exact percentage of ``rows`` (0 for an empty file)."""
    return Fraction(100 * missing, rows) if rows else Fraction(0)


def row_drop_check(comparison: Comparison, max_drop: float) -> CheckResult:
    """A check that fails when the row count fell by more than ``max_drop`` % of the baseline's.

    More rows than the baseline, or a baseline without rows, is no drop. The
    comparison is exact (fractions of the row counts); a drop equal to the
    limit passes.
    """
    before, after = comparison.rows_before, comparison.rows_after
    drop = Fraction(100 * (before - after), before) if before > after else Fraction(0)
    return CheckResult(
        check=CHECK_ROW_DROP,
        column=None,
        limit=max_drop,
        value=_shown(drop),
        passed=drop <= _limit(max_drop),
        detail=f"{before} -> {after}",
    )


def row_growth_check(comparison: Comparison, max_growth: float) -> CheckResult:
    """A check that fails when the row count rose by more than ``max_growth`` % of the baseline's.

    The opposite of ``row_drop_check``, for an export that ran twice into the
    same file, a join that fans out or a filter that was lost. ``max_growth``
    may exceed 100 (``100`` lets the file double). Fewer rows than the
    baseline is no growth; a baseline without rows has no percentage to grow
    from, so the check passes and its message says so. The comparison is
    exact (fractions of the row counts); a growth equal to the limit passes.
    """
    before, after = comparison.rows_before, comparison.rows_after
    growth = Fraction(100 * (after - before), before) if before and after > before else Fraction(0)
    return CheckResult(
        check=CHECK_ROW_GROWTH,
        column=None,
        limit=max_growth,
        value=_shown(growth),
        passed=growth <= _limit(max_growth),
        detail=f"{before} -> {after}",
    )


_DURATION_UNITS = (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1))


def format_duration(seconds: int) -> str:
    """``seconds`` in words, every non-zero unit: ``9 days 4 hours``, ``0 seconds``."""
    parts = []
    for unit, size in _DURATION_UNITS:
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {unit}" + ("s" if count != 1 else ""))
    return " ".join(parts) or "0 seconds"


def baseline_age_check(comparison: Comparison, max_age: int, now: datetime) -> CheckResult:
    """A check that fails when the baseline report is more than ``max_age`` seconds old.

    The age is ``now`` (an aware datetime) minus the baseline's
    ``generated_at`` stamp, written by ``--record-time``, in whole seconds;
    an age equal to the limit passes. A baseline without a stamp, or with
    one that is not a ``YYYY-MM-DDTHH:MM:SSZ`` time, fails and says why: the
    file's modification time is never used, since copying or downloading
    the file changes it. A stamp up to ``CLOCK_SKEW_TOLERANCE`` seconds in
    the future counts as 0 seconds old; later fails.
    """
    if isinstance(max_age, bool) or not isinstance(max_age, int):
        raise TypeError(f"max_age must be a whole number of seconds, not {max_age!r}")
    if max_age <= 0:
        raise ValueError(f"max_age must be positive, not {max_age}")
    # tzinfo alone does not make a datetime aware: implementations may
    # return None for utcoffset(), which otherwise breaks timestamp arithmetic.
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be an aware datetime (with a UTC offset)")
    stamp = comparison.baseline_generated_at
    limit = format_duration(max_age)
    if stamp is None:
        return _age_problem(
            max_age, stamp, "the baseline has no 'generated_at' time (write it with --record-time)"
        )
    generated = parse_stamp(stamp)
    if generated is None:
        return _age_problem(
            max_age,
            stamp,
            f"the baseline's 'generated_at' is not a UTC time like 2026-10-16T04:06:00Z: {stamp!r}",
        )
    age = (now - generated) // timedelta(seconds=1)
    if age < -CLOCK_SKEW_TOLERANCE:
        return _age_problem(
            max_age,
            stamp,
            f"the baseline was generated in the future: {stamp} is {format_duration(-age)} "
            f"ahead of the clock ({format_stamp(now)})",
        )
    age = max(age, 0)
    return CheckResult(
        check=CHECK_BASELINE_AGE,
        column=None,
        limit=max_age,
        value=age,
        passed=age <= max_age,
        detail=f"the baseline is {format_duration(age)} old (generated {stamp}; limit {limit})",
        generated_at=stamp,
    )


def _age_problem(max_age: int, stamp: str | None, detail: str) -> CheckResult:
    """A failed ``baseline_age`` check whose age cannot be known."""
    return CheckResult(
        check=CHECK_BASELINE_AGE,
        column=None,
        limit=max_age,
        value=0,
        passed=False,
        detail=detail,
        generated_at=stamp,
    )


def missing_increase_checks(
    comparison: Comparison,
    max_increase: float | None,
    column_max_increase: Mapping[str, float] | None = None,
) -> list[CheckResult]:
    """One check per compared column: missing share rose by at most its limit, in points.

    ``max_increase`` applies to every column present in both reports;
    ``column_max_increase`` maps column names to their own limit, which
    overrides ``max_increase`` for that column and can be used without it
    (``max_increase`` is then ``None`` and only the named columns are
    checked). The share of missing cells is computed exactly from the counts
    of both reports (``Comparison.missing_counts``), so the rounded
    ``missing_pct`` never hides a rise just above the limit; a rise equal to
    the limit passes. A baseline column without a ``missing`` count fails and
    says why. Columns added since the baseline are not compared by
    ``max_increase``: they are schema changes. A column named in
    ``column_max_increase`` that cannot be compared (added since the
    baseline, removed from the file, or in neither report) fails and says
    why, after the compared columns, instead of being ignored.
    """
    limits = dict(column_max_increase or {})
    results = []
    for count in comparison.missing_counts:
        limit = limits.pop(count.column, max_increase)
        if limit is None:
            continue
        after = _share(count.after, comparison.rows_after)
        if count.before is None:
            results.append(_uncompared(count.column, limit, _NO_BASELINE_COUNT))
            continue
        before = _share(count.before, comparison.rows_before)
        rise = after - before
        results.append(
            CheckResult(
                check=CHECK_MISSING_INCREASE,
                column=count.column,
                limit=limit,
                value=_shown(rise),
                passed=rise <= _limit(limit),
                detail=f"{_fmt(_shown(before))}% -> {_fmt(_shown(after))}%",
            )
        )
    for name, limit in limits.items():  # named columns that were not compared
        if name in comparison.added_columns:
            detail = _NOT_IN_BASELINE
        elif name in comparison.removed_columns:
            detail = _NOT_IN_FILE
        else:
            detail = _IN_NEITHER
        results.append(_uncompared(name, limit, detail))
    return results


def _uncompared(column: str, limit: float, detail: str) -> CheckResult:
    """A failed ``missing_increase`` check for a column that cannot be compared."""
    return CheckResult(
        check=CHECK_MISSING_INCREASE,
        column=column,
        limit=limit,
        value=0,
        passed=False,
        detail=detail,
    )


def mean_change_checks(
    comparison: Comparison, column_max_changes: Mapping[str, float]
) -> list[CheckResult]:
    """One check per named column: its mean changed by at most its limit, in % of the baseline's.

    ``column_max_changes`` maps column names to a limit, a percentage of the
    baseline's mean of 0 or more (it may exceed 100). The change is
    ``|after - before| / |before|`` in either direction, computed exactly on
    the means as both reports show them (``Comparison.means``), so a change
    equal to the limit passes. This catches a column whose values all moved
    by a factor while its type, missing values and row count stayed the
    same: a thousands separator read as a decimal mark, amounts in cents
    instead of units, another currency. A named column fails and says why,
    instead of being ignored, when it has no relative change to measure: no
    mean in the baseline or in the file (not numeric, or no values), a
    baseline mean of 0 (unless the mean is still 0), or a column that is not
    in both reports. Checks follow the current report's column order, then
    the columns that could not be compared, in the order given.
    """
    limits = dict(column_max_changes)
    results = []
    for mean in comparison.means:
        if mean.column not in limits:
            continue
        limit = limits.pop(mean.column)
        if mean.before is None:
            results.append(_unmeasured_mean(mean.column, limit, _NO_BASELINE_MEAN, mean))
            continue
        if mean.after is None:
            results.append(_unmeasured_mean(mean.column, limit, _NO_MEAN_NOW, mean))
            continue
        before, after = _exact_mean(mean.before), _exact_mean(mean.after)
        if not before and after:
            results.append(_unmeasured_mean(mean.column, limit, _ZERO_BASELINE_MEAN, mean))
            continue
        change = abs(after - before) * 100 / abs(before) if before else Fraction(0)
        results.append(
            CheckResult(
                check=CHECK_MEAN_CHANGE,
                column=mean.column,
                limit=limit,
                value=_shown(change),
                passed=change <= _limit(limit),
                detail="rose" if after > before else "fell",
                mean_before=mean.before,
                mean_after=mean.after,
            )
        )
    for name, limit in limits.items():  # named columns that were not compared
        if name in comparison.added_columns:
            detail = _NOT_IN_BASELINE
        elif name in comparison.removed_columns:
            detail = _NOT_IN_FILE
        else:
            detail = _IN_NEITHER
        results.append(_unmeasured_mean(name, limit, detail))
    return results


def _exact_mean(mean: int | float) -> Fraction:
    """A reported mean as the exact decimal it shows (``12.3`` is 123/10)."""
    return Fraction(mean) if isinstance(mean, int) else Fraction(repr(mean))


def _mean_text(mean: int | float) -> str:
    """A mean for messages: ``1234.5``, ``1234500``, ``1.5e-07``."""
    if isinstance(mean, float) and mean.is_integer() and abs(mean) < 1e15:
        return str(int(mean))
    return repr(mean)  # an int as written, however large


def _unmeasured_mean(
    column: str, limit: float, detail: str, mean: ColumnMean | None = None
) -> CheckResult:
    """A failed ``mean_change`` check for a column whose change cannot be measured."""
    return CheckResult(
        check=CHECK_MEAN_CHANGE,
        column=column,
        limit=limit,
        value=0,
        passed=False,
        detail=detail,
        mean_before=None if mean is None else mean.before,
        mean_after=None if mean is None else mean.after,
    )


def _bound_kind(bound: Bound) -> str:
    """``number``, ``date`` or ``date-time`` (``datetime`` is a subclass of ``date``)."""
    if isinstance(bound, datetime):
        return "date-time"
    return "date" if isinstance(bound, date) else "number"


def range_bounds_problem(low: Bound, high: Bound) -> str | None:
    """Why ``low`` and ``high`` cannot bound one range, or ``None`` when they can.

    Both bounds must be of the same kind (numbers, dates or date-times), and
    two date-times must both have a UTC offset or both lack one, since the two
    cannot be ordered. An open side (``None``) goes with any bound.
    """
    if low is None or high is None:
        return None
    if _bound_kind(low) != _bound_kind(high):
        return "both bounds must be numbers, both dates or both date-times"
    if isinstance(low, datetime) and isinstance(high, datetime):
        if (low.tzinfo is None) != (high.tzinfo is None):
            return "both date-times must have a UTC offset, or neither"
    return None


def _within(first: Any, last: Any, low: Any, high: Any) -> bool:
    """True when ``first..last`` lies inside the inclusive bounds (``None`` is open)."""
    return (low is None or first >= low) and (high is None or last <= high)


def _range_check(name: str, column: ColumnProfile, bounds: ValueRange) -> CheckResult:
    """The ``value_range`` check of one column against inclusive ``bounds``.

    Dates and date-times are compared as described in ADR 0003: date bounds
    compare calendar days, date-time bounds compare times (instants when the
    values have a UTC offset), and a comparison that would need a guessed time
    zone fails and says why.
    """
    low, high = bounds
    if isinstance(low, datetime) or isinstance(high, datetime):
        expected = "datetime"
    elif isinstance(low, date) or isinstance(high, date):
        expected = "date"
    else:
        expected = "int or float"
    wanted = _RANGE_TYPES[expected]

    def result(passed: bool, detail: str = "", observed: Observed = (None, None)) -> CheckResult:
        return CheckResult(
            check=CHECK_VALUE_RANGE,
            column=name,
            limit=1,
            value=1 if passed else 0,
            passed=passed,
            detail=detail,
            expected=expected,
            actual=column.type,
            bounds=bounds,
            observed=observed,
        )

    if column.distinct == 0:
        return result(True)
    if column.type not in wanted:
        hint = column.type_hint
        if hint is None or hint.type not in wanted:
            return result(False)
        noun = "value does" if hint.nonconforming == 1 else "values do"
        examples = ", ".join(f'"{v}"' for v in hint.examples)
        return result(False, f"{hint.nonconforming} {noun} not fit: {examples}")
    seen = (column.min, column.max)
    if expected == "int or float":
        return result(_within(*seen, low, high), observed=seen)
    if column.min is None:  # a datetime column mixing values with and without an offset
        return result(False, "it mixes values with and without a UTC offset, so it has no range")
    # Date and datetime columns report ISO 8601 text that parse_datetime accepts.
    first, last = (_moment(value) for value in seen)
    with_offset = first.tzinfo is not None
    if expected == "date":
        if with_offset:
            return result(
                False,
                "its values have a UTC offset, so their calendar day depends on the time zone; "
                "use date-times with an offset as bounds",
            )
        return result(_within(first.date(), last.date(), low, high), observed=seen)
    bound = low if low is not None else high  # both have an offset, or neither
    if with_offset != (isinstance(bound, datetime) and bound.tzinfo is not None):
        detail = (
            "its values have a UTC offset and the bounds do not"
            if with_offset
            else "its values have no UTC offset and the bounds do"
        )
        return result(False, detail)
    return result(_within(first, last, low, high), observed=seen)


def _max_age_check(
    name: str, column: ColumnProfile, max_age: int, now: datetime, utc_offset: timedelta | None
) -> CheckResult:
    """The ``max_age`` check: the newest value of ``column`` is at most ``max_age`` seconds old.

    The age is ``now`` minus the newest value, in whole seconds. Values with a
    UTC offset are instants; values without one are placed at ``utc_offset``,
    and without it the check fails instead of guessing a time zone (ADR 0003,
    ADR 0009). A ``date`` column's newest day counts until its end; in a
    ``datetime`` column, a date without a time is midnight, as in ``--range``.
    A newest value ahead of the clock is ``value`` below 0 and passes.
    """
    newest = None if column.max is None else str(column.max)

    def result(passed: bool, value: int = 0, detail: str = "") -> CheckResult:
        return CheckResult(
            check=CHECK_MAX_AGE,
            column=name,
            limit=max_age,
            value=value,
            passed=passed,
            detail=detail,
            actual=column.type,
            newest=newest,
        )

    if column.distinct == 0:  # an empty column (reported as string): no data at all
        return result(False, detail=_NO_VALUES)
    if column.type not in _AGE_TYPES:
        hint = column.type_hint
        detail = ""
        if hint is not None and hint.type in _AGE_TYPES:
            noun = "value does" if hint.nonconforming == 1 else "values do"
            examples = ", ".join(f'"{v}"' for v in hint.examples)
            detail = f"{hint.nonconforming} {noun} not fit: {examples}"
        return result(False, detail=detail)
    if newest is None:  # a datetime column mixing values with and without an offset
        return result(False, detail="it mixes values with and without a UTC offset")
    moment = _moment(newest)
    if column.type == "date":
        moment += timedelta(days=1)  # the day lasts until the next midnight
    if moment.tzinfo is None:
        if utc_offset is None:
            return result(
                False,
                detail="its values have no UTC offset; give the offset the export writes its "
                "times in, such as --utc-offset=-04:00",
            )
        moment = moment.replace(tzinfo=timezone(utc_offset))
    age = (now - moment) // timedelta(seconds=1)
    return result(age <= max_age, value=age)


def _max_ahead_check(
    name: str, column: ColumnProfile, max_ahead: int, now: datetime, utc_offset: timedelta | None
) -> CheckResult:
    """The ``max_ahead`` check: the newest value of ``column`` is at most ``max_ahead`` seconds
    after ``now``.

    ``value`` is the newest value minus ``now``, in whole seconds, negative
    when it is not ahead. Times are placed as in ``max_age`` (no time zone is
    guessed), but a ``date`` column's newest day counts from its start, so a
    day that has begun is never ahead. A column with no values passes: none
    of them is ahead (ADR 0009, issue #327).
    """
    newest = None if column.max is None else str(column.max)

    def result(passed: bool, value: int = 0, detail: str = "") -> CheckResult:
        return CheckResult(
            check=CHECK_MAX_AHEAD,
            column=name,
            limit=max_ahead,
            value=value,
            passed=passed,
            detail=detail,
            actual=column.type,
            newest=newest,
        )

    if column.distinct == 0:  # an empty column (reported as string): nothing is ahead
        return result(True, detail=_NO_VALUES)
    if column.type not in _AGE_TYPES:
        hint = column.type_hint
        detail = ""
        if hint is not None and hint.type in _AGE_TYPES:
            noun = "value does" if hint.nonconforming == 1 else "values do"
            examples = ", ".join(f'"{v}"' for v in hint.examples)
            detail = f"{hint.nonconforming} {noun} not fit: {examples}"
        return result(False, detail=detail)
    if newest is None:  # a datetime column mixing values with and without an offset
        return result(False, detail="it mixes values with and without a UTC offset")
    moment = _moment(newest)  # a date is the midnight its day begins
    if moment.tzinfo is None:
        if utc_offset is None:
            return result(
                False,
                detail="its values have no UTC offset; give the offset the export writes its "
                "times in, such as --utc-offset=-04:00",
            )
        moment = moment.replace(tzinfo=timezone(utc_offset))
    ahead = (moment - now) // timedelta(seconds=1)
    return result(ahead <= max_ahead, value=ahead)


def _unique_check(name: str, column: ColumnProfile, rows: int) -> CheckResult:
    """A check that fails when ``column`` has a non-missing value more than once.

    Each column counts its stripped, non-missing values, and every cell is
    either missing or one of them, so the cells that repeat an earlier value
    are the non-missing cells minus the distinct values. The examples are the
    repeated values among the column's top values (none with ``top_n`` 0).
    """
    repeated = rows - column.missing - column.distinct
    return CheckResult(
        check=CHECK_UNIQUE,
        column=name,
        limit=0,
        value=repeated,
        passed=repeated <= 0,
        repeated=tuple((value, cells) for value, cells in column.top_values if cells > 1),
    )


def _allowed_values_check(domain: DomainProfile) -> CheckResult:
    """A check that fails when a non-missing cell holds a value outside ``domain.allowed``."""
    return CheckResult(
        check=CHECK_ALLOWED_VALUES,
        column=domain.column,
        limit=0,
        value=domain.unexpected,
        passed=domain.unexpected == 0,
        allowed=domain.allowed,
        unexpected=domain.examples,
    )


def _pattern_check(profile: PatternProfile) -> CheckResult:
    """A check that fails when a non-missing cell does not match ``profile.pattern``."""
    return CheckResult(
        check=CHECK_PATTERN,
        column=profile.column,
        limit=0,
        value=profile.mismatched,
        passed=profile.mismatched == 0,
        pattern=profile.pattern,
        mismatched=profile.examples,
    )


def _check_digit_check(profile: CheckDigitProfile) -> CheckResult:
    """A check that fails when a non-missing cell is not a valid ``profile.scheme`` identifier."""
    return CheckResult(
        check=CHECK_CHECK_DIGIT,
        column=profile.column,
        limit=0,
        value=profile.invalid,
        passed=profile.invalid == 0,
        scheme=profile.scheme,
        invalid=profile.examples,
    )


def _visible(value: str) -> str:
    """``value`` with whitespace other than a plain space and invisible characters escaped.

    Spellings that differ only in such characters (a non-breaking space, a tab,
    a zero-width space) would otherwise look identical in a message.
    """
    return "".join(
        (f"\\u{ord(char):04x}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08x}")
        if char != " " and (char.isspace() or category(char) in {"Cc", "Cf"})
        else char
        for char in value
    )


def _spellings(group: tuple[tuple[str, int], ...]) -> str:
    """``"Cochabamba" in 12 cells, "COCHABAMBA" in 3`` (at most ``_MAX_LISTED`` spellings)."""
    (value, cells), *others = group
    shown = [f'"{_visible(value)}" in {cells} {"cell" if cells == 1 else "cells"}']
    shown += [f'"{_visible(other)}" in {count}' for other, count in others[: _MAX_LISTED - 1]]
    if len(group) > _MAX_LISTED:
        shown.append(f"... ({len(group)} spellings)")
    return ", ".join(shown)


def _consistent_values_check(variant: VariantProfile) -> CheckResult:
    """A check that fails when a value of ``variant.column`` is written in more than one way."""
    return CheckResult(
        check=CHECK_CONSISTENT_VALUES,
        column=variant.column,
        limit=0,
        value=variant.cells,
        passed=variant.groups == 0,
        variant_groups=variant.groups,
        variants=variant.examples,
    )


def _repair_hint(value: str) -> str:
    """``probably "Peña"`` for a garbled ``value``, or ``characters lost``."""
    repaired = unmojibake(value)
    if repaired is None or REPLACEMENT_CHARACTER in repaired:
        return "characters lost"
    return f'probably "{_visible(repaired)}"'


def _mojibake_check(profile: MojibakeProfile) -> CheckResult:
    """A check that fails when a non-missing cell of ``profile.column`` is garbled."""
    return CheckResult(
        check=CHECK_MOJIBAKE,
        column=profile.column,
        limit=0,
        value=profile.cells,
        passed=profile.cells == 0,
        mojibake=profile.examples,
    )


def _serial_hint(value: str) -> str:
    """``probably 2026-11-05`` for a date serial ``value``, or why no date is given."""
    stands_for = serial_date(value)
    if stands_for is None:
        return "Excel's 1900-02-29, a date that does not exist"
    return f"probably {stands_for}"


def _date_serial_check(profile: DateSerialProfile) -> CheckResult:
    """A check that fails when a non-missing cell of ``profile.column`` is a date serial."""
    return CheckResult(
        check=CHECK_DATE_SERIAL,
        column=profile.column,
        limit=0,
        value=profile.cells,
        passed=profile.cells == 0,
        serials=profile.examples,
    )


def _max_decimals_check(profile: DecimalsProfile) -> CheckResult:
    """A check that fails when a number of ``profile.column`` needs more decimal places."""
    return CheckResult(
        check=CHECK_MAX_DECIMALS,
        column=profile.column,
        limit=0,
        value=profile.cells,
        passed=profile.cells == 0,
        places=profile.places,
        decimals=profile.examples,
    )


def _lost_zeros_check(profile: LostZerosProfile) -> CheckResult:
    """A check that fails when a code of ``profile.column`` has fewer digits than its width."""
    return CheckResult(
        check=CHECK_LOST_ZEROS,
        column=profile.column,
        limit=0,
        value=profile.cells,
        passed=profile.cells == 0,
        width=profile.width,
        lost_zeros=profile.examples,
    )


def _untrimmed_check(profile: UntrimmedProfile) -> CheckResult:
    """A check that fails when a cell of ``profile.column`` has surrounding whitespace."""
    return CheckResult(
        check=CHECK_UNTRIMMED,
        column=profile.column,
        limit=0,
        value=profile.cells,
        passed=profile.cells == 0,
        untrimmed_values=profile.examples,
    )


def _formula_check(profile: FormulaProfile) -> CheckResult:
    """A check that fails when a spreadsheet would read a cell of ``profile.column`` as formula."""
    return CheckResult(
        check=CHECK_FORMULA,
        column=profile.column,
        limit=0,
        value=profile.cells,
        passed=profile.cells == 0,
        formulas=profile.examples,
    )


def _scientific_check(profile: ScientificProfile) -> CheckResult:
    """A check that fails when a non-missing cell of ``profile.column`` is in E notation."""
    return CheckResult(
        check=CHECK_SCIENTIFIC_NOTATION,
        column=profile.column,
        limit=0,
        value=profile.cells,
        passed=profile.cells == 0,
        scientific=profile.examples,
    )


def _required_values_check(presence: PresenceProfile) -> CheckResult:
    """A check that fails when a value of ``presence.required`` is in no non-missing cell."""
    return CheckResult(
        check=CHECK_REQUIRED_VALUES,
        column=presence.column,
        limit=0,
        value=len(presence.absent),
        passed=not presence.absent,
        required=presence.required,
        absent=presence.absent,
    )


def _column_order_check(order: OrderProfile) -> CheckResult:
    """A check that fails when a checked row breaks ``order`` or cannot be compared."""
    failing = order.violations + order.uncomparable
    return CheckResult(
        check=CHECK_COLUMN_ORDER,
        column=None,
        limit=0,
        value=failing,
        passed=failing == 0,
        skipped=order.skipped,
        order=(order.left, order.operator, order.right),
        checked=order.checked,
        violations=order.violations,
        uncomparable=order.uncomparable,
        out_of_order=order.examples,
        uncomparable_rows=order.uncomparable_examples,
    )


def _required_when_check(profile: ConditionalProfile) -> CheckResult:
    """A check that fails when a row that meets the condition lacks ``profile.column``."""
    return CheckResult(
        check=CHECK_REQUIRED_WHEN,
        column=profile.column,
        limit=0,
        value=profile.missing,
        passed=profile.missing == 0,
        checked=profile.checked,
        when=profile.when,
        when_values=profile.values,
        missing_rows=profile.examples,
    )


def _column_sum_check(profile: SumProfile) -> CheckResult:
    """A check that fails when a checked row does not add up or cannot be added."""
    failing = profile.mismatches + profile.uncomparable
    return CheckResult(
        check=CHECK_COLUMN_SUM,
        column=None,
        limit=0,
        value=failing,
        passed=failing == 0,
        skipped=profile.skipped,
        column_sum=(profile.total, profile.add, profile.subtract),
        tolerance=profile.tolerance,
        checked=profile.checked,
        violations=profile.mismatches,
        uncomparable=profile.uncomparable,
        mismatched_rows=profile.examples,
        unaddable_rows=profile.uncomparable_examples,
    )


def _unique_key_check(key: KeyProfile) -> CheckResult:
    """A check that fails when two checked rows share the values of ``key``'s columns."""
    return CheckResult(
        check=CHECK_UNIQUE_KEY,
        column=None,
        limit=0,
        value=key.repeated,
        passed=key.repeated == 0,
        key=key.columns,
        repeated_keys=key.examples,
        skipped=key.skipped,
    )


def _moment(value: int | float | str | None) -> datetime:
    """The date-time of a date or datetime column's min or max (a date is midnight)."""
    moment = parse_datetime(str(value))
    assert moment is not None, value  # the column type guarantees it
    return moment


def evaluate(
    report: Report,
    max_missing: float | None = None,
    max_duplicates: int | None = None,
    required_columns: Iterable[str] = (),
    column_max_missing: Mapping[str, float] | None = None,
    column_types: Mapping[str, str] | None = None,
    column_max_affixes: Mapping[str, int] | None = None,
    column_ranges: Mapping[str, ValueRange] | None = None,
    unique_columns: Iterable[str] = (),
    unique_keys: Iterable[Iterable[str]] = (),
    column_max_ages: Mapping[str, int] | None = None,
    now: datetime | None = None,
    utc_offset: timedelta | None = None,
    min_rows: int | None = None,
    allowed_values: Mapping[str, Iterable[str]] | None = None,
    patterns: Mapping[str, str] | None = None,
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
    column_max_aheads: Mapping[str, int] | None = None,
    column_sums: Iterable[tuple[str, Iterable[str], Iterable[str]]] = (),
    max_decimals: Mapping[str, int] | None = None,
) -> list[CheckResult]:
    """Evaluate the requested thresholds; a value equal to its limit passes.

    ``column_max_missing`` maps column names to their own missing-value
    limit, which overrides ``max_missing`` for that column and can be used
    without it. A limit for a column that is not in the header fails as a
    ``required_column`` check, because it usually means a typo or a renamed
    column; it is not silently ignored.

    ``column_types`` maps column names to a required type from
    ``COLUMN_TYPES``. A column satisfies it when its inferred type can be used
    as that type (int columns satisfy float, date columns satisfy datetime,
    every column satisfies string); a column with no values passes. When a
    failing string column has a type hint matching the requirement, the
    message names the stray values. Unknown names fail as ``required_column``.

    ``column_max_affixes`` maps column names to the most distinct number
    affixes (``Report.number_affixes``) the column may contain; ``1`` fails a
    column that mixes currencies or units. The report must have been built
    with number affixes, or no affix could ever be found: ``ValueError`` is
    raised instead of passing silently. Unknown names fail as
    ``required_column``.

    ``column_ranges`` maps column names to ``(min, max)`` bounds, inclusive,
    either of which may be ``None``: numbers for ``int`` and ``float``
    columns, ``datetime.date`` values for ``date`` and ``datetime`` columns
    (comparing calendar days), or ``datetime.datetime`` values for ``date``
    and ``datetime`` columns (comparing times; instants when the values have
    a UTC offset). The column's min and max must lie within them; a column
    with no values passes. A column of another type fails and says so (naming
    the stray values when its type hint fits), and so does a comparison that
    would need a guessed time zone (see ADR 0003). Bounds of different kinds,
    or date-times with and without an offset, raise ``ValueError``. Unknown
    names fail as ``required_column``.

    ``unique_columns`` names columns that must not have a non-missing value
    more than once, such as an invoice number or a tracking code. Values
    compare as the report counts them: stripped of surrounding whitespace,
    case-sensitive, as text (``007`` and ``7`` differ); missing cells never
    repeat. The check's ``value`` is the number of cells that repeat an
    earlier value, exact also when they are not among the top values, and
    ``repeated`` lists the repeated top values. Unknown names fail as
    ``required_column``.

    ``unique_keys`` are composite keys, each a sequence of column names (an
    invoice number and a line number): two rows must not share the values of
    all of them. The report must have been built with the same keys
    (``profile_file(..., unique_keys=...)``), which measures them in the
    single pass (``Report.keys``); a key it lacks raises ``ValueError``. Key
    cells compare like ``unique_columns`` values; a row with a missing key
    cell is not checked and is counted in the check's ``skipped``. The
    check's ``value`` is the number of rows that repeat an earlier row's key,
    exact, and ``repeated_keys`` lists the first keys found repeated. A key
    may use columns left out of the profile by ``columns``, since rows are
    read whole. Unknown names fail as ``required_column``.

    ``column_max_ages`` maps column names to the most seconds their newest
    value may lie before ``now`` (an aware datetime, required with it), for
    exports that stopped being refreshed. Only ``date`` and ``datetime``
    columns qualify; a column of another type, or with no values, fails.
    Values with a UTC offset are compared as instants; values without one
    are taken at ``utc_offset`` (a ``timedelta``), and without it their
    check fails instead of guessing a time zone. A ``date`` column's newest
    day counts until its end. A newest value ahead of ``now`` passes, with a
    negative ``value``. Unknown names fail as ``required_column`` (ADR 0009).

    ``column_max_aheads`` maps column names to the most seconds (0 or more)
    their newest value may lie after ``now`` (required with it), for event
    columns that cannot hold future dates: a sale, a dispatch, a delivery.
    Times are placed as for ``column_max_ages`` and with the same
    ``utc_offset``, but a ``date`` column's newest day counts from its
    start, so a day that has begun is never ahead. A column with no values
    passes; one of another type fails. ``value`` is how far ahead the newest
    value is, negative when it is not ahead (issue #327).

    ``min_rows`` is the fewest data rows the file may have (``Report.rows``,
    the rows analyzed), at least 1: a file with only its header passes every
    other gate, since nothing in it is missing, repeated or out of range.

    ``allowed_values`` maps column names to the values their non-missing
    cells may hold, such as a status or currency code. The report must have
    been built with the same lists (``profile_file(..., allowed_values=...)``),
    which counts the cells outside them (``Report.domains``); a list it lacks
    raises ``ValueError``. Values compare stripped, case-sensitive, as text;
    the check's ``value`` is the exact number of cells outside the list and
    ``unexpected`` names the most frequent of their values. Unknown names fail
    as ``required_column``.

    ``patterns`` maps column names to regular expressions that every
    non-missing value must match as a whole (``re.fullmatch``), such as a
    postal code or a tax id format. As with ``allowed_values``, the report
    must have been built with the same patterns (``Report.patterns``); one it
    lacks raises ``ValueError``, and so does an empty or invalid pattern. The
    check's ``value`` is the exact number of cells that do not match and
    ``mismatched`` names the most frequent of their values. Unknown names
    fail as ``required_column``.

    ``check_digits`` maps column names to a check-digit scheme (``"cuit"``, ``"rut"``,
    ``"cpf"``, ``"cnpj"``, ``"gtin"``, ``"nit"``, ``"ruc"``, ``"ruc-py"``, ``"rut-uy"`` or
    ``"nif-es"``, see ``checkdigits``) that every non-missing value must satisfy, such as a tax
    id or a barcode. As with ``patterns``, the report must have been built with the same schemes
    (``Report.check_digits``); one it lacks raises ``ValueError``, and so does an unknown
    scheme. The check's ``value`` is the exact number of cells that are not valid identifiers
    and ``invalid`` names the most frequent of their values. Unknown names fail as
    ``required_column``.

    ``required_values`` maps column names to values that at least one
    non-missing cell must hold, such as every branch or warehouse of a
    consolidated export. The report must have been built with the same lists
    (``profile_file(..., required_values=...)``), which looks each value up
    after the pass (``Report.presences``); a list it lacks raises
    ``ValueError``. Values compare stripped, case-sensitive, as text; the
    check's ``value`` is the number of listed values no cell holds and
    ``absent`` names them, in the order given. Unknown names fail as
    ``required_column``.

    ``consistent_values`` names columns whose values must each be written one
    way: two distinct values that differ only in case, accents or runs of
    whitespace (``profile.variant_key``) fail, such as ``COCHABAMBA`` and
    ``Cochabamba``. The report must have been built with the same names
    (``profile_file(..., consistent_values=...)``, ``Report.variants``); a
    name it lacks raises ``ValueError``. The check's ``value`` is the number
    of cells not written like the most common spelling of their value,
    ``variant_groups`` the number of such values and ``variants`` the groups
    with the most such cells, up to the report's ``top_n``. Unknown names
    fail as ``required_column``.

    ``forbid_scientific`` names columns whose non-missing values must not be
    written in scientific notation (``profile.is_scientific``), as
    spreadsheets save numbers of 12 or more digits (``7,79E+12``), which
    loses digits of identifiers such as GTINs, tax ids or tracking numbers.
    The report must have been built with the same names
    (``profile_file(..., forbid_scientific=...)``, ``Report.scientific``); a
    name it lacks raises ``ValueError``. The check's ``value`` is the number
    of such cells and ``scientific`` lists the most frequent of their values,
    up to the report's ``top_n``. Unknown names fail as ``required_column``.

    ``forbid_mojibake`` names columns whose non-missing values must not hold
    text garbled by a wrong encoding (``profile.unmojibake``): a UTF-8 export
    read as Windows-1252 (``PeÃ±a`` for ``Peña``) or letters a decoder
    replaced by U+FFFD. The report must have been built with the same names
    (``profile_file(..., forbid_mojibake=...)``, ``Report.mojibake``); a name
    it lacks raises ``ValueError``. The check's ``value`` is the number of
    such cells and ``mojibake`` lists the most frequent of their values, up
    to the report's ``top_n``. Unknown names fail as ``required_column``.

    ``forbid_date_serial`` names date or date-time columns whose non-missing
    values must not be spreadsheet date serials (``profile.is_date_serial``),
    such as ``46331`` for 2026-11-05. The report must have been built with
    the same names (``profile_file(..., forbid_date_serial=...)``,
    ``Report.date_serials``); a name it lacks raises ``ValueError``. The
    check's ``value`` is the number of such cells and ``serials`` lists the
    most frequent of their values, up to the report's ``top_n``. Unknown
    names fail as ``required_column``.

    ``forbid_formula`` names columns whose non-missing values a spreadsheet
    must not read as formulas: values that start with ``=`` or ``@``, or with
    ``+`` or ``-`` and are not a number under the report's reading options
    nor a lone sign (``profile.FormulaProfile``), such as
    ``=HYPERLINK(...)``, the classic CSV injection. The report must have been
    built with the same names (``profile_file(..., forbid_formula=...)``,
    ``Report.formulas``); a name it lacks raises ``ValueError``. The check's
    ``value`` is the number of such cells and ``formulas`` lists the most
    frequent of their values, up to the report's ``top_n``. Unknown names
    fail as ``required_column``.

    ``forbid_untrimmed`` names columns whose non-missing cells must not have
    leading or trailing whitespace (``profile.UntrimmedProfile``), such as a
    code padded from a fixed-width field (``"ALM01   "``), which joins and
    lookups downstream do not match. The report must have been built with the
    same names (``profile_file(..., forbid_untrimmed=...)``,
    ``Report.untrimmed_values``); a name it lacks raises ``ValueError``. The
    check's ``value`` is the number of such cells (the column's
    ``untrimmed``) and ``untrimmed_values`` lists the most frequent of their
    texts as read, up to the report's ``top_n``. Unknown names fail as
    ``required_column``.

    ``forbid_lost_zeros`` maps code columns to their number of digits (2 to
    64), such as ``{"Código DANE": 5}``: a non-missing value made of fewer
    ASCII digits lost its leading zeros when a spreadsheet saved the codes as
    numbers, such as ``5001`` for ``05001`` (``profile.LostZerosProfile``).
    The report must have been built with the same widths
    (``profile_file(..., forbid_lost_zeros=...)``, ``Report.lost_zeros``); a
    column it lacks or measured with another width raises ``ValueError``, and
    so does an invalid width. The check's ``value`` is the number of such
    cells, ``width`` the width given and ``lost_zeros`` lists the most
    frequent of their values, up to the report's ``top_n``. Unknown names
    fail as ``required_column``.

    ``column_orders`` are ``(left, operator, right)`` triples (operator
    ``"<="`` or ``"<"``), such as ``("Despacho", "<=", "Entrega")``: every row
    must keep that order between its two values, such as a delivery date not
    before its dispatch date or a delivered quantity not above the ordered
    one. The report must have been built with the same orders
    (``profile_file(..., column_orders=...)``), which compares the rows in
    the single pass (``Report.orders``); an order it lacks raises
    ``ValueError``, and so does an invalid one. The check's ``value`` is the
    number of checked rows that break the order (``violations``) or whose
    two values cannot be compared (``uncomparable``: text, booleans, a number
    and a date, a time with a UTC offset and one without); rows with a
    missing cell are ``skipped``. ``out_of_order`` and ``uncomparable_rows``
    list the first of those rows. The columns may be left out of the profile
    by ``columns``, since rows are read whole. Unknown names fail as
    ``required_column``.

    ``required_when`` are ``(column, when, values)`` triples, such as
    ``("Fecha entrega", "Estado", ["Entregado"])``: every row whose ``when``
    cell, stripped, is one of ``values`` (case-sensitive, as text) must have
    a non-missing ``column`` cell, for columns filled only on some rows (a
    delivery date once a parcel is delivered, a tracking number once an order
    is dispatched). The report must have been built with the same triples
    (``profile_file(..., required_when=...)``), which checks the rows in the
    single pass (``Report.conditionals``); a triple it lacks raises
    ``ValueError``, and so does an invalid one. The check's ``value`` is the
    number of rows that meet the condition and lack the column, ``checked``
    the number that meet it, and ``missing_rows`` lists the first failing
    rows as ``(data row, condition value)``. The columns may be left out of
    the profile by ``columns``. Unknown names fail as ``required_column``.

    ``column_sums`` are ``(total, add, subtract)`` triples, such as
    ``("Total", ["Subtotal", "IVA"], ["Descuento"])``: every row's ``total``
    must be the sum of its ``add`` columns minus its ``subtract`` columns,
    added exactly as decimals, within the tolerance the report was profiled
    with. The report must have been built with the same triples
    (``profile_file(..., column_sums=..., sum_tolerance=...)``), which adds
    the rows in the single pass (``Report.sums``); a triple it lacks raises
    ``ValueError``, and so does an invalid one. The check's ``value`` is the
    number of checked rows that do not add up (``violations``) or that hold a
    cell that is not a number (``uncomparable``); rows with a missing total
    are ``skipped``, and a missing part counts as 0. ``mismatched_rows`` and
    ``unaddable_rows`` list the first of those rows. The columns may be left
    out of the profile by ``columns``. Unknown names fail as
    ``required_column``.

    ``max_decimals`` maps number columns to the most decimal places their
    values may need (0 to 64), such as ``{"Importe": 2}``: a value such as
    ``3.3000000000000003`` (floating-point residue) or ``1395.0528`` (an
    amount not rounded to cents) needs more (``profile.DecimalsProfile``;
    trailing zeros do not count). The report must have been built with the
    same limits (``profile_file(..., max_decimals=...)``,
    ``Report.decimals``), which reads the values with the reading options; a
    column it lacks or measured with another limit raises ``ValueError``,
    and so does an invalid limit. The check's ``value`` is the number of such
    cells, ``places`` the limit given and ``decimals`` lists the most
    frequent of their values, up to the report's ``top_n``. Unknown names
    fail as ``required_column``.

    ``required_columns`` are matched exactly (case-sensitive) against the
    file's whole header (``Report.header``, after duplicate-name suffixes),
    also when only some columns were profiled; each one gives a check with
    ``value`` 1 when present and 0 when missing (``limit`` is 1). A
    per-column check on a column that exists but was not profiled raises
    ``ValueError``.

    The missing percentage is computed exactly from the counts, not from the
    one-decimal ``missing_pct`` shown in the report, so rounding can never
    hide a value just above the limit.
    """
    results: list[CheckResult] = []
    column_limits = dict(column_max_missing or {})
    for col in report.columns:
        limit = column_limits.get(col.name, max_missing)
        if limit is None:
            continue
        pct = 100.0 * col.missing / report.rows if report.rows else 0.0
        results.append(
            CheckResult(
                check=CHECK_MAX_MISSING,
                column=col.name,
                limit=limit,
                value=round(pct, 4),
                passed=pct <= limit,
            )
        )
    if min_rows is not None:
        if isinstance(min_rows, bool) or not isinstance(min_rows, int) or min_rows < 1:
            raise ValueError(f"min_rows must be a whole number of at least 1, not {min_rows!r}")
        results.append(
            CheckResult(
                check=CHECK_MIN_ROWS,
                column=None,
                limit=min_rows,
                value=report.rows,
                passed=report.rows >= min_rows,
            )
        )
    if max_duplicates is not None:
        results.append(
            CheckResult(
                check=CHECK_MAX_DUPLICATES,
                column=None,
                limit=max_duplicates,
                value=report.duplicate_rows,
                passed=report.duplicate_rows <= max_duplicates,
            )
        )
    # Required columns are looked up in the whole header, also when only some
    # columns were profiled (``Report.selected_columns``).
    header = list(report.header) or [col.name for col in report.columns]
    present = set(header)
    listed = ", ".join(header[:_MAX_LISTED]) + (", ..." if len(header) > _MAX_LISTED else "")
    by_name = {col.name: col for col in report.columns}
    unique = list(dict.fromkeys(unique_columns))
    gated = [*(column_max_missing or {}), *(column_types or {}), *(column_max_affixes or {})]
    max_ages = dict(column_max_ages or {})
    domains = {name: allowed_list(values) for name, values in (allowed_values or {}).items()}
    formats = dict(patterns or {})
    for pattern in formats.values():
        compile_pattern(pattern)  # ValueError when empty or invalid
    schemes = {name: check_scheme(scheme) for name, scheme in (check_digits or {}).items()}
    presences = {name: required_list(values) for name, values in (required_values or {}).items()}
    gated += [*(column_ranges or {}), *unique, *max_ages, *domains, *formats, *schemes]
    gated += presences
    max_aheads = dict(column_max_aheads or {})
    gated += max_aheads
    consistent = list(dict.fromkeys(consistent_values))
    exact = list(dict.fromkeys(forbid_scientific))
    garbled = list(dict.fromkeys(forbid_mojibake))
    dated = list(dict.fromkeys(forbid_date_serial))
    injectable = list(dict.fromkeys(forbid_formula))
    padded = list(dict.fromkeys(forbid_untrimmed))
    widths = {name: code_width(width) for name, width in (forbid_lost_zeros or {}).items()}
    limits = {name: check_places(places) for name, places in (max_decimals or {}).items()}
    gated += [*consistent, *exact, *garbled, *dated, *injectable, *padded, *widths, *limits]
    unprofiled = [name for name in gated if name in present]
    unprofiled = [name for name in unprofiled if name not in by_name]
    if unprofiled:
        raise ValueError(
            f"column '{unprofiled[0]}' has a per-column check but was not selected for profiling"
        )
    required_types = dict(column_types or {})
    for name, expected in required_types.items():
        column = by_name.get(name)
        if column is None:
            continue  # reported below as a missing required column
        ok = column.distinct == 0 or column.type in _SATISFIES[expected]
        detail = ""
        hint = column.type_hint
        if not ok and hint is not None and hint.type in _SATISFIES[expected]:
            noun = "value does" if hint.nonconforming == 1 else "values do"
            examples = ", ".join(f'"{v}"' for v in hint.examples)
            detail = f"{hint.nonconforming} {noun} not fit: {examples}"
        results.append(
            CheckResult(
                check=CHECK_COLUMN_TYPE,
                column=name,
                limit=1,
                value=1 if ok else 0,
                passed=ok,
                detail=detail,
                expected=expected,
                actual=column.type,
            )
        )
    affix_limits = dict(column_max_affixes or {})
    if affix_limits and not report.number_affixes:
        raise ValueError("max_affixes checks need a report built with number affixes")
    for name, max_affixes in affix_limits.items():
        column = by_name.get(name)
        if column is None:
            continue  # reported below as a missing required column
        results.append(
            CheckResult(
                check=CHECK_MAX_AFFIXES,
                column=name,
                limit=max_affixes,
                value=len(column.affixes),
                passed=len(column.affixes) <= max_affixes,
                found=column.affixes,
            )
        )
    ranges = dict(column_ranges or {})
    for name, bounds in ranges.items():
        problem = range_bounds_problem(*bounds)
        if problem:
            raise ValueError(f"invalid range for column {name!r}: {problem}")
        column = by_name.get(name)
        if column is None:
            continue  # reported below as a missing required column
        results.append(_range_check(name, column, bounds))
    for name in unique:
        column = by_name.get(name)
        if column is None:
            continue  # reported below as a missing required column
        results.append(_unique_check(name, column, report.rows))
    if max_ages:
        if now is None or now.tzinfo is None:
            raise ValueError("max_age checks need now, an aware datetime (with a UTC offset)")
        for name, max_age in max_ages.items():
            if isinstance(max_age, bool) or not isinstance(max_age, int) or max_age <= 0:
                raise ValueError(f"max age for column {name!r} must be a positive whole number")
            column = by_name.get(name)
            if column is None:
                continue  # reported below as a missing required column
            results.append(_max_age_check(name, column, max_age, now, utc_offset))
    if max_aheads:
        if now is None or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("max_ahead checks need now, an aware datetime (with a UTC offset)")
        for name, max_ahead in max_aheads.items():
            if isinstance(max_ahead, bool) or not isinstance(max_ahead, int) or max_ahead < 0:
                raise ValueError(
                    f"max ahead for column {name!r} must be a whole number of seconds, 0 or more"
                )
            column = by_name.get(name)
            if column is None:
                continue  # reported below as a missing required column
            results.append(_max_ahead_check(name, column, max_ahead, now, utc_offset))
    measured_domains = {domain.column: domain for domain in report.domains}
    for name, allowed in domains.items():
        if name not in by_name:
            continue  # reported below as a missing required column
        domain = measured_domains.get(name)
        if domain is None or domain.allowed != allowed:
            raise ValueError(
                f"column {name!r} has an allowed_values check but the report was not "
                "profiled with the same list"
            )
        results.append(_allowed_values_check(domain))
    measured_patterns = {profile.column: profile for profile in report.patterns}
    for name, pattern in formats.items():
        if name not in by_name:
            continue  # reported below as a missing required column
        profile = measured_patterns.get(name)
        if profile is None or profile.pattern != pattern:
            raise ValueError(
                f"column {name!r} has a pattern check but the report was not "
                "profiled with the same pattern"
            )
        results.append(_pattern_check(profile))
    measured_schemes = {profile.column: profile for profile in report.check_digits}
    for name, scheme in schemes.items():
        if name not in by_name:
            continue  # reported below as a missing required column
        digits = measured_schemes.get(name)
        if digits is None or digits.scheme != scheme:
            raise ValueError(
                f"column {name!r} has a check_digit check but the report was not "
                "profiled with the same scheme"
            )
        results.append(_check_digit_check(digits))
    measured_presences = {presence.column: presence for presence in report.presences}
    for name, required in presences.items():
        if name not in by_name:
            continue  # reported below as a missing required column
        presence = measured_presences.get(name)
        if presence is None or presence.required != required:
            raise ValueError(
                f"column {name!r} has a required_values check but the report was not "
                "profiled with the same list"
            )
        results.append(_required_values_check(presence))
    measured_variants = {variant.column: variant for variant in report.variants}
    for name in consistent:
        if name not in by_name:
            continue  # reported below as a missing required column
        variant = measured_variants.get(name)
        if variant is None:
            raise ValueError(
                f"column {name!r} has a consistent_values check but the report was not "
                "profiled with it"
            )
        results.append(_consistent_values_check(variant))
    measured_scientific = {profile.column: profile for profile in report.scientific}
    for name in exact:
        if name not in by_name:
            continue  # reported below as a missing required column
        scientific = measured_scientific.get(name)
        if scientific is None:
            raise ValueError(
                f"column {name!r} has a scientific_notation check but the report was not "
                "profiled with it"
            )
        results.append(_scientific_check(scientific))
    measured_mojibake = {profile.column: profile for profile in report.mojibake}
    for name in garbled:
        if name not in by_name:
            continue  # reported below as a missing required column
        mojibake = measured_mojibake.get(name)
        if mojibake is None:
            raise ValueError(
                f"column {name!r} has a mojibake check but the report was not profiled with it"
            )
        results.append(_mojibake_check(mojibake))
    measured_serials = {profile.column: profile for profile in report.date_serials}
    for name in dated:
        if name not in by_name:
            continue  # reported below as a missing required column
        serials = measured_serials.get(name)
        if serials is None:
            raise ValueError(
                f"column {name!r} has a date serial check but the report was not profiled with it"
            )
        results.append(_date_serial_check(serials))
    measured_formulas = {profile.column: profile for profile in report.formulas}
    for name in injectable:
        if name not in by_name:
            continue  # reported below as a missing required column
        formulas = measured_formulas.get(name)
        if formulas is None:
            raise ValueError(
                f"column {name!r} has a formula check but the report was not profiled with it"
            )
        results.append(_formula_check(formulas))
    measured_untrimmed = {profile.column: profile for profile in report.untrimmed_values}
    for name in padded:
        if name not in by_name:
            continue  # reported below as a missing required column
        untrimmed = measured_untrimmed.get(name)
        if untrimmed is None:
            raise ValueError(
                f"column {name!r} has an untrimmed check but the report was not profiled with it"
            )
        results.append(_untrimmed_check(untrimmed))
    measured_widths = {profile.column: profile for profile in report.lost_zeros}
    for name, width in widths.items():
        if name not in by_name:
            continue  # reported below as a missing required column
        zeros = measured_widths.get(name)
        if zeros is None or zeros.width != width:
            raise ValueError(
                f"column {name!r} has a lost_zeros check but the report was not "
                "profiled with the same width"
            )
        results.append(_lost_zeros_check(zeros))
    measured_places = {profile.column: profile for profile in report.decimals}
    for name, places in limits.items():
        if name not in by_name:
            continue  # reported below as a missing required column
        decimals = measured_places.get(name)
        if decimals is None or decimals.places != places:
            raise ValueError(
                f"column {name!r} has a max_decimals check but the report was not "
                "profiled with the same limit"
            )
        results.append(_max_decimals_check(decimals))
    keys = list(dict.fromkeys(key_columns(key) for key in unique_keys))
    measured = {key.columns: key for key in report.keys}
    for columns in keys:
        if not present.issuperset(columns):
            continue  # the unknown names are reported below as missing required columns
        key = measured.get(columns)
        if key is None:
            names = ", ".join(columns)
            raise ValueError(f"key ({names}) has a unique_key check but was not profiled")
        results.append(_unique_key_check(key))
    orders = list(dict.fromkeys(column_order(*order) for order in column_orders))
    measured_orders = {(o.left, o.operator, o.right): o for o in report.orders}
    for order in orders:
        left, operator, right = order
        if left not in present or right not in present:
            continue  # the unknown names are reported below as missing required columns
        measured_order = measured_orders.get(order)
        if measured_order is None:
            raise ValueError(
                f"columns {left!r} {operator} {right!r} have a column_order check but "
                "were not profiled with it"
            )
        results.append(_column_order_check(measured_order))
    conditions = list(dict.fromkeys(conditional_requirement(*rule) for rule in required_when))
    measured_conditions = {(c.column, c.when, c.values): c for c in report.conditionals}
    for condition in conditions:
        target, when, _ = condition
        if target not in present or when not in present:
            continue  # the unknown names are reported below as missing required columns
        measured_condition = measured_conditions.get(condition)
        if measured_condition is None:
            raise ValueError(
                f"column {target!r} has a required_when check on {when!r} but the report "
                "was not profiled with it"
            )
        results.append(_required_when_check(measured_condition))
    sums = list(dict.fromkeys(column_sum(*spec) for spec in column_sums))
    measured_sums = {(m.total, m.add, m.subtract): m for m in report.sums}
    for spec in sums:
        total, add, subtract = spec
        if not present.issuperset((total, *add, *subtract)):
            continue  # the unknown names are reported below as missing required columns
        measured_sum = measured_sums.get(spec)
        if measured_sum is None:
            raise ValueError(
                f"column {total!r} has a column_sum check but the report was not profiled with it"
            )
        results.append(_column_sum_check(measured_sum))
    key_names = [name for columns in keys for name in columns]
    order_names = [name for left, _, right in orders for name in (left, right)]
    condition_names = [name for target, when, _ in conditions for name in (target, when)]
    sum_names = [name for total, add, subtract in sums for name in (total, *add, *subtract)]
    unknown_limited = (
        name
        for name in [
            *column_limits,
            *required_types,
            *affix_limits,
            *ranges,
            *unique,
            *key_names,
            *order_names,
            *condition_names,
            *sum_names,
            *max_ages,
            *max_aheads,
            *domains,
            *formats,
            *schemes,
            *presences,
            *consistent,
            *exact,
            *garbled,
            *dated,
            *injectable,
            *padded,
            *widths,
            *limits,
        ]
        if name not in present
    )
    for name in dict.fromkeys([*required_columns, *unknown_limited]):
        found = name in present
        near = [] if found else [h for h in header if h.strip() == name.strip()]
        results.append(
            CheckResult(
                check=CHECK_REQUIRED_COLUMN,
                column=name,
                limit=1,
                value=1 if found else 0,
                passed=found,
                detail="" if found else listed,
                hint=near[0] if near else "",
            )
        )
    return results
