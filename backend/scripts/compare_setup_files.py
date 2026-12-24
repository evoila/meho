# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Compare two connector setup files and print each difference.

A person moves an imported connector to another MEHO with a setup file, sets
it up there, and exports it again. This script says whether both installs now
hold the same setup, group by group and operation by operation::

    cd backend && uv run python -m scripts.compare_setup_files first.json second.json

Exit code 0: the same setup. 1: at least one difference, or a file leaves a
part out, so it cannot be compared. 2: a file cannot be read.

The time of a confirmation is not compared: each install has its own.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from meho_backplane.operations.ingest.setup_file_format import (
    ParsedSetupFile,
    SetupFileRefusedError,
    parse_setup_file,
)

#: What a line shows for a field that only the other file has.
_NOT_THERE = "not in the file"


def _shown(value: object) -> str:
    """*value* as one line of plain ASCII, so a text of the file cannot steer the terminal."""
    return json.dumps(value, sort_keys=True)


def _parts(parsed: ParsedSetupFile) -> dict[str, dict[str, str]]:
    """Each part of the file by its name, with the shown value of each field."""
    # ``exclude_unset``: a field the file does not have is not the same as ``null``.
    content: dict[str, Any] = parsed.content.model_dump(mode="json", exclude_unset=True)
    parts: dict[str, dict[str, Any]] = {
        "connector": content["connector"],
        "API files": {"sha256": sorted(file["sha256"] for file in content["api_files"])},
    }
    for group in content["groups"]:
        confirmed = group.pop("confirmed")
        parts[f"group {group.pop('key')}"] = {
            **group,
            "confirmed by": confirmed and confirmed["by"],
        }
    for op in content["operations"]:
        name = f"operation {op.pop('method')} {op.pop('path')}"
        parts[name] = {**op.pop("attributes"), **op}
    for note in content["notes"]:
        parts.setdefault(f"operation {note['method']} {note['path']}", {})[note["note"]] = True
    return {
        name: {field: _shown(value) for field, value in fields.items()}
        for name, fields in parts.items()
    }


def compare(first: ParsedSetupFile, second: ParsedSetupFile) -> list[str]:
    """One line per difference. An empty list means the same setup."""
    lines = [
        f"cannot compare everything: the {which} file leaves out {_shown(left_out)}"
        for which, parsed in (("first", first), ("second", second))
        for left_out in parsed.content.left_out
    ]
    ours, theirs = _parts(first), _parts(second)
    for name in sorted(ours.keys() | theirs.keys()):
        label = _shown(name)[1:-1]
        if name not in theirs:
            lines.append(f"{label}: only in the first file")
            continue
        if name not in ours:
            lines.append(f"{label}: only in the second file")
            continue
        for field in sorted(ours[name].keys() | theirs[name].keys()):
            here = ours[name].get(field, _NOT_THERE)
            there = theirs[name].get(field, _NOT_THERE)
            if here != there:
                lines.append(f"{label}, {field}: first {here}, second {there}")
    return lines


def _read(which: str, path: Path) -> ParsedSetupFile:
    try:
        return parse_setup_file(path.read_text(encoding="utf-8"))
    except OSError as exc:
        why = exc.strerror or "it cannot be opened"
    except UnicodeDecodeError:
        why = "it is not UTF-8 text"
    except SetupFileRefusedError as exc:
        why = str(exc).removesuffix(" Nothing was imported.")
    print(f"The {which} file cannot be compared: {why}", file=sys.stderr)
    raise SystemExit(2)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare two connector setup files.")
    parser.add_argument("first", type=Path, help="the setup file of the first MEHO")
    parser.add_argument("second", type=Path, help="the setup file of the second MEHO")
    args = parser.parse_args(argv)
    lines = compare(_read("first", args.first), _read("second", args.second))
    for line in lines:
        print(line)
    print(f"Differences: {len(lines)}" if lines else "Both files hold the same setup.")
    return 1 if lines else 0


if __name__ == "__main__":
    raise SystemExit(main())
