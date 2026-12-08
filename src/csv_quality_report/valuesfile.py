"""Read a list of allowed values from a text file (``--allowed-values-file``, #336).

The most common check on a logistics or commerce export is referential: every
code in it must exist in a master (the SKUs of the product master, the
customer codes, the warehouse ids). ``--allowed-values`` performs that check,
but a master of thousands of codes cannot be written inline, and a code with
a comma cannot be written at all. A values file holds the list instead:

- one value per line; each line is stripped of surrounding whitespace, as the
  report strips cells, and blank lines are ignored;
- there are no comments, since codes may start with ``#``; a comma is part of
  the value;
- UTF-8, with or without a BOM; ``\\r\\n`` line endings are accepted;
- a value repeated on several lines counts once.

Every problem is a :class:`ValuesFileError` (a ``ValueError``) whose message
names the file and, when it has one, the line.
"""

from __future__ import annotations

from .optionsfile import _BOM, _is_control

#: Larger files are refused: about a million codes of 15 characters. The
#: values are kept in memory as a set, so the limit also bounds that set.
MAX_VALUES_FILE_BYTES = 16 * 1024 * 1024


class ValuesFileError(ValueError):
    """A values file that cannot be read or has no valid list."""


def parse_values_bytes(data: bytes, path: str) -> tuple[str, ...]:
    """The distinct values in a values file's content, in order of first line.

    ``path`` only names the file in messages. Raises :class:`ValuesFileError`
    for invalid UTF-8, a control character and a file without values.
    """
    where = f"--allowed-values-file '{path}'"
    data = data.removeprefix(_BOM)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        bad_line = data.count(b"\n", 0, exc.start) + 1
        raise ValuesFileError(
            f"{where}: line {bad_line}: not valid UTF-8 (byte 0x{data[exc.start]:02X}); "
            "save the file as UTF-8"
        ) from None
    values: dict[str, None] = {}
    for number, line in enumerate(text.split("\n"), start=1):
        line = line.removesuffix("\r")
        bad = next((char for char in line if _is_control(char)), None)
        if bad is not None:
            raise ValuesFileError(
                f"{where}: line {number}: control character U+{ord(bad):04X} "
                "(write one value per line)"
            )
        value = line.strip()
        if value:
            values[value] = None
    if not values:
        raise ValuesFileError(f"{where}: no values (write one allowed value per line)")
    return tuple(values)


def read_values_file(path: str) -> tuple[str, ...]:
    """The distinct allowed values in the file at ``path``, in order of first line.

    Pass them to ``profile_file(..., allowed_values={NAME: values})`` and
    ``evaluate(..., allowed_values=...)``. Raises :class:`ValuesFileError` for
    ``-`` (standard input is the CSV), a file that cannot be read, a file over
    :data:`MAX_VALUES_FILE_BYTES` and the problems of :func:`parse_values_bytes`.
    """
    where = f"--allowed-values-file '{path}'"
    if path == "-":
        raise ValuesFileError(
            f"{where}: standard input is reserved for the CSV; write the values to a file"
        )
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_VALUES_FILE_BYTES + 1)
    except OSError as exc:
        raise ValuesFileError(f"{where}: cannot read it: {exc.strerror or exc}") from None
    if len(data) > MAX_VALUES_FILE_BYTES:
        raise ValuesFileError(f"{where}: larger than 16 MiB")
    return parse_values_bytes(data, path)
