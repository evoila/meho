#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Write the page "plan against build" of a release.

The page says whether the build decides calls as the policy plan says. It
holds the tables of the plan, the count of cell tests per way in and front,
every cell that differs, and the risk levels of the built-in operations.

The script reads files only. It asks no install and no network:

* ``backend/tests/policy_plan/plan_tables.yaml``, the plan's tables;
* ``backend/tests/snapshots/approval_table.json``, one row per operation;
* the JUnit files of the CI job ``python-unit-shard``, from the CI run of the
  release commit. Each shard uploads one as the artifact
  ``python-unit-shard-junit-<shard>``, kept for 14 days. A run for one
  connector, or a run picked by the test map, uploads none.

Both repository files must be the files of ``--commit``. A JUnit file does not
name its commit, so the page links the CI run.

The script never writes a page from part of the results. It stops when a shard
has no file, when a file cannot be read, when a listed cell test file has no
result, and when a test that is no cell test failed: CI stops a shard at its
first failed test, so the cells after it did not run.

Usage, from the root of the repository (docs/RELEASING.md, step 1b)::

    gh run download <run-id> --repo evoila/meho \\
      --pattern 'python-unit-shard-junit-*' --dir <junit-dir>
    uv run --project backend python scripts/release/policy_plan_against_build.py \\
      --version vX.Y.Z --commit <sha> --junit-dir <junit-dir> \\
      --ci-run https://github.com/evoila/meho/actions/runs/<run-id> \\
      --test-install-record "<one plain line>"

Exit codes: 0 = page written, no difference. 3 = page written, it names a
difference, and the release pull request needs the owner's word. Any other
code = no page written (2 = the script says why).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

ROOT = Path(__file__).resolve().parents[2]
PLAN = "backend/tests/policy_plan/plan_tables.yaml"
SNAPSHOT = "backend/tests/snapshots/approval_table.json"
ARTIFACT = "python-unit-shard-junit-"
JUNIT_FILE = "pytest-unit-shard.xml"
#: The number of shards of the CI job ``python-unit-shard`` (``TOTAL`` in ci.yml).
SHARDS = 6

_LEVELS = ("safe", "caution", "dangerous", "destructive")
_CALLERS = ("person", "personal_agent", "service_agent")
_VERSION = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_CI_RUN = re.compile(r"https://github\.com/evoila/meho/actions/runs/\d+")

_CONSOLE = "web console"
_GATE = "policy code, no front"
_UNNAMED = "not in the test name"
_APPROVE = "approve or reject"
_STEPS = "steps and the run after an approval"

#: Every cell test file, with the way in and the front of a test whose name
#: gives none. Add a new cell test file here.
CELL_TESTS: dict[str, tuple[str, str]] = {
    "tests/test_policy_switch_cells.py": ("call", _GATE),
    "tests/test_policy_switch_cells_callers.py": ("another caller of the policy gate", _GATE),
    "tests/test_policy_switch_cells_routes.py": ("several ways in one test", _UNNAMED),
    "tests/test_policy_switch_doors.py": (_UNNAMED, _UNNAMED),
    "tests/test_policy_switch_console_door.py": ("call", _CONSOLE),
    "tests/test_policy_doors_grid.py": (_UNNAMED, _UNNAMED),
    "tests/test_policy_doors_answers.py": (_UNNAMED, _UNNAMED),
    "tests/test_policy_doors_console_rights.py": ("call", _CONSOLE),
    "tests/test_policy_doors_missing_fact.py": (_UNNAMED, _UNNAMED),
    "tests/test_approve_rule_card_level.py": (_APPROVE, _UNNAMED),
    "tests/test_approve_rule_credential_input.py": (_APPROVE, _UNNAMED),
    "tests/test_approve_rule_platform_admin.py": (_APPROVE, _UNNAMED),
    "tests/test_approve_rule_platform_admin_run.py": (_APPROVE, _UNNAMED),
    "tests/test_approve_rule_reject.py": (_APPROVE, _UNNAMED),
    "tests/test_approve_rule_run_approvals.py": (_APPROVE, _UNNAMED),
    "tests/test_approve_rule_table.py": (_APPROVE, _UNNAMED),
    "tests/test_who_may_approve_list.py": (_APPROVE, _UNNAMED),
    "tests/test_run_steps_card_grid.py": (_STEPS, _UNNAMED),
    "tests/test_run_steps_on_the_card.py": (_STEPS, _UNNAMED),
    "tests/test_run_steps_raised_by_target.py": (_STEPS, _UNNAMED),
    "tests/test_level_rose_since_approval.py": (_STEPS, _UNNAMED),
    "tests/test_step_with_no_stored_row.py": (_STEPS, _UNNAMED),
    "tests/test_write_step_card_level.py": (_STEPS, _UNNAMED),
    "tests/test_card_level_is_the_step_gate_level.py": (_STEPS, _UNNAMED),
    "tests/test_hosted_run_two_rules.py": ("hosted agent run", _UNNAMED),
    "tests/test_policy_level.py": ("level in force", _GATE),
    "tests/test_policy_level_step_no_row.py": ("level in force", _GATE),
}

_WAYS = ("call", "preview", "explain")
_FRONTS = {"console": _CONSOLE, "rest": "REST", "mcp": "MCP", "inproc": "inside MEHO"}
_DOOR = re.compile(rf"({'|'.join(_FRONTS)})_({'|'.join(_WAYS)})")

_TABLE_TITLES = {
    "default-policy": "The default policy",
    "who-approves": "Who approves",
    "high-risk": "High-risk targets",
    "imported-level": "The level of an imported operation",
    "imported-no-preview": "An imported operation with no preview",
    "step-no-stored-row": "A declared step with no stored row",
    "missing-attribute": "An operation that leaves out a fact",
    "hosted-run": "A hosted agent run",
}


class PageError(Exception):
    """The page cannot be written."""


@dataclass
class Cells:
    """The results of the cell tests."""

    counts: Counter[tuple[str, str]] = field(default_factory=Counter)
    differences: list[str] = field(default_factory=list)
    stopped_early: bool = False


@dataclass
class Levels:
    """What the snapshot says about the levels in force."""

    normal: Counter[str] = field(default_factory=Counter)
    high_risk: Counter[str] = field(default_factory=Counter)
    held: int = 0
    below: list[str] = field(default_factory=list)


def _code(text: str) -> str:
    """*text* as inline code on one line."""
    return "`" + " ".join(text.replace("`", "'").split()) + "`"


def way_and_front(file: str, name: str) -> tuple[str, str]:
    """The way in and the front of one cell test, from the values in its name."""
    way, front = CELL_TESTS[file]
    values = name.partition("[")[2].rstrip("]")
    door = _DOOR.search(values)
    if door:
        return door[2], _FRONTS[door[1]]
    for value in values.split("-"):
        way = value if value in _WAYS else way
        front = _FRONTS.get(value, front)
    return way, front


def _junit_files(folder: Path) -> list[Path]:
    """The JUnit file of each shard; stops when the set is not exactly all shards."""
    want = {f"{ARTIFACT}{shard}" for shard in range(1, SHARDS + 1)}
    found = {path.name for path in folder.glob(f"{ARTIFACT}*")}
    if found - want:
        raise PageError(
            f"{folder} has {', '.join(sorted(found - want))}, but the script knows {SHARDS} "
            "shards. Set SHARDS in the script to the number of shards of python-unit-shard."
        )
    files = [folder / name / JUNIT_FILE for name in sorted(want)]
    missing = [str(path.relative_to(folder)) for path in files if not path.is_file()]
    if missing:
        raise PageError(
            f"no JUnit file {', '.join(missing)} in {folder}. A CI run for one connector or "
            "picked by the test map uploads none, and CI keeps them for 14 days. Take a full "
            "run of the release commit."
        )
    return files


def read_cells(folder: Path) -> Cells:
    """The results of every cell test, from the JUnit files of all shards."""
    cells = Cells()
    seen: set[str] = set()
    others: list[str] = []
    for path in _junit_files(folder):
        try:
            cases = list(ElementTree.parse(path, forbid_dtd=True).getroot().iter("testcase"))
        except (ElementTree.ParseError, DefusedXmlException, OSError) as exc:
            raise PageError(f"cannot read {path}: {type(exc).__name__}") from exc
        if not cases:
            raise PageError(f"{path} holds no test result")
        for case in cases:
            file, name = case.get("file") or "", case.get("name") or ""
            marks = {child.tag for child in case}
            failed = bool(marks & {"failure", "error"})
            if file not in CELL_TESTS:
                if failed:
                    others.append(_code(f"{file}::{name}"))
                continue
            seen.add(file)
            cells.counts[way_and_front(file, name)] += 1
            # Only the name goes on the page: the text of a failure can hold any value.
            if failed:
                cells.stopped_early = True
                cells.differences.append(f"{_code(f'{file}::{name}')} failed")
            elif "skipped" in marks:
                cells.differences.append(f"{_code(f'{file}::{name}')} was skipped")
    no_result = sorted(CELL_TESTS.keys() - seen)
    if others or no_result:
        parts = ["the CI run did not run every cell test, so there is no page."]
        if others:
            parts.append(f"Other tests failed: {', '.join(others)}.")
        if no_result:
            parts.append(f"No result for: {', '.join(no_result)}.")
        if cells.differences:
            parts.append(f"Cells that differ: {'; '.join(cells.differences)}.")
        raise PageError(" ".join(parts))
    return cells


def _held_at_dangerous(row: dict[str, Any], below: list[str]) -> bool:
    """True for the one level below the table that the policy allows.

    An operation that would be ``destructive`` and has no preview counts as
    ``dangerous``, and every call of it waits (docs/codebase/policy.md, "The
    level in force"). A caller below the operation's role is refused.
    """
    return (
        row["level_by_table"] == "destructive"
        and set(below) == {"dangerous"}
        and row["level_in_force"]["every_call_waits"] is True
        and all(row["answer"][caller] in ("wait", "refuse") for caller in _CALLERS)
    )


def read_levels(path: Path) -> Levels:
    """The levels of the snapshot, and each operation below its level by the rule table."""
    levels = Levels()
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list) or not rows:
            raise PageError(f"{path} holds no operations")
        for row in rows:
            table = _LEVELS.index(row["level_by_table"])
            in_force = [row["level_in_force"]["normal"], row["level_in_force"]["high_risk"]]
            below = [level for level in in_force if _LEVELS.index(level) < table]
            levels.normal[in_force[0]] += 1
            levels.high_risk[in_force[1]] += 1
            if not below:
                continue
            if _held_at_dangerous(row, below):
                levels.held += 1
                continue
            levels.below.append(
                f"{_code(row['op_id'])} ({_code(row['connector_id'])}): the rule table gives "
                f"`{row['level_by_table']}`, in force is `{in_force[0]}`, and `{in_force[1]}` "
                "on a high-risk target"
            )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # ValueError covers bad JSON and a level that is not one of the four.
        raise PageError(f"{path} does not have the expected rows: {type(exc).__name__}") from exc
    return levels


def _plan_writer() -> ModuleType:
    """The backend script that writes the same tables into the docs."""
    path = ROOT / "backend/scripts/write_policy_plan_tables.py"
    spec = importlib.util.spec_from_file_location("write_policy_plan_tables", path)
    if spec is None or spec.loader is None:
        raise PageError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plan_tables(path: Path) -> list[str]:
    """The plan's tables as Markdown lines."""
    try:
        writer = _plan_writer()
        plan = writer.load_plan(path)
        lines: list[str] = []
        for name, block in writer.render_blocks(plan).items():
            lines += [f"### {_TABLE_TITLES.get(name, name)}", "", block, ""]
        lines += ["### The rule table", "", "| Rule | Level | Fits |", "| --- | --- | --- |"]
        for row in plan["rule_table"]:
            level = f"`{row['level']}`" if "level" in row else "none of its own"
            lines.append(f"| `{row['rule']}` | {level} | {row['fits']} |")
    except PageError:
        raise
    except Exception as exc:  # any shape the writer cannot show means no page
        raise PageError(f"cannot read the plan in {path}: {type(exc).__name__}: {exc}") from exc
    return lines


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )


def check_files_of_commit(root: Path, commit: str) -> None:
    """Stop when the plan or the snapshot here is not the one of *commit*."""
    code = _git(root, "diff", "--quiet", commit, "--", PLAN, SNAPSHOT).returncode
    if code == 1:
        raise PageError(f"{PLAN} or {SNAPSHOT} here is not the file of commit {commit}")
    if code != 0:
        raise PageError(f"git cannot compare the files here with commit {commit}. Fetch it first.")


def check_not_released(root: Path, page: Path, version: str) -> None:
    """Stop when *page* exists and *version* is released, or git cannot tell."""
    if not page.exists():
        return
    tags = _git(root, "tag", "--list", "v*")
    names = tags.stdout.split()
    if tags.returncode != 0 or not names:
        raise PageError(f"{page} exists, and this clone has no release tags. Run git fetch --tags.")
    if version in names:
        raise PageError(f"{version} is released. The script does not write over {page}.")


def render(args: argparse.Namespace, cells: Cells, levels: Levels, tables: list[str]) -> str:
    """The page."""
    total = sum(cells.counts.values())
    lines = [f"# Policy plan against build: {args.version}", ""]
    lines += [f"- Commit: `{args.commit}`", f"- CI run: <{args.ci_run}>"]
    lines += [f"- Run on a test install: {args.test_install_record}", ""]
    lines += ["`scripts/release/policy_plan_against_build.py` wrote this page.", ""]

    lines += ["## Differences", ""]
    if cells.differences:
        lines += [f"{len(cells.differences)} of {total} cells differ from the plan:", ""]
        lines += [f"- {text}" for text in cells.differences]
        if cells.stopped_early:
            lines += ["", "CI stops a shard at its first failed test, so more cells can differ."]
    else:
        lines.append(f"Cell tests: no cell differs ({total} tests).")
    lines.append("")
    if levels.below:
        lines += [f"Operations below the level of the rule table: {len(levels.below)}", ""]
        lines += [f"- {text}" for text in levels.below]
    else:
        lines.append(
            "Operations: none is below the level of the rule table, except by the rule named below."
        )
    if cells.differences or levels.below:
        lines += ["", "**This release needs the owner's word in the release pull request.**"]

    lines += ["", "## Cell tests per way in and front", ""]
    lines += ["| Way in | Front | Tests |", "| --- | --- | --- |"]
    lines += [f"| {way} | {front} | {n} |" for (way, front), n in sorted(cells.counts.items())]

    lines += ["", "## Operations per level in force", ""]
    lines += ["| Level | Normal target | High-risk target |", "| --- | --- | --- |"]
    lines += [f"| `{lv}` | {levels.normal[lv]} | {levels.high_risk[lv]} |" for lv in _LEVELS]
    lines += [
        "",
        f"Operations with no preview, held at `dangerous`: {levels.held}. The rule table gives "
        "`destructive` for them. No call of them runs at once: each one waits for a person or is "
        'refused ([policy.md](../../codebase/policy.md), "The level in force").',
    ]
    lines += ["", "## The plan", "", f"From [`plan_tables.yaml`](../../../{PLAN}).", ""]
    return "\n".join([*lines, *tables]) + "\n"


def _matching(pattern: re.Pattern[str], what: str) -> Any:
    def check(value: str) -> str:
        if not pattern.fullmatch(value):
            raise argparse.ArgumentTypeError(f"not {what}")
        return value

    return check


def _plain_line(value: str) -> str:
    if not value.strip() or len(value.splitlines()) != 1:
        raise argparse.ArgumentTypeError("not one plain line of text")
    return value.strip()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "")
        + "\nThe cell test files:\n"
        + "".join(f"  backend/{file}\n" for file in CELL_TESTS),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", required=True, type=_matching(_VERSION, "a version like v1.2.3")
    )
    parser.add_argument(
        "--commit",
        required=True,
        type=_matching(_COMMIT, "a full commit id"),
        help="the full id of the commit that the CI run tested",
    )
    parser.add_argument(
        "--junit-dir",
        required=True,
        type=Path,
        help=f"the folder with {ARTIFACT}1 to {ARTIFACT}{SHARDS}",
    )
    parser.add_argument(
        "--ci-run",
        required=True,
        type=_matching(_CI_RUN, "a link to a CI run of evoila/meho"),
        help="the link to the CI run",
    )
    parser.add_argument(
        "--test-install-record",
        required=True,
        type=_plain_line,
        help="one line with the record of the run on a test install. The page is public: "
        "name no private repository, install or person.",
    )
    return parser


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    args = _parser().parse_args(argv)
    page = root / "docs/releases" / args.version / "policy-plan-against-build.md"
    try:
        check_not_released(root, page, args.version)
        check_files_of_commit(root, args.commit)
        cells = read_cells(args.junit_dir)
        levels = read_levels(root / SNAPSHOT)
        text = render(args, cells, levels, plan_tables(root / PLAN))
    except PageError as exc:
        print(f"no page written: {exc}", file=sys.stderr)
        return 2
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(text, encoding="utf-8")
    print(f"wrote {page.relative_to(root)}")
    if cells.differences or levels.below:
        print("The page names a difference. The release pull request needs the owner's word.")
        return 3
    print("No cell differs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
