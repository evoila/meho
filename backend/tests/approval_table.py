# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The approval table: one row for each built-in typed operation.

``tests/snapshots/approval_table.json`` lists, for every operation that the
typed connectors of this repository register: the operation id, the
connector id, the op class, the risk level (``safety_level``), whether the
call needs approval, and why no grant can cover it (the kind, or ``null``).
Each row also shows ten facts the operation declares in its code:
``effect``, ``deletes``, ``credential``, ``changes_rights``,
``caller_address``, ``hard_to_undo``, ``cannot_be_undone``,
``runs_caller_code``, ``turns_off_safeguard`` and ``interrupts_service``.
They come only from declared sources: the stored columns, the parameter
schema, and the op class. The nine attributes are read through
``facts_of`` (``meho_backplane.operations.attribute_rules``); only
``hard_to_undo`` is read from its column here.
``tests/test_approval_table_snapshot.py`` fails when the code and the file
differ. The CI job "Secret hiding compared with the base branch" also judges
the file against the base branch (``scripts/ci/approval_table_judge.py``).

Write the file again, from ``backend/``::

    MEHO_WRITE_APPROVAL_TABLE=1 uv run pytest -o tmp_path_retention_policy=failed \\
        tests/test_approval_table_snapshot.py

The table is the built-in default only: no install override (the test
removes ``SERVICE_GRANT_DELETE_SHAPED_PATTERNS``), no tenant policy row, no
operation made from an API file at run time. The test turns
``POLICY_CLASSIFICATION`` on, so the policy operations are in it.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.broadcast.events import resolve_op_class
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.attribute_rules import facts_of
from meho_backplane.operations.service_grants import never_covered_reason
from meho_backplane.operations.typed_register import run_typed_op_registrars
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings

WRITE_ENV = "MEHO_WRITE_APPROVAL_TABLE"
WRITE_COMMAND = (
    f"{WRITE_ENV}=1 uv run pytest -o tmp_path_retention_policy=failed "
    "tests/test_approval_table_snapshot.py"
)

Row = dict[str, Any]


def use_built_in_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings of the table: the built-in defaults, with every operation registered.

    A local ``SERVICE_GRANT_DELETE_SHAPED_PATTERNS`` would change which rows
    no grant can cover, so it is removed. The policy operations register
    only while ``POLICY_CLASSIFICATION`` is on, so it is on.
    """
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("SERVICE_GRANT_DELETE_SHAPED_PATTERNS", raising=False)
    monkeypatch.setenv("POLICY_CLASSIFICATION", "true")
    get_settings.cache_clear()


async def register_all_descriptors() -> list[EndpointDescriptor]:
    """Register every typed operation in the test database and read the rows back."""
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await run_typed_op_registrars(embedding_service=embedding)
    async with get_sessionmaker()() as session:
        rows = list((await session.execute(select(EndpointDescriptor))).scalars())
        session.expunge_all()
    return rows


def build_rows(descriptors: list[EndpointDescriptor]) -> list[Row]:
    """One row for each built-in descriptor, sorted by operation id, then connector id."""
    rows: list[Row] = []
    for descriptor in descriptors:
        if descriptor.tenant_id is not None:
            continue
        never = never_covered_reason(descriptor)
        op_class = resolve_op_class(descriptor.op_id, descriptor.op_class)
        rows.append(
            {
                "op_id": descriptor.op_id,
                "connector_id": connector_id_of(descriptor),
                "class": op_class,
                "risk_level": descriptor.safety_level,
                "needs_approval": bool(descriptor.requires_approval),
                "never_covered": never[0] if never else None,
                "hard_to_undo": descriptor.hard_to_undo,
                **asdict(facts_of(descriptor)),
            }
        )
    return sorted(rows, key=lambda row: (row["op_id"], row["connector_id"]))


def render(rows: list[Row]) -> str:
    """The file text: a JSON list with one row on each line, so a diff shows one row."""
    lines = [json.dumps(row, sort_keys=True) for row in rows]
    return "[\n" + ",\n".join(f"  {line}" for line in lines) + "\n]\n"


def _key(row: Row) -> tuple[str, str]:
    return row["connector_id"], row["op_id"]


def describe_difference(expected: list[Row], actual: list[Row]) -> list[str]:
    """Plain lines that name the rows that were added, removed or changed.

    A changed row names each changed value, and each key that is new or gone.
    """
    before = {_key(row): row for row in expected}
    after = {_key(row): row for row in actual}
    lines = [f"new row: {key[1]} ({key[0]})" for key in sorted(after.keys() - before.keys())]
    lines += [f"removed row: {key[1]} ({key[0]})" for key in sorted(before.keys() - after.keys())]
    for key in sorted(before.keys() & after.keys()):
        old, new = before[key], after[key]
        changes = [f"new key {field} = {new[field]!r}" for field in new if field not in old]
        changes += [f"key {field} gone (was {old[field]!r})" for field in old if field not in new]
        changes += [
            f"{field} {old[field]!r} -> {new[field]!r}"
            for field in old
            if field in new and old[field] != new[field]
        ]
        if changes:
            lines.append(f"changed row: {key[1]} ({key[0]}): " + ", ".join(changes))
    return lines
