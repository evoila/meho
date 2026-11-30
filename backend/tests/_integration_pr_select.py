# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Pick the integration tests that a pull request runs.

The integration shards run all of ``backend/tests/integration/`` in the
merge queue. A pull request runs only what its own diff changed there, in
the job ``python-integration-pr`` of ``.github/workflows/ci.yml``. The
``changes`` job runs this tool on the list of changed files.

Rules:

- No changed file under ``backend/tests/integration/`` (or only ``.md``
  files there): nothing runs.
- A changed shared helper: a file there whose name does not start with
  ``test_`` (``conftest.py``, ``_fixtures/...``, ``_image_tags.py``).
  Every test file can use it, so all four shards run.
- Changed test files (``test_*.py``) that are still in the repo: up to
  ``FILE_LIMIT`` files run in one job. Above the limit, the shards that
  hold them run, with the same split as the merge queue
  (``tests/_unit_shard_split.py`` and
  ``tests/_integration_shard_durations.json``).
- A deleted test file runs nothing.

Output, one ``key=value`` line each, for ``$GITHUB_OUTPUT``:

- ``integration_pr_legs``: a JSON list for the job matrix, ``["files"]``
  or shard numbers such as ``["1", "3"]``. Empty when nothing runs.
- ``integration_pr_files``: the test files of the ``files`` leg, relative
  to ``backend/``, separated by spaces. Empty otherwise.

A path that is not in the plain form (letters, digits, ``_``, ``-``,
``.``, ``/``) gives all four shards, so a strange name can never skip a
test and never reaches a shell command.

CI usage, from the repo root::

    git diff --name-only --no-renames HEAD^1 HEAD \\
        | python3 backend/tests/_integration_pr_select.py

This is CI tooling, not a test (the leading underscore keeps pytest from
collecting it).
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

try:
    from tests._unit_shard_split import load_durations, split
except ImportError:  # run as a script: this folder is first on sys.path
    from _unit_shard_split import load_durations, split  # type: ignore[no-redef]

BACKEND_DIR = Path(__file__).resolve().parents[1]
PREFIX = "backend/tests/integration/"
DURATIONS = BACKEND_DIR / "tests" / "_integration_shard_durations.json"
# The shard count of the python-integration-shard job (its matrix and TOTAL).
SHARDS = 4
# Up to this many changed test files run in one job. About 4 minutes of setup
# (most of it the image pull) plus the time of the files themselves.
FILE_LIMIT = 5
_PLAIN = re.compile(r"[A-Za-z0-9_./-]+")
ALL_SHARDS = [str(n) for n in range(1, SHARDS + 1)]


@dataclass(frozen=True)
class Selection:
    """What the pull request runs: matrix legs and the files of the ``files`` leg."""

    legs: list[str]
    files: list[str]
    reason: str


def all_test_files(backend_dir: Path = BACKEND_DIR) -> list[str]:
    """The integration test files, relative to ``backend/``, as CI finds them."""
    root = backend_dir / "tests" / "integration"
    return sorted(p.relative_to(backend_dir).as_posix() for p in root.rglob("test_*.py"))


def select(
    changed: Iterable[str],
    test_files: list[str],
    durations: dict[str, float],
    limit: int = FILE_LIMIT,
) -> Selection:
    """Return what a pull request with these changed files runs."""
    present = set(test_files)
    picked: set[str] = set()
    for line in changed:
        path = line.strip()
        # git puts a path with a strange byte in double quotes.
        if not path.strip('"').startswith(PREFIX) or path.endswith(".md"):
            continue
        if not _PLAIN.fullmatch(path) or "/../" in path or "/./" in path:
            return Selection(ALL_SHARDS, [], f"a changed path is not in the plain form: {path!r}")
        name = path.rsplit("/", 1)[-1]
        if not (name.startswith("test_") and name.endswith(".py")):
            return Selection(ALL_SHARDS, [], f"shared helper changed: {path}")
        relative = path.removeprefix("backend/")
        if relative in present:
            picked.add(relative)
    if not picked:
        return Selection([], [], "no integration test file changed")
    files = sorted(picked)
    if len(files) <= limit:
        return Selection(["files"], files, f"{len(files)} changed test file(s) run")
    shards = split(test_files, durations, SHARDS)
    legs = [str(i + 1) for i, shard in enumerate(shards) if picked & set(shard)]
    return Selection(
        legs, [], f"{len(files)} changed test files, above the limit of {limit}: their shards run"
    )


def main() -> int:
    selection = select(sys.stdin, all_test_files(), load_durations(DURATIONS))
    print(f"integration tests on this pull request: {selection.reason}", file=sys.stderr)
    legs = json.dumps(selection.legs) if selection.legs else ""
    print(f"integration_pr_legs={legs}")
    print(f"integration_pr_files={' '.join(selection.files)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
