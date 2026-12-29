# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Projection tests for the times on the agent principals and grants pages.

Mirrors :mod:`backend.tests.test_ui_agents_views`. The templates print
these times with a ``UTC`` suffix. The columns are
``DateTime(timezone=True)``, which the SQLite driver returns **naive**, so
the projections attach UTC with :func:`~meho_backplane.db.timestamps.as_utc`.
A render test cannot tell a coerced value from a naive one with "UTC"
printed after it; these tests can.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from meho_backplane.agents.grant_schemas import AgentGrantRead
from meho_backplane.auth.agent_principals import AgentPrincipalRead
from meho_backplane.ui.routes.agents import principals_views
from meho_backplane.ui.routes.agents.agent_tabs import LoginAgents
from meho_backplane.ui.routes.agents.grants import views as grant_views

_NAIVE = datetime(2026, 6, 18, 9, 30, 12, 483920)
_AWARE = datetime(2026, 6, 18, 9, 30, 12, 483920, tzinfo=UTC)


def _principal(created_at: datetime) -> AgentPrincipalRead:
    return AgentPrincipalRead(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        name="deploy-bot",
        keycloak_client_id="agent:deploy-bot",
        keycloak_internal_id="kc-1",
        owner_sub="op-alice",
        revoked=False,
        created_by_sub="op-alice",
        created_at=created_at,
        updated_at=created_at,
    )


def _grant(value: datetime, *, expires_at: datetime | None) -> AgentGrantRead:
    return AgentGrantRead(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        principal_sub="agent-bot",
        op_pattern="vault.kv.*",
        target_scope=None,
        verdict="auto-execute",
        created_by_sub="op-alice",
        expires_at=expires_at,
        created_at=value,
        updated_at=value,
    )


def test_principal_row_coerces_a_naive_created_at_to_utc() -> None:
    created = principals_views._row_context(_principal(_NAIVE), LoginAgents())["created_at"]
    assert isinstance(created, datetime)
    assert created.tzinfo is UTC
    # Coercion attaches the zone; it must not shift the wall clock.
    assert created.replace(tzinfo=None) == _NAIVE


def test_principal_row_passes_an_aware_created_at_through() -> None:
    assert principals_views._row_context(_principal(_AWARE), LoginAgents())["created_at"] == _AWARE


@pytest.mark.parametrize("field", ["created_at", "expires_at"])
def test_grant_row_coerces_naive_times_to_utc(field: str) -> None:
    value = grant_views._row_context(_grant(_NAIVE, expires_at=_NAIVE))[field]
    assert isinstance(value, datetime)
    assert value.tzinfo is UTC
    assert value.replace(tzinfo=None) == _NAIVE


@pytest.mark.parametrize("field", ["created_at", "expires_at", "updated_at"])
def test_grant_detail_coerces_naive_times_to_utc(field: str) -> None:
    value = grant_views._detail_context(_grant(_NAIVE, expires_at=_NAIVE))[field]
    assert isinstance(value, datetime)
    assert value.tzinfo is UTC
    assert value.replace(tzinfo=None) == _NAIVE


@pytest.mark.parametrize("field", ["created_at", "expires_at", "updated_at"])
def test_grant_detail_passes_aware_times_through(field: str) -> None:
    assert grant_views._detail_context(_grant(_AWARE, expires_at=_AWARE))[field] == _AWARE


def test_a_grant_without_an_end_date_keeps_none() -> None:
    row = grant_views._row_context(_grant(_NAIVE, expires_at=None))
    detail = grant_views._detail_context(_grant(_NAIVE, expires_at=None))
    assert row["expires_at"] is None
    assert detail["expires_at"] is None
    assert row["is_elevation"] is False
