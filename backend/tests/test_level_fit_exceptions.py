# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""No built-in operation is below the rule table, except the named lists.

The lists are in :mod:`meho_backplane.operations.level_exceptions`. Each
entry is one operation of one connector. An entry that stays above or at
the table fails here. ``tests/snapshots/level_exceptions.json`` lists every
member; the CI job "Judge the approval table against the base branch" fails
on a member that the base branch does not have
(``scripts/ci/level_exceptions_judge.py``).

Write the file again, from ``backend/``::

    MEHO_WRITE_LEVEL_EXCEPTIONS=1 uv run pytest -o tmp_path_retention_policy=failed \\
        tests/test_level_fit_exceptions.py::test_the_member_file_matches_the_lists
"""

from __future__ import annotations

import os
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane import connector_packages
from meho_backplane.connector_packages import record_installed_connector_packages
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.attribute_rules import LEVELS, facts_of, lowest_level
from meho_backplane.operations.level_exceptions import (
    AS_ON_MAIN,
    MOVES_WITH_SWITCH,
    NO_BLAST_RADIUS_PREVIEW_YET,
    ExceptionKey,
    member_rows,
    render_members,
)
from meho_backplane.operations.level_fit import is_built_in
from meho_backplane.operations.typed_register import (
    clear_typed_op_snapshot,
    register_typed_operation,
)
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors

#: The size of each list when it was made. Lower these numbers when an
#: operation leaves a list; never raise them.
_MOST_AS_ON_MAIN = 180
_MOST_NO_PREVIEW = 110
_MOST_MOVES_WITH_SWITCH = 8

_MEMBER_FILE = Path(__file__).parent / "snapshots" / "level_exceptions.json"
_WRITE_ENV = "MEHO_WRITE_LEVEL_EXCEPTIONS"

_PACKAGE_FOLDER = "zt_level_widgets"
_PACKAGE_MODULE = f"meho_backplane.connectors.{_PACKAGE_FOLDER}"


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    # The policy operations register only while this switch is on.
    monkeypatch.setenv("POLICY_CLASSIFICATION", "true")
    get_settings.cache_clear()
    # The suite keeps the rows of its first registration pass; run a fresh one.
    clear_typed_op_snapshot()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()


def _built_in(descriptors: list[EndpointDescriptor]) -> dict[ExceptionKey, EndpointDescriptor]:
    """The built-in rows by connector and op id: owned by MEHO's own code, not by a package."""
    return {
        (connector_id_of(d), d.op_id): d
        for d in descriptors
        if d.tenant_id is None and is_built_in(d.handler_ref or "")
    }


def _below(rows: dict[ExceptionKey, EndpointDescriptor]) -> dict[ExceptionKey, tuple[str, bool]]:
    """The rows whose level is below the table, with their level and approval mark."""
    return {
        key: (row.safety_level, bool(row.requires_approval))
        for key, row in rows.items()
        if LEVELS.index(row.safety_level) < LEVELS.index(lowest_level(facts_of(row)).level)
    }


def test_the_lists_never_grow() -> None:
    assert len(AS_ON_MAIN) <= _MOST_AS_ON_MAIN
    assert len(NO_BLAST_RADIUS_PREVIEW_YET) <= _MOST_NO_PREVIEW
    assert len(MOVES_WITH_SWITCH) <= _MOST_MOVES_WITH_SWITCH


def test_the_lists_do_not_overlap_and_every_move_with_the_switch_is_pinned() -> None:
    assert not NO_BLAST_RADIUS_PREVIEW_YET & MOVES_WITH_SWITCH
    assert set(AS_ON_MAIN) >= MOVES_WITH_SWITCH


def test_each_pin_is_a_level_and_an_approval_mark() -> None:
    for key, (level, approval) in AS_ON_MAIN.items():
        assert level in LEVELS, key
        assert isinstance(approval, bool), key


def test_the_member_file_matches_the_lists() -> None:
    text = render_members()
    if os.environ.get(_WRITE_ENV) == "1":
        _MEMBER_FILE.write_text(text, encoding="utf-8")
    assert _MEMBER_FILE.read_text(encoding="utf-8") == text, (
        f"{_MEMBER_FILE.name} differs from operations/level_exceptions.py; write it again "
        f"with {_WRITE_ENV}=1 (see this module's text)"
    )
    assert len(member_rows()) == (
        len(AS_ON_MAIN) + len(NO_BLAST_RADIUS_PREVIEW_YET) + len(MOVES_WITH_SWITCH)
    )


@pytest.mark.asyncio
async def test_no_built_in_operation_is_below_the_table_but_the_listed_ones() -> None:
    rows = _built_in(await register_all_descriptors())
    below = _below(rows)
    no_preview = {
        key
        for key in NO_BLAST_RADIUS_PREVIEW_YET - set(AS_ON_MAIN)
        if below.get(key) == ("dangerous", True)
        and lowest_level(facts_of(rows[key])).level == "destructive"
    }
    assert set(below) - set(AS_ON_MAIN) <= no_preview
    for key, pinned in AS_ON_MAIN.items():
        assert below.get(key) == pinned, key
    assert set(below) >= NO_BLAST_RADIUS_PREVIEW_YET


async def _package_handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    del target, params
    return {"ok": True}


@pytest.mark.asyncio
async def test_a_package_operation_with_a_missing_fact_is_not_counted_as_built_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An installed package operation at ``safe`` with one missing fact registers with a warning."""
    module = types.ModuleType(_PACKAGE_MODULE)
    monkeypatch.setattr(_package_handler, "__module__", _PACKAGE_MODULE)
    setattr(module, _package_handler.__name__, _package_handler)
    monkeypatch.setitem(sys.modules, _PACKAGE_MODULE, module)
    monkeypatch.setattr(connector_packages, "_installed_folders", {})
    record_installed_connector_packages({_PACKAGE_FOLDER: "zt-level-widgets"})
    await register_all_descriptors()
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    with capture_logs() as logs:
        async with get_sessionmaker()() as session:
            await register_typed_operation(
                product="ztlevel",
                version="1.x",
                impl_id="ztlevel-api",
                op_id="ztlevel.widget.list",
                handler=_package_handler,
                summary="List the widgets.",
                description="Lists the widgets of a made-up product.",
                parameter_schema={"type": "object", "properties": {}},
                when_to_use=None,
                safety_level="safe",
                requires_approval=False,
                embedding_service=embedding,
                effect="read",
                deletes=False,
                cannot_be_undone=False,
                runs_caller_code=False,
                turns_off_safeguard=False,
                session=session,
            )
            await session.commit()
    warnings = [entry for entry in logs if entry.get("event") == "operation_facts_warning"]
    assert [(w["op_id"], w["reason"]) for w in warnings] == [
        ("ztlevel.widget.list", "leaves out interrupts_service")
    ]
    async with get_sessionmaker()() as session:
        descriptors = list((await session.execute(select(EndpointDescriptor))).scalars())
    rows = [d for d in descriptors if d.op_id == "ztlevel.widget.list"]
    assert len(rows) == 1
    assert rows[0].tenant_id is None
    assert (rows[0].safety_level, rows[0].requires_approval) == ("safe", False)
    built_in = _built_in(descriptors)
    assert ("ztlevel-api-1.x", "ztlevel.widget.list") not in built_in
    assert ("ztlevel-api-1.x", "ztlevel.widget.list") not in _below(built_in)
