# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Registration compares an operation's level with the rule table.

* A built-in operation that breaks a check is left out, and the log names it.
  One that keeps the check registers.
* A connector package operation is never left out by these checks: a missing
  fact gives the strictest level, a level below the table moves up, and a
  level above the table stays; each with a warning. The older mark checks
  read the level the package declared, so a raise never leaves it out.
* ``level_reason`` is one line of text.

The fake handler lives in this test module, so it counts as a package
operation (the marker ``real_level_fit`` turns off the test seam of
``tests/conftest.py``); a test that needs a built-in one patches
``is_built_in``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations import _left_out, level_fit
from meho_backplane.operations.typed_register import (
    register_composite_operation,
    register_typed_operation,
)
from meho_backplane.settings import get_settings
from tests.fixtures.composites.handlers import composite_dispatch_child_handler

pytestmark = pytest.mark.real_level_fit

_PRODUCT, _VERSION, _IMPL = "level-demo", "1.x", "level-demo"
_OP = "level-demo.widget.work"

_READ: dict[str, Any] = {
    "effect": "read",
    "deletes": False,
    "cannot_be_undone": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
}
_CHANGE: dict[str, Any] = {**_READ, "effect": "change"}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setattr(_left_out, "_LEFT_OUT", frozenset())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


@pytest.fixture
def built_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(level_fit, "is_built_in", lambda handler_ref: True)


async def widget_handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True}


async def _register(
    session: AsyncSession, kind: str = "typed", **fields: Any
) -> EndpointDescriptor | None:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    common: dict[str, Any] = {
        "product": _PRODUCT,
        "version": _VERSION,
        "impl_id": _IMPL,
        "op_id": _OP,
        "summary": "Work on a widget.",
        "description": "Works on one widget of a made-up product.",
        "parameter_schema": {"type": "object", "properties": {}},
        "when_to_use": None,
        "session": session,
        "embedding_service": embedding,
        **fields,
    }
    if kind == "typed":
        await register_typed_operation(handler=widget_handler, **common)
    else:
        await register_composite_operation(handler=composite_dispatch_child_handler, **common)
    await session.commit()
    session.expire_all()
    return (
        await session.execute(
            select(EndpointDescriptor).where(
                EndpointDescriptor.product == _PRODUCT, EndpointDescriptor.op_id == _OP
            )
        )
    ).scalar_one_or_none()


def _events(logs: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry.get("event") == name]


_CAUTION = {"safety_level": "caution", "requires_approval": True}

#: (name, fields that break the check, fields that keep it, words of the reason)
_CHECKS = [
    (
        "missing fact",
        {**_CAUTION, **{k: v for k, v in _CHANGE.items() if k != "interrupts_service"}},
        {**_CAUTION, **_CHANGE},
        "leaves out interrupts_service",
    ),
    (
        "read says yes",
        {**_CAUTION, **_READ, "interrupts_service": True},
        {**_CAUTION, **_READ},
        "says yes to interrupts_service",
    ),
    (
        "hard_to_undo disagrees",
        {**_CAUTION, **_CHANGE, "hard_to_undo": "overwrites"},
        {
            "safety_level": "destructive",
            "requires_approval": True,
            **_CHANGE,
            "hard_to_undo": "overwrites",
            "cannot_be_undone": True,
        },
        "hard_to_undo='overwrites' needs cannot_be_undone=True",
    ),
    (
        "level below the table",
        {"safety_level": "caution", "requires_approval": True, **_CHANGE, "deletes": True},
        {"safety_level": "dangerous", "requires_approval": True, **_CHANGE, "deletes": True},
        "below the level of the rule table: 'dangerous' (rule deletes)",
    ),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("built_in")
@pytest.mark.parametrize(
    ("name", "breaks", "keeps", "reason"), _CHECKS, ids=[c[0] for c in _CHECKS]
)
async def test_a_built_in_operation_that_breaks_a_check_is_left_out_and_named(
    session: AsyncSession, name: str, breaks: dict[str, Any], keeps: dict[str, Any], reason: str
) -> None:
    with capture_logs() as logs:
        assert await _register(session, **breaks) is None
    left_out = _events(logs, "operation_left_out")
    assert len(left_out) == 1
    assert left_out[0]["op_id"] == _OP
    assert reason in left_out[0]["reason"]

    row = await _register(session, **keeps)
    assert row is not None
    assert row.safety_level == keeps["safety_level"]


@pytest.mark.asyncio
async def test_a_package_operation_with_a_missing_fact_registers_at_the_strictest_level(
    session: AsyncSession,
) -> None:
    with capture_logs() as logs:
        row = await _register(session, safety_level="safe", requires_approval=False)
    assert row is not None
    assert row.safety_level == "destructive"
    assert row.requires_approval is True
    warning = _events(logs, "operation_level_set_by_table")
    assert len(warning) == 1
    assert warning[0]["op_id"] == _OP
    assert "leaves out effect" in warning[0]["reason"]
    assert not _events(logs, "operation_left_out")


@pytest.mark.asyncio
async def test_a_package_operation_below_the_table_moves_up_with_a_warning(
    session: AsyncSession,
) -> None:
    with capture_logs() as logs:
        row = await _register(session, safety_level="safe", requires_approval=False, **_CHANGE)
    assert row is not None
    assert row.safety_level == "caution"
    warning = _events(logs, "operation_level_set_by_table")
    assert [(w["level"], w["rule"]) for w in warning] == [("caution", "change")]


@pytest.mark.asyncio
async def test_a_level_above_the_table_stays_with_a_warning_that_carries_the_reason(
    session: AsyncSession,
) -> None:
    with capture_logs() as logs:
        row = await _register(
            session,
            safety_level="dangerous",
            requires_approval=True,
            level_reason="The vendor sends no undo for this call.",
            **_CHANGE,
        )
    assert row is not None
    assert row.safety_level == "dangerous"
    above = _events(logs, "operation_level_above_table")
    assert len(above) == 1
    assert above[0]["table_level"] == "caution"
    assert above[0]["level_reason"] == "The vendor sends no undo for this call."
    assert not _events(logs, "operation_level_set_by_table")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "  ", "two\nlines"])
async def test_a_level_reason_must_be_one_line_of_text(session: AsyncSession, bad: str) -> None:
    with pytest.raises(ValueError, match="level_reason"):
        await _register(
            session, safety_level="dangerous", requires_approval=True, level_reason=bad, **_CHANGE
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("built_in")
async def test_a_listed_built_in_operation_may_wait_at_dangerous_but_no_lower(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(level_fit, "NO_BLAST_RADIUS_PREVIEW_YET", frozenset({_OP}))
    undone = {**_CHANGE, "cannot_be_undone": True}
    with capture_logs() as logs:
        assert (
            await _register(session, safety_level="caution", requires_approval=True, **undone)
            is None
        )
        assert (
            await _register(session, safety_level="dangerous", requires_approval=False, **undone)
            is None
        )
    assert len(_events(logs, "operation_left_out")) == 2
    row = await _register(session, safety_level="dangerous", requires_approval=True, **undone)
    assert row is not None
    assert row.safety_level == "dangerous"


@pytest.mark.asyncio
@pytest.mark.usefixtures("built_in")
async def test_a_built_in_operation_off_the_list_below_destructive_is_left_out(
    session: AsyncSession,
) -> None:
    undone = {**_CHANGE, "cannot_be_undone": True}
    with capture_logs() as logs:
        assert (
            await _register(session, safety_level="dangerous", requires_approval=True, **undone)
            is None
        )
    assert "(rule cannot_be_undone)" in _events(logs, "operation_left_out")[0]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["typed", "multi-step"])
async def test_a_raise_by_the_table_never_makes_a_mark_check_leave_a_package_operation_out(
    session: AsyncSession, kind: str
) -> None:
    """The mark checks read the level the package declared, as before the table."""
    with capture_logs() as logs:
        row = await _register(
            session, kind, safety_level="caution", requires_approval=True, hard_to_undo="stops"
        )
    assert not _events(logs, "operation_left_out")
    assert row is not None
    assert (row.safety_level, row.requires_approval) == ("destructive", True)
    assert [w["op_id"] for w in _events(logs, "operation_level_set_by_table")] == [_OP]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["typed", "multi-step"])
async def test_a_package_delete_without_an_undo_answer_is_left_out_as_before(
    session: AsyncSession, kind: str
) -> None:
    """The same declaration gives the same result as before the table: left out."""
    fields = {k: v for k, v in _CHANGE.items() if k != "cannot_be_undone"}
    with capture_logs() as logs:
        row = await _register(
            session,
            kind,
            safety_level="caution",
            requires_approval=True,
            **{**fields, "deletes": True},
        )
    assert row is None
    left_out = _events(logs, "operation_left_out")
    assert [(e["op_id"], e["reason"]) for e in left_out] == [
        (_OP, "a delete must answer cannot_be_undone with True or False")
    ]
