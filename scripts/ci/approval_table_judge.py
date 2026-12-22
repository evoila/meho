#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""Judge the approval table of a pull request against the base branch (docs/codebase/approvals.md).

  --judge BASE HEAD --approved FILE [--base-approved FILE]
      BASE and HEAD are two copies of backend/tests/snapshots/approval_table.json.
      Exit 1 on a change that the approved file does not list. Only the
      entries that are not in the base's approved file count.

The judge uses only the standard library. The CI job reads this script from
the base branch, so a pull request cannot weaken the rule that judges it.

A row is one operation of one connector. A change is one of:
  lowered_level  the risk level is lower (destructive > dangerous > caution > safe)
  lost_approval  "needs approval" went from true to false
  lost_never     a kind of ``never_covered`` (why no grant covers the call)
                 is in the base row and not in the head row; the order of
                 the kinds does not count (a base row with one kind as a
                 text, or null for none, reads as a list of that kind)
  lost_root_shell
                 the operation ran a command as root on the host, so no run
                 approval covered it (``root_shell`` true), and it does not now
  lost_never_custom_policy
                 the same with the switch CUSTOM_POLICY on (the column
                 ``never_covered_custom_policy``)
  lost_role      a person needed a role to call it (``role_floor``), and now
                 needs a lower role or none
  lost_requester_check
                 the operation checked who may ask for a call
                 (``requester_check``), and does not now
  lowered_level_by_table
                 the level of the rule table (``level_by_table``) is lower
  lowered_level_in_force
                 the level in force (``level_in_force``) is lower, for a
                 normal target (``normal``) or a high-risk one (``high_risk``)
  lost_every_call_waits
                 every call waited for a person (``level_in_force``
                 ``every_call_waits``), and not every call does now
  left_credential  the class was credential_read, credential_write,
                 credential_mint or credential_use, and is now another class
  removed        the base has the row, the head does not
  runs_more      a caller column of ``answer`` went from "wait" or "refuse"
                 to "run", or is new in the head with "run" (a base row with
                 no ``answer`` key does not count; a new column with "wait"
                 or "refuse" passes, like a new row)
  lost_answer    a caller column of the base ``answer`` has no answer in the
                 head (the head row has no ``answer``, or not that column)
  opens_preview  ``agent_preview`` went from false to true for
                 ``preview_typed_writes_off`` or ``preview_typed_writes_on``
  closes_preview ``agent_preview`` went from true to false for
                 ``preview_typed_writes_off`` or ``preview_typed_writes_on``
                 (or the head row dropped ``agent_preview`` or one of its keys)
A new row passes, and so does a change toward more approval or a higher level.
A column that the base row does not have is not compared.

The judge stops on a row it cannot read, in both tables: a key (op id and
connector id) that stands twice, ``needs_approval`` or ``root_shell`` that is
not true or false, a risk level or class that is not a known word, or a
``never_covered`` that is not a list of kinds (an empty text is not a kind).

``answer`` maps each caller column (``person``, ``personal_agent``,
``service_agent``) to "run", "wait" or "refuse". Any other answer stops the
judge, in every row of both tables. ``rule`` maps each caller column to the
id of the rule that gave the answer.

An approved entry names one change (the shape of the file's header):

  - op_id: vault.kv.put
    connector_id: vault-1.x
    change: lowered_level
    reason: one line that says why the change is wanted

A runs_more entry names a rule id instead of an operation. It approves every
runs_more change whose head row names that rule for that caller column:

  - change: runs_more
    rule: model:safe_runs
    reason: one line that says why the change is wanted
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import NamedTuple

LEVELS = {"safe": 0, "caution": 1, "dangerous": 2, "destructive": 3}
# The tenant roles, low to high; no role (``None``) is lowest.
ROLES = {None: 0, "read_only": 1, "operator": 2, "tenant_admin": 3}
CREDENTIAL_CLASSES = {"credential_read", "credential_write", "credential_mint", "credential_use"}
# Every op class (``OP_CLASS_ENUM`` in ``broadcast/history.py``).
CLASSES = CREDENTIAL_CLASSES | {"read", "write", "audit_query", "approval", "checks", "other"}
# The first character of a YAML value that the judge does not read.
_UNSUPPORTED_START = set("|>&*!%@`[]{},?")
# The answers of a caller column that stop short of running the call.
NOT_RUN = {"wait", "refuse"}
ANSWERS = NOT_RUN | {"run"}
# The two switch modes tracked in ``agent_preview``.
PREVIEW_MODES = ("preview_typed_writes_off", "preview_typed_writes_on")
# The plain values that YAML reads as null.
_NULLS = {"~", "null", "Null", "NULL"}


def load(path: Path) -> dict[tuple[str, str], dict]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    table: dict[tuple[str, str], dict] = {}
    for row in rows:
        key = (row["connector_id"], row["op_id"])
        if key in table:
            sys.exit(f"{path.name}: the row {row['op_id']} ({row['connector_id']}) stands twice")
        check_values(row)
        table[key] = row
    return table


def check_values(row: dict) -> None:
    """Stop on a value of *row* that the judge cannot compare."""
    name = f"{row['op_id']} ({row['connector_id']})"
    if not isinstance(row.get("needs_approval"), bool):
        sys.exit(f"needs_approval is not true or false for {name}: {row.get('needs_approval')!r}")
    if "root_shell" in row and not isinstance(row["root_shell"], bool):
        sys.exit(f"root_shell is not true or false for {name}: {row['root_shell']!r}")
    if row.get("class") not in CLASSES:
        sys.exit(f"unknown class {row.get('class')!r} for {name}")
    level(row)
    never_kinds(row)
    answers(row)
    if "agent_preview" in row:
        agent_preview(row)


def never_kinds(row: dict) -> set[str]:
    """The kinds of ``never_covered``; one text, or null for none, reads as a list."""
    value = row.get("never_covered")
    kinds = [] if value is None else [value] if isinstance(value, str) else value
    if not isinstance(kinds, list) or not all(isinstance(k, str) and k for k in kinds):
        sys.exit(f"never_covered is not a list of kinds for {row['op_id']} ({row['connector_id']})")
    return set(kinds)


def agent_preview(row: dict) -> dict[str, bool]:
    """The ``agent_preview`` map of a row; stops when not a map of known modes to bools."""
    value = row.get("agent_preview")
    if not isinstance(value, dict):
        sys.exit(f"agent_preview is not a map for {row['op_id']} ({row['connector_id']}): {value!r}")
    for mode, flag in value.items():
        if mode not in PREVIEW_MODES:
            sys.exit(
                f"unknown agent_preview mode {mode!r} for {row['op_id']} ({row['connector_id']})"
            )
        if not isinstance(flag, bool):
            sys.exit(
                f"agent_preview[{mode!r}] is not a bool for {row['op_id']} "
                f"({row['connector_id']}): {flag!r}"
            )
    return value


def answers(row: dict) -> dict:
    """The ``answer`` map of a row (empty when it has none); stops on an unknown answer."""
    answer = row.get("answer", {})
    if not isinstance(answer, dict):
        sys.exit(f"answer is not a map for {row['op_id']} ({row['connector_id']}): {answer!r}")
    for caller, word in answer.items():
        if not isinstance(word, str) or word not in ANSWERS:
            sys.exit(
                f"unknown answer {word!r} for {caller} of {row['op_id']} ({row['connector_id']})"
            )
    return answer


def level(row: dict, name: object = None) -> int:
    """The rank of *name*; the row's ``risk_level`` when *name* is not given."""
    if name is None:
        name = row["risk_level"]
    if name not in LEVELS:
        sys.exit(f"unknown risk level {name!r} for {row['op_id']} ({row['connector_id']})")
    return LEVELS[name]


def in_force(row: dict) -> dict:
    """The ``level_in_force`` map of a row; stops when it is not a map."""
    value = row.get("level_in_force")
    if not isinstance(value, dict):
        sys.exit(f"level_in_force is not a map for {row['op_id']} ({row['connector_id']})")
    return value


def _lower(old: dict, new: dict, before: object, after: object) -> bool:
    """A level that is gone in the head counts as lower."""
    return after is None or level(new, after) < level(old, before)


def _lost_level(old: dict, new: dict) -> list[str]:
    """The kinds for ``level_by_table`` and ``level_in_force``.

    A column that the base row does not have is not compared. A head row
    without the column counts as lower.
    """
    kinds = []
    if "level_by_table" in old and _lower(
        old, new, old["level_by_table"], new.get("level_by_table")
    ):
        kinds.append("lowered_level_by_table")
    if "level_in_force" in old:
        before = in_force(old)
        after = in_force(new) if "level_in_force" in new else {}
        if any(
            _lower(old, new, before.get(target), after.get(target))
            for target in ("normal", "high_risk")
        ):
            kinds.append("lowered_level_in_force")
        if before.get("every_call_waits") is True and after.get("every_call_waits") is not True:
            kinds.append("lost_every_call_waits")
    return kinds


class Change(NamedTuple):
    op_id: str
    connector_id: str
    kind: str
    caller: str | None = None
    rule: str | None = None

    def __str__(self) -> str:
        text = f"{self.op_id} ({self.connector_id}): {self.kind}"
        if self.kind == "runs_more":
            text += f" for {self.caller} by rule {self.rule}"
        elif self.kind == "lost_answer":
            text += f" for {self.caller}"
        return text


def runs_more(old: dict, new: dict) -> list[tuple[str, str | None]]:
    """The caller columns that run now and did not before, with the rule of each.

    A caller column that the base ``answer`` does not have did not run before.
    """
    if "answer" not in old:
        return []
    old_answer, new_answer = answers(old), answers(new)
    rules = new.get("rule") or {}
    return [
        (caller, rules.get(caller))
        for caller in sorted(new_answer)
        if new_answer[caller] == "run" and old_answer.get(caller) != "run"
    ]


def lost_answers(old: dict, new: dict) -> list[str]:
    """The caller columns that have an answer in the base row and none in the head row."""
    new_answer = answers(new)
    return [caller for caller in sorted(answers(old)) if caller not in new_answer]


def role(row: dict) -> int:
    name = row.get("role_floor")
    if name not in ROLES:
        sys.exit(f"unknown role {name!r} for {row['op_id']} ({row['connector_id']})")
    return ROLES[name]


def _lost_who_may(old: dict, new: dict) -> list[str]:
    """The kinds for the columns of who may call and what a grant covers.

    A column that the base row does not have is not compared.
    """
    kinds = []
    if "never_covered_custom_policy" in old and (
        old["never_covered_custom_policy"] is not None
        and new.get("never_covered_custom_policy") is None
    ):
        kinds.append("lost_never_custom_policy")
    if "role_floor" in old and role(new) < role(old):
        kinds.append("lost_role")
    if old.get("requester_check") is True and new.get("requester_check") is not True:
        kinds.append("lost_requester_check")
    return kinds


def _preview_changes(old: dict, new: dict) -> list[str]:
    """The preview-change kinds (``opens_preview``, ``closes_preview``) for one row.

    A base row without ``agent_preview`` is not compared. A head row that drops
    ``agent_preview`` or any mode key present in base fails closed as
    ``closes_preview``.
    """
    if "agent_preview" not in old:
        return []
    before = agent_preview(old)
    if "agent_preview" not in new:
        return ["closes_preview"]
    after = agent_preview(new)
    opens = False
    closes = False
    for mode in sorted(set(before) | set(after)):
        if mode in before and mode not in after:
            closes = True
        elif before.get(mode) is True and after.get(mode) is not True:
            closes = True
        elif before.get(mode) is not True and after.get(mode) is True:
            opens = True
    kinds: list[str] = []
    if opens:
        kinds.append("opens_preview")
    if closes:
        kinds.append("closes_preview")
    return kinds


def differences(base: dict, head: dict) -> list[Change]:
    """The changes, sorted by row. New rows are not compared."""
    found = [Change(key[1], key[0], "removed") for key in sorted(base.keys() - head.keys())]
    for key in sorted(base.keys() & head.keys()):
        old, new = base[key], head[key]
        kinds = []
        if level(new) < level(old):
            kinds.append("lowered_level")
        if old["needs_approval"] and not new["needs_approval"]:
            kinds.append("lost_approval")
        if never_kinds(old) - never_kinds(new):
            kinds.append("lost_never")
        if old.get("root_shell") is True and new.get("root_shell") is not True:
            kinds.append("lost_root_shell")
        if old["class"] in CREDENTIAL_CLASSES and new["class"] not in CREDENTIAL_CLASSES:
            kinds.append("left_credential")
        kinds += _lost_who_may(old, new)
        kinds += _lost_level(old, new)
        kinds += _preview_changes(old, new)
        found += [Change(key[1], key[0], kind) for kind in kinds]
        found += [
            Change(key[1], key[0], "runs_more", caller, rule)
            for caller, rule in runs_more(old, new)
        ]
        found += [
            Change(key[1], key[0], "lost_answer", caller) for caller in lost_answers(old, new)
        ]
    return found


def approves(entry: dict, change: Change) -> bool:
    if entry.get("change") != change.kind:
        return False
    if change.kind == "runs_more":
        return change.rule is not None and entry.get("rule") == change.rule
    return entry.get("op_id") == change.op_id and entry.get("connector_id") == change.connector_id


def _names(entry: dict) -> tuple:
    """The change an entry names, with its reason; other fields do not count."""
    if entry.get("change") == "runs_more":
        return ("runs_more", entry.get("rule"), entry.get("reason"))
    return (entry.get("change"), entry.get("op_id"), entry.get("connector_id"), entry.get("reason"))


def _value(text: str) -> str | None:
    """A YAML scalar: quoted text, or plain text without a ``#`` comment.

    A comment starts at a ``#`` after a space or a tab. A plain ``~``,
    ``null``, ``Null`` or ``NULL`` is null (``None``); in quotes it is text.
    Any other YAML form
    (a block such as ``|`` or ``>``, an anchor, a tag, a list or a map) stops
    the judge, so the value it reads is always the value YAML reads.
    """
    text = text.strip(" \t")
    if text[:1] == "'":
        value, rest = _single_quoted(text)
    elif text[:1] == '"':
        value, rest = _double_quoted(text)
    else:
        plain = re.split(r"[ \t]#|^#", text, maxsplit=1)[0].rstrip(" \t")
        if plain[:1] and plain[0] in _UNSUPPORTED_START:
            sys.exit(f"approved file: unsupported YAML value {text!r}")
        return None if plain in _NULLS else plain
    rest = rest.lstrip(" \t")
    if rest and not rest.startswith("#"):
        sys.exit(f"approved file: unsupported YAML value {text!r}")
    return value


def _single_quoted(text: str) -> tuple[str, str]:
    """``'It''s here.'`` is ``It's here.``: two apostrophes stand for one."""
    index = 1
    while True:
        end = text.find("'", index)
        if end < 0:
            sys.exit(f"approved file: no closing quote in {text!r}")
        if text[end + 1 : end + 2] != "'":
            return text[1:end].replace("''", "'"), text[end + 1 :]
        index = end + 2


def _double_quoted(text: str) -> tuple[str, str]:
    """The text up to the closing quote that no backslash escapes."""
    index = 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == '"':
            try:
                value = json.loads(text[: index + 1])
            except json.JSONDecodeError:
                sys.exit(f"approved file: unsupported escape in {text!r}")
            return str(value), text[index + 1 :]
        index += 1
    raise SystemExit(f"approved file: no closing quote in {text!r}")


def read_approved(path: Path) -> list[dict]:
    """The approved file: ``approved:`` then a list of entries, in the simple form of the header."""
    entries: list[dict] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line in ("approved:", "approved: []"):
            continue
        if line.startswith("- "):
            entries.append({})
            line = line[2:]
        key, colon, value = line.partition(":")
        if not entries or not colon:
            sys.exit(f"approved file: cannot read the line {raw!r}")
        entries[-1][key.strip()] = _value(value)
    return entries


def judge(
    base_path: Path,
    head_path: Path,
    approved_path: Path,
    base_approved_path: Path | None = None,
) -> int:
    """Only the entries that the pull request adds can approve a change or be stale."""
    old = []
    if base_approved_path is not None and base_approved_path.is_file():
        old = read_approved(base_approved_path)
    old_names = {_names(e) for e in old}
    approved = [e for e in read_approved(approved_path) if _names(e) not in old_names]
    for entry in approved:
        if not (entry.get("reason") or "").strip():
            sys.exit(f"approved entry {entry} has no reason")
        if entry.get("change") == "runs_more" and not (entry.get("rule") or "").strip():
            sys.exit(f"approved entry {entry} has no rule")
    found = differences(load(base_path), load(head_path))
    used = set()
    not_approved = 0
    for change in found:
        match = next((i for i, e in enumerate(approved) if approves(e, change)), None)
        if match is None:
            print(change)
            if any(approves(e, change) for e in old):
                print(
                    "  an entry on the base branch names this change; it approves"
                    " nothing here, so add an entry with a reason that no base entry has"
                )
            not_approved += 1
        else:
            used.add(match)
    stale = [entry for index, entry in enumerate(approved) if index not in used]
    for entry in stale:
        print(f"approved entry matches no change (stale): {entry}")
    print(f"{len(found)} change(s), {not_approved + len(stale)} not approved")
    return 1 if not_approved or stale else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--judge", nargs=2, metavar=("BASE", "HEAD"), required=True)
    parser.add_argument("--approved", required=True)
    parser.add_argument("--base-approved")
    args = parser.parse_args()
    base_approved = Path(args.base_approved) if args.base_approved else None
    return judge(Path(args.judge[0]), Path(args.judge[1]), Path(args.approved), base_approved)


if __name__ == "__main__":
    sys.exit(main())
