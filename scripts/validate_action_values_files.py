"""Validate the GitHub Action's allowed-values-files input and copy what was checked (#339).

The input holds one ``NAME=FILE`` per line, split at the last ``=`` like
``--allowed-values-file``. Each ``FILE`` gets the checks of the ``path``,
``baseline`` and ``options-file`` inputs (``validate_action_read_path.py``:
relative, inside ``GITHUB_WORKSPACE``, a regular file that is not hard-linked,
no control characters), because the CLI would read any file it can open and
the first values of the file reach the report and the job summary.

Each file is read and parsed with the CLI's own reader
(``csv_quality_report.valuesfile``), and the values that were checked are
written, one per line, to a numbered folder of ``COPY_DIR`` under the file's
own name. The Action passes those copies to the CLI, so a file cannot change
between the check and the run. ``LIST`` receives one ``NAME=COPY`` per line,
the arguments of ``--allowed-values-file``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# The Action runs this file as a script, from the Action's checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from csv_quality_report.optionsfile import _is_control  # noqa: E402
from csv_quality_report.valuesfile import read_values_file  # noqa: E402
from scripts.validate_action_read_path import validate_read_path  # noqa: E402

LABEL = "allowed-values-files"


def validate_values_files(raw: str, workspace: str, copy_dir: str) -> list[str]:
    """Check every ``NAME=FILE`` line of ``raw`` and copy the values of each file.

    Relative files are read from the current directory, the workspace, as the
    CLI reads them. Returns the ``NAME=COPY`` arguments for
    ``--allowed-values-file``, in the order of the lines. Raises ``ValueError``
    with the line of the first problem; nothing is copied for a line after it.
    """
    specs: list[str] = []
    for number, line in enumerate(raw.split("\n"), start=1):
        line = line.removesuffix("\r")
        if not line.strip():
            continue
        where = f"{LABEL} line {number}"
        bad = next((char for char in line if _is_control(char)), None)
        if bad is not None:
            raise ValueError(f"{where}: control character U+{ord(bad):04X}")
        name, _, path = line.rpartition("=")
        name, path = name.strip(), path.strip()
        if not name or not path:
            raise ValueError(
                f"{where}: {line!r}: use NAME=FILE, "
                "such as 'Código producto=maestros/productos.txt'"
            )
        try:
            validate_read_path(path, workspace, LABEL)
            values = read_values_file(path)
        except ValueError as exc:  # also ValuesFileError, the file's own problems
            raise ValueError(f"{where}: {exc}") from None
        # The CLI splits NAME=FILE at the last '=', so the copy's path must not hold one.
        if "=" in copy_dir:
            raise ValueError(f"{where}: the copy folder {copy_dir!r} contains '='")
        copy = Path(copy_dir) / str(len(specs) + 1) / Path(path).name
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_text("".join(value + "\n" for value in values), encoding="utf-8", newline="")
        specs.append(f"{name}={copy}")
    return specs


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: validate_action_values_files.py WORKSPACE COPY_DIR LIST", file=sys.stderr)
        return 2
    workspace, copy_dir, listing = sys.argv[1:]
    try:
        specs = validate_values_files(
            os.environ.get("INPUT_ALLOWED_VALUES_FILES", ""), workspace, copy_dir
        )
        Path(listing).write_text("".join(spec + "\n" for spec in specs), encoding="utf-8")
    except (ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
