# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Lists show an imported operation at the level a call of it gets.

An operation imported from an API file is stored as ``safe``, but every call
of it waits until a person has confirmed its facts. Search, the exact
operation, the detail read, the connector page and the review showed the
stored level, so an agent read "runs at once" for a call that waits.

* Not confirmed: ``dangerous``, and it waits for every caller.
* Confirmed as a read: ``safe``, and it runs. Confirmed as a change:
  ``caution``.
* The shown level is the level of the policy gate, for each set of facts.
* Bad cases: facts that are partly empty, a level MEHO does not know, and an
  override that turns approval off never make the shown level lighter.
* One tenant's confirmation does not change what another tenant sees.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup, OperationPolicyOverride
from meho_backplane.operations.call_level import call_level
from meho_backplane.operations.ingest.service import _review_op
from meho_backplane.operations.meta_tools import describe_descriptor, search_operations
from meho_backplane.operations.op_policy import EffectivePolicy
from meho_backplane.operations.shown_level import shown_policy
from meho_backplane.retrieval.embedding import EMBEDDING_DIMENSION
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.connectors.detail import _load_ops_matrix

_TENANT_A = UUID("00000000-0000-0000-0000-00000001880a")
_TENANT_B = UUID("00000000-0000-0000-0000-00000001880b")
_KEY = {"product": "example", "version": "1.0", "impl_id": "example-rest"}
_CONNECTOR_ID = "example-rest-1.0"
_OP = "GET:/items"

_FALSE_FACTS = {
    "changes_rights": False,
    "cannot_be_undone": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
    "deletes": False,
}
_READ = {"effect": "read", **_FALSE_FACTS}
_CHANGE = {"effect": "change", **_FALSE_FACTS}
_NOT_CONFIRMED: dict[str, Any] = {}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * EMBEDDING_DIMENSION
    service.dimension = EMBEDDING_DIMENSION
    monkeypatch.setattr("meho_backplane.operations._search.get_embedding_service", lambda: service)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _caller(kind: str = "agent", tenant_id: UUID = _TENANT_A) -> Operator:
    return Operator(
        sub=f"{kind}-caller",
        name="Shown Level Caller",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.AGENT if kind == "agent" else PrincipalKind.USER,
        client_id="agent:agent-caller" if kind == "agent" else None,
        web_session=kind == "web",
        token_checked=kind == "token",
    )


def _row(facts: dict[str, Any], **changes: Any) -> EndpointDescriptor:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": None,
        "op_id": _OP,
        "source_kind": "ingested",
        "method": "GET",
        "path": "/items",
        "summary": "List items.",
        "description": "List every item.",
        "tags": [],
        "parameter_schema": {"type": "object"},
        "safety_level": "safe",
        "requires_approval": False,
        "is_enabled": True,
        "needs_reingest": False,
        **_KEY,
        **facts,
        **changes,
    }
    return EndpointDescriptor(**values)


async def _seed(facts: dict[str, Any], *, tenant_id: UUID | None = None, **changes: Any) -> UUID:
    group_id = uuid.uuid4()
    row = _row(facts, tenant_id=tenant_id, group_id=group_id, **changes)
    row_id = row.id
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            OperationGroup(
                id=group_id,
                tenant_id=tenant_id,
                group_key="items",
                name="Items",
                when_to_use="Use for items.",
                review_status="enabled",
                **_KEY,
            )
        )
        await session.flush()
        session.add(row)
    return row_id


async def _hit(operator: Operator) -> dict[str, Any]:
    answer = await search_operations(
        operator, {"connector_id": _CONNECTOR_ID, "query": "list items", "include_raw": True}
    )
    (hit,) = answer["hits"]
    return hit


async def _exact(operator: Operator) -> dict[str, Any]:
    answer = await search_operations(operator, {"connector_id": _CONNECTOR_ID, "op_id": _OP})
    return answer["operation"]


def _shown(item: dict[str, Any]) -> tuple[str, bool]:
    return item["safety_level"], item["requires_approval"]


# ---------------------------------------------------------------------------
# What each list shows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["agent", "token", "web"])
async def test_search_shows_that_an_unconfirmed_import_waits(kind: str) -> None:
    """The reported case: ``GET:/items`` said ``safe`` and "no approval", and the call waited."""
    await _seed(_NOT_CONFIRMED)

    assert _shown(await _hit(_caller(kind))) == ("dangerous", True)
    assert _shown(await _exact(_caller(kind))) == ("dangerous", True)


@pytest.mark.parametrize(
    ("facts", "kind", "expected"),
    [
        (_READ, "agent", ("safe", False)),
        (_CHANGE, "agent", ("caution", True)),
        (_CHANGE, "web", ("caution", False)),
    ],
)
async def test_search_shows_the_level_of_the_confirmed_facts(
    facts: dict[str, Any], kind: str, expected: tuple[str, bool]
) -> None:
    await _seed(facts)

    assert _shown(await _hit(_caller(kind))) == expected
    assert _shown(await _exact(_caller(kind))) == expected


async def test_detail_read_and_connector_page_show_that_the_call_waits() -> None:
    row_id = await _seed(_NOT_CONFIRMED)

    detail = await describe_descriptor(_caller("web"), row_id)
    async with get_sessionmaker()() as session:
        (group,) = await _load_ops_matrix(session, tenant_id=_TENANT_A, **_KEY)

    assert detail is not None
    assert (detail.safety_level, detail.requires_approval) == ("dangerous", True)
    (line,) = group.operations
    assert (line.safety_level, line.requires_approval) == ("dangerous", True)


async def test_a_list_writes_nothing_back_to_the_stored_row() -> None:
    row_id = await _seed(_NOT_CONFIRMED)

    await _hit(_caller())
    await _exact(_caller())

    async with get_sessionmaker()() as session:
        stored = await session.get(EndpointDescriptor, row_id)
    assert stored is not None
    assert (stored.safety_level, stored.requires_approval) == ("safe", False)


def test_review_says_the_call_waits_and_keeps_the_values_an_edit_starts_from() -> None:
    reviewed = _review_op(_row(_NOT_CONFIRMED))
    assert (reviewed.safety_level, reviewed.requires_approval) == ("safe", False)
    assert reviewed.token_call_waits is True
    assert _review_op(_row(_READ)).token_call_waits is False


async def test_one_tenants_confirmation_does_not_show_in_another_tenant() -> None:
    """Tenant A confirmed its own copy. Tenant B uses its own copy, which nobody confirmed."""
    await _seed(_READ, tenant_id=_TENANT_A)
    await _seed(_NOT_CONFIRMED, tenant_id=_TENANT_B)

    assert _shown(await _hit(_caller(tenant_id=_TENANT_A))) == ("safe", False)
    assert _shown(await _hit(_caller(tenant_id=_TENANT_B))) == ("dangerous", True)
    assert _shown(await _exact(_caller(tenant_id=_TENANT_A))) == ("safe", False)
    assert _shown(await _exact(_caller(tenant_id=_TENANT_B))) == ("dangerous", True)


# ---------------------------------------------------------------------------
# The shown level is the level of the policy gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "facts",
    [
        _NOT_CONFIRMED,
        _READ,
        _CHANGE,
        {**_CHANGE, "deletes": True},
        {**_CHANGE, "cannot_be_undone": True},
        {**_CHANGE, "changes_rights": True},
        # Partly empty: one answer is missing.
        {**_READ, "deletes": None},
        {**_READ, "changes_rights": None},
    ],
    ids=[
        "not_confirmed",
        "read",
        "change",
        "deletes",
        "cannot_be_undone",
        "changes_rights",
        "deletes_empty",
        "changes_rights_empty",
    ],
)
@pytest.mark.parametrize("stored", ["safe", "caution", "dangerous", "destructive"])
@pytest.mark.parametrize("override", [None, "dangerous"])
async def test_shown_level_is_the_level_of_the_policy_gate(
    facts: dict[str, Any], stored: str, override: str | None
) -> None:
    row_id = await _seed(facts, safety_level=stored)
    if override is not None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                OperationPolicyOverride(
                    tenant_id=_TENANT_A,
                    op_id=_OP,
                    safety_level=override,
                    set_by_sub="admin-a",
                    **_KEY,
                )
            )
    async with get_sessionmaker()() as session:
        row = await session.get(EndpointDescriptor, row_id)
        assert row is not None
        gate = await call_level(_TENANT_A, row, None, session=session)

    hit = await _hit(_caller())

    assert hit["safety_level"] == gate.level
    if gate.always_waits:
        assert hit["requires_approval"] is True


# ---------------------------------------------------------------------------
# It only raises
# ---------------------------------------------------------------------------


def test_an_override_that_turns_approval_off_does_not_hide_the_wait() -> None:
    shown = shown_policy(_row(_NOT_CONFIRMED), EffectivePolicy("safe", False))
    assert (shown.safety_level, shown.requires_approval) == ("dangerous", True)


def test_a_stricter_policy_stays() -> None:
    shown = shown_policy(_row(_READ), EffectivePolicy("destructive", True))
    assert (shown.safety_level, shown.requires_approval) == ("destructive", True)


@pytest.mark.parametrize("level", ["", "unknown", "SAFE"])
def test_a_level_meho_does_not_know_shows_as_destructive(level: str) -> None:
    shown = shown_policy(_row(_READ, safety_level=level), EffectivePolicy(level, False))
    assert (shown.safety_level, shown.requires_approval) == ("destructive", True)


@pytest.mark.parametrize("level", ["", "unknown", "SAFE"])
def test_an_unknown_level_of_the_policy_shows_as_destructive(level: str) -> None:
    """The stored row is a confirmed read. Only the level of the policy is unknown."""
    shown = shown_policy(_row(_READ), EffectivePolicy(level, False))
    assert (shown.safety_level, shown.requires_approval) == ("destructive", True)


@pytest.mark.parametrize("source_kind", ["typed", "composite"])
def test_an_operation_written_in_code_is_not_changed(source_kind: str) -> None:
    policy = EffectivePolicy("safe", False)
    row = _row(_NOT_CONFIRMED, source_kind=source_kind, method=None, path=None)
    assert shown_policy(row, policy) is policy
