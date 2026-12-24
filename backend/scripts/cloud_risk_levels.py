# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Render the reference page with the risk level of every Azure and Entra ID operation.

``backend/scripts/generate_reference_docs.py`` writes the page. Two sources:

* the operation tables of the two connectors, for the operations and groups;
* ``backend/tests/snapshots/approval_table.json``, for the level in force and
  for what happens to a call. ``tests/cross/test_approval_table_snapshot.py``
  keeps that file equal to the code, so this module has no level rule of its
  own that could go wrong.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from meho_backplane.connectors._shared.typed_ops import TypedOpSpec
from meho_backplane.connectors.azure.connector import AzureConnector
from meho_backplane.connectors.azure.typed_ops import AZURE_TYPED_OPS
from meho_backplane.connectors.entra.connector import EntraConnector
from meho_backplane.connectors.entra.typed_ops import ENTRA_TYPED_OPS

#: Where the rendered page lands, relative to the repo root.
CLOUD_RISK_RELPATH = "docs-site/reference/azure-risk-levels.md"

APPROVAL_TABLE_RELPATH = "backend/tests/snapshots/approval_table.json"

#: What the page says for the answer to a person in the web console, a
#: personal agent and a service agent, in this order.
_NEEDS_APPROVAL = {
    ("run", "run", "run"): "no",
    ("run", "wait", "wait"): "yes, except in the web console",
    ("wait", "wait", "wait"): "yes",
}


def needs_approval(row: Mapping[str, Any]) -> str:
    """The "Needs approval" cell of one row of the approval table.

    Raises:
        ValueError: the row has an answer this page has no words for.
    """
    answer = row["answer"]
    key = (answer["person"], answer["personal_agent"], answer["service_agent"])
    if key not in _NEEDS_APPROVAL:
        raise ValueError(f"{row['op_id']}: no words for the answer {key}")
    text = _NEEDS_APPROVAL[key]
    level = row["level_in_force"]
    if level["every_call_waits"] or row["never_covered"] or level["normal"] == "destructive":
        return f"{text}, on every call"
    return text


def join_rows(
    connector_id: str, ops: Iterable[TypedOpSpec], table: Iterable[Mapping[str, Any]]
) -> list[tuple[str, Mapping[str, Any]]]:
    """``(group, approval table row)`` of each operation, sorted by group and name.

    Raises:
        ValueError: the connector and the approval table do not name the same operations.
    """
    rows = {row["op_id"]: row for row in table if row["connector_id"] == connector_id}
    groups = {op.op_id: op.group_key or "" for op in ops}
    if rows.keys() != groups.keys():
        different = sorted(rows.keys() ^ groups.keys())
        raise ValueError(f"{connector_id}: the approval table is stale for {different}")
    return sorted(
        ((groups[op_id], row) for op_id, row in rows.items()),
        key=lambda item: (item[0], item[1]["op_id"]),
    )


def _table(rows: Iterable[tuple[str, Mapping[str, Any]]]) -> list[str]:
    lines = [
        "| Group | Operation | Risk level | Needs approval |",
        "| --- | --- | --- | --- |",
    ]
    for group, row in rows:
        level = row["level_in_force"]["normal"]
        lines.append(f"| `{group}` | `{row['op_id']}` | `{level}` | {needs_approval(row)} |")
    return lines


def _change_table(rows: Iterable[tuple[str, Mapping[str, Any]]]) -> list[str]:
    lines = [
        "| Operation | Risk level | On a high-risk target | Needs approval |",
        "| --- | --- | --- | --- |",
    ]
    for _group, row in rows:
        level = row["level_in_force"]
        lines.append(
            f"| `{row['op_id']}` | `{level['normal']}` | `{level['high_risk']}` "
            f"| {needs_approval(row)} |"
        )
    return lines


def render_cloud_risk_levels(repo_root: Path) -> str:
    """Render the page from the operation tables and the approval table."""
    table = json.loads((repo_root / APPROVAL_TABLE_RELPATH).read_text(encoding="utf-8"))
    azure_id = f"{AzureConnector.impl_id}-{AzureConnector.version}"
    entra_id = f"{EntraConnector.impl_id}-{EntraConnector.version}"
    azure = join_rows(azure_id, AZURE_TYPED_OPS, table)
    entra = join_rows(entra_id, ENTRA_TYPED_OPS, table)
    changes = [item for item in [*azure, *entra] if item[1]["effect"] != "read"]
    total = len(azure) + len(entra)
    lines = [
        "<!--",
        "  GENERATED FILE — do not edit by hand.",
        "  Regenerate from backend/ with: uv run python scripts/generate_reference_docs.py",
        "  The freshness gate in backend/tests/cross/test_reference_docs_drift.py fails CI "
        "when this page and the code disagree.",
        "-->",
        "",
        "# Azure and Entra ID risk levels",
        "",
        f"MEHO has {total} operations for the Microsoft cloud: {len(azure)} for Azure "
        f"(`{azure_id}`) and {len(entra)} for Entra ID (`{entra_id}`). "
        f"{total - len(changes)} of them only read. The other {len(changes)} change something.",
        "",
        "## How to read the tables",
        "",
        "**Risk level** is the level of a call on a normal target. **Needs approval** "
        "is what MEHO's default policy does with a call of someone who may use the "
        "operation:",
        "",
        "- **no**: the call runs at once.",
        "- **yes, except in the web console**: a person signed in to the web console runs "
        "it at once. A call with a token and a call by an agent wait for approval.",
        "- **yes**: the call waits for approval, also in the web console.",
        "- **yes, on every call**: a person approves each call. Nothing that is set up "
        "in advance lets it run without that.",
        "",
        "Except for **yes, on every call**, a person can allow calls in advance: a "
        "standing grant or a run approval for a service login, or agent rules in the "
        "policy file. An admin can also raise a level, so your install can be stricter "
        "than this page. See [Approvals](../can-do/approvals.md).",
        "",
        "## Operations that change something",
        "",
        "On a target that is [marked as high risk]"
        "(../guides/targets-and-secrets.md#mark-a-target-as-high-risk), a change of rights "
        "and a new credential are `destructive`, so a person approves each call.",
        "",
        *_change_table(changes),
        "",
        "## All Azure operations",
        "",
        *_table(azure),
        "",
        "## All Entra ID operations",
        "",
        *_table(entra),
    ]
    return "\n".join(lines) + "\n"
