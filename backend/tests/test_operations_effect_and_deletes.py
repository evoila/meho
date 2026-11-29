# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``effect`` and ``deletes`` on an operation's own definition.

The rules: a typed and a multi-step operation store both values on their
row; an operation that leaves both out stores NULL ("not declared");
registration refuses an ``effect`` word other than ``read`` and ``change``,
with a message that names the operation; and each start writes both from
the code again. No rule reads them yet.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations import _left_out
from meho_backplane.operations.typed_register import (
    register_composite_operation,
    register_typed_operation,
)
from meho_backplane.settings import get_settings
from tests.fixtures.composites.handlers import composite_dispatch_child_handler

_PRODUCT, _VERSION, _IMPL = "effect-demo", "1.x", "effect-demo"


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
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


async def widget_handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True}


def _with_undo_answer(facts: dict[str, Any]) -> dict[str, Any]:
    """A delete must answer ``cannot_be_undone``; these tests are not about that answer."""
    if facts.get("deletes") is True:
        return {"cannot_be_undone": False, **facts}
    return facts


async def _register(session: AsyncSession, embedding: AsyncMock, op_id: str, **facts: Any) -> None:
    await register_typed_operation(
        product=_PRODUCT,
        version=_VERSION,
        impl_id=_IMPL,
        op_id=op_id,
        handler=widget_handler,
        summary="Work on a widget.",
        description="Works on one widget of a made-up product.",
        parameter_schema={"type": "object", "properties": {}},
        when_to_use=None,
        session=session,
        embedding_service=embedding,
        **_with_undo_answer(facts),
    )
    await session.commit()


def _composite(op_id: str, **facts: Any) -> dict[str, Any]:
    return {
        "product": _PRODUCT,
        "version": _VERSION,
        "impl_id": _IMPL,
        "op_id": op_id,
        "handler": composite_dispatch_child_handler,
        "summary": "Rebuild a widget.",
        "description": "Rebuilds one widget in two steps.",
        "parameter_schema": {"type": "object", "properties": {}},
        "when_to_use": None,
        **_with_undo_answer(facts),
    }


async def _facts(session: AsyncSession, op_id: str) -> tuple[str | None, bool | None] | None:
    session.expire_all()
    row = (
        await session.execute(
            select(EndpointDescriptor).where(
                EndpointDescriptor.product == _PRODUCT, EndpointDescriptor.op_id == op_id
            )
        )
    ).scalar_one_or_none()
    return None if row is None else (row.effect, row.deletes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("effect", "deletes"),
    [("read", False), ("change", True), ("change", False)],
)
async def test_a_typed_op_stores_both_facts(
    session: AsyncSession, embedding: AsyncMock, effect: str, deletes: bool
) -> None:
    op_id = f"effect-demo.widget.{effect}-{deletes}"
    await _register(
        session,
        embedding,
        op_id,
        safety_level="caution",
        requires_approval=True,
        effect=effect,
        deletes=deletes,
    )
    assert await _facts(session, op_id) == (effect, deletes)


@pytest.mark.asyncio
async def test_a_safe_typed_op_may_declare_read_and_no_delete(
    session: AsyncSession, embedding: AsyncMock
) -> None:
    await _register(session, embedding, "effect-demo.widget.list", effect="read", deletes=False)
    assert await _facts(session, "effect-demo.widget.list") == ("read", False)


@pytest.mark.asyncio
async def test_a_multi_step_op_stores_both_facts(
    session: AsyncSession, embedding: AsyncMock
) -> None:
    op_id = "effect-demo.composite.rebuild"
    await register_composite_operation(
        **_composite(op_id, effect="change", deletes=True),
        session=session,
        embedding_service=embedding,
    )
    await session.commit()
    assert await _facts(session, op_id) == ("change", True)


@pytest.mark.asyncio
async def test_a_multi_step_op_without_a_session_stores_both_facts(
    session: AsyncSession, embedding: AsyncMock
) -> None:
    op_id = "effect-demo.composite.view"
    await register_composite_operation(
        **_composite(
            op_id, safety_level="safe", requires_approval=False, effect="read", deletes=False
        ),
        embedding_service=embedding,
    )
    assert await _facts(session, op_id) == ("read", False)


@pytest.mark.asyncio
async def test_an_op_that_declares_neither_stores_null_in_both(
    session: AsyncSession, embedding: AsyncMock
) -> None:
    await _register(session, embedding, "effect-demo.widget.get")
    assert await _facts(session, "effect-demo.widget.get") == (None, None)
    await register_composite_operation(
        **_composite("effect-demo.composite.plain"), session=session, embedding_service=embedding
    )
    await session.commit()
    assert await _facts(session, "effect-demo.composite.plain") == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["write", "READ", ""])
async def test_registration_refuses_an_unknown_effect(
    session: AsyncSession, embedding: AsyncMock, word: str
) -> None:
    with pytest.raises(ValueError, match=r"effect-demo\.widget\.odd.*effect must be one of"):
        await _register(
            session,
            embedding,
            "effect-demo.widget.odd",
            safety_level="caution",
            requires_approval=True,
            effect=word,
        )
    assert await _facts(session, "effect-demo.widget.odd") is None


@pytest.mark.asyncio
async def test_a_multi_step_op_with_an_unknown_effect_is_refused(
    session: AsyncSession, embedding: AsyncMock
) -> None:
    op_id = "effect-demo.composite.odd"
    with pytest.raises(ValueError, match=r"effect-demo\.composite\.odd.*effect must be one of"):
        await register_composite_operation(
            **_composite(op_id, effect="write"), session=session, embedding_service=embedding
        )
    assert await _facts(session, op_id) is None


@pytest.mark.asyncio
async def test_each_start_writes_both_facts_from_the_code_again(
    session: AsyncSession, embedding: AsyncMock
) -> None:
    op_id = "effect-demo.widget.reset"
    policy: dict[str, Any] = {"safety_level": "dangerous", "requires_approval": True}
    await _register(session, embedding, op_id, **policy, effect="change", deletes=True)
    assert await _facts(session, op_id) == ("change", True)
    await _register(session, embedding, op_id, **policy, effect="change", deletes=False)
    assert await _facts(session, op_id) == ("change", False)
    await _register(session, embedding, op_id, **policy)
    assert await _facts(session, op_id) == (None, None)


_POLICY: dict[str, Any] = {"safety_level": "caution", "requires_approval": True}


async def _register_kind(
    session: AsyncSession, embedding: AsyncMock, kind: str, op_id: str, **facts: Any
) -> None:
    if kind == "typed":
        await _register(session, embedding, op_id, **_POLICY, **facts)
        return
    await register_composite_operation(
        **_composite(op_id, **_POLICY, **facts), session=session, embedding_service=embedding
    )
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["typed", "multi-step"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("effect", ["read"]),
        ("effect", {"k": "read"}),
        ("effect", "maybe"),
        ("effect", 1),
        ("deletes", ["x"]),
        ("deletes", {"k": 1}),
        ("deletes", "yes"),
        ("deletes", 1),
        ("deletes", 0),
        ("deletes", 2),
    ],
)
async def test_registration_refuses_a_wrong_value_and_names_the_op_and_the_field(
    session: AsyncSession, embedding: AsyncMock, kind: str, field: str, value: Any
) -> None:
    op_id = "effect-demo.widget.wrong"
    with pytest.raises(ValueError, match=rf"effect-demo\.widget\.wrong.*{field} must be"):
        await _register_kind(session, embedding, kind, op_id, **{field: value})
    assert await _facts(session, op_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["typed", "multi-step"])
@pytest.mark.parametrize(("effect", "deletes"), [("read", True), ("change", False), (None, None)])
async def test_an_allowed_value_is_stored_as_given(
    session: AsyncSession,
    embedding: AsyncMock,
    kind: str,
    effect: str | None,
    deletes: bool | None,
) -> None:
    op_id = "effect-demo.widget.allowed"
    await _register_kind(session, embedding, kind, op_id, effect=effect, deletes=deletes)
    assert await _facts(session, op_id) == (effect, deletes)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["typed", "multi-step"])
async def test_a_wrong_deletes_on_an_existing_row_is_refused_before_any_write(
    session: AsyncSession, embedding: AsyncMock, kind: str
) -> None:
    op_id = "effect-demo.widget.kept"
    await _register_kind(session, embedding, kind, op_id, effect="change", deletes=True)
    with pytest.raises(ValueError, match=r"effect-demo\.widget\.kept.*deletes must be"):
        await _register_kind(session, embedding, kind, op_id, effect="change", deletes="yes")
    assert await _facts(session, op_id) == ("change", True)
