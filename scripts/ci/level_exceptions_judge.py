#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""Judge the members of the level exception lists against the base branch.

  --judge BASE HEAD
      BASE and HEAD are two copies of backend/tests/snapshots/level_exceptions.json.
      Exit 1 when HEAD has a member that BASE does not have.

A member is one operation of one connector on one list:
``(connector_id, op_id, list)``. The lists of
``backend/src/meho_backplane/operations/level_exceptions.py`` only lose
members. So a removed member passes, and an added member fails, also when
another member is removed in the same change.

The judge uses only the standard library. The CI job reads this script from
the base branch, so a pull request cannot weaken the rule that judges it.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

Member = tuple[str, str, str]


def load(path: Path) -> set[Member]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    return {(row["connector_id"], row["op_id"], row["list"]) for row in rows}


def judge(base: Path, head: Path) -> int:
    added = sorted(load(head) - load(base))
    removed = len(load(base) - load(head))
    for connector_id, op_id, name in added:
        print(f"{op_id} ({connector_id}): added to {name}")
    print(f"{len(added)} member(s) added, {removed} removed")
    return 1 if added else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--judge", nargs=2, metavar=("BASE", "HEAD"), type=Path, required=True)
    args = parser.parse_args(argv)
    return judge(*args.judge)


if __name__ == "__main__":
    sys.exit(main())
