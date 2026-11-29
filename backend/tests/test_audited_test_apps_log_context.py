"""Each test app whose routes store a value from the log context starts every request empty.

The app in ``main.py`` runs ``RequestContextMiddleware``, which clears the
log context at the start of each request. A test app without it lets a key
that is bound before the request land on that request's audit row. This
test adds a small route to each app builder. The route writes an audit row
the way the sign-out route does, and the test checks that the keys bound
before the request are not on the row.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Iterator

import pytest
import structlog
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

import tests._custom_policy_run_steps_helpers as custom_policy_run_steps
import tests.test_fixed_rules_edit_checks as fixed_rules_edit_checks
import tests.test_operation_picks as operation_picks
import tests.test_operation_policy_overrides as operation_policy_overrides
import tests.test_policy_classification_edit as policy_classification_edit
import tests.test_policy_classification_edit_checks as policy_classification_edit_checks
import tests.test_ui_account_tools as ui_account_tools
import tests.test_ui_agent_run_console as ui_agent_run_console
import tests.test_ui_agent_runs as ui_agent_runs
import tests.test_ui_approvals as ui_approvals
import tests.test_ui_connectors_registry_list as ui_connectors_registry_list
import tests.test_ui_connectors_registry_review as ui_connectors_registry_review
import tests.test_ui_conventions_write as ui_conventions_write
import tests.test_ui_operations as ui_operations
import tests.test_ui_runbook_driver_opacity as ui_runbook_driver_opacity
import tests.test_ui_topology_annotate as ui_topology_annotate
import tests.test_ui_topology_bulk_refresh as ui_topology_bulk_refresh
import tests.test_ui_vault as ui_vault
import tests.test_ui_vault_writes as ui_vault_writes
from meho_backplane.auth.delegation import ACTOR_SUB_KEY, resolve_actor_sub
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AuditEventClass, AuditLog, Tenant
from meho_backplane.memory.audit import write_internal_audit_row
from meho_backplane.request_usage.collector import current_request_id
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import build_operator

_PROBE = "/probe-log-context"
_TENANT = uuid.UUID("22222222-2222-2222-2222-222222222222")

_BUILDERS: dict[str, Callable[[], FastAPI]] = {
    "ui_account_tools": ui_account_tools._app,
    "ui_approvals": ui_approvals._build_app,
    "ui_vault": ui_vault._build_app,
    "ui_connectors_registry_review": ui_connectors_registry_review._build_app,
    "ui_agent_run_console": ui_agent_run_console._build_app,
    "ui_runbook_driver_opacity": ui_runbook_driver_opacity._build_app,
    "ui_operations": ui_operations._build_app,
    "custom_policy_run_steps": custom_policy_run_steps._console_app,
    "fixed_rules_edit_checks": fixed_rules_edit_checks._app,
    "operation_policy_overrides": lambda: operation_policy_overrides._client().app,
    "policy_classification_edit": lambda: policy_classification_edit._client().app,
    "policy_classification_edit_checks": policy_classification_edit_checks._app,
    "ui_vault_writes": ui_vault_writes._build_app,
    "operation_picks": lambda: operation_picks._rest_app(build_operator(TenantRole.OPERATOR)),
    "ui_conventions_write": ui_conventions_write._build_app,
    "ui_connectors_registry_list": ui_connectors_registry_list._build_app,
    "ui_agent_runs": ui_agent_runs._build_app,
    "ui_topology_annotate": ui_topology_annotate._build_app,
    "ui_topology_bulk_refresh": ui_topology_bulk_refresh._build_app,
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    reset_engine_for_testing()
    yield
    get_settings.cache_clear()
    reset_engine_for_testing()


async def _probe() -> dict[str, str]:
    await write_internal_audit_row(
        event_class=AuditEventClass.OPERATION_EXECUTION,
        operator_sub="probe",
        actor_sub=resolve_actor_sub(),
        tenant_id=_TENANT,
        method="GET",
        path=_PROBE,
        status_code=200,
        request_id=current_request_id(),
        duration_ms=0.0,
        payload={"keys": sorted(structlog.contextvars.get_contextvars())},
    )
    return {}


async def _seed_tenant() -> None:
    async with get_sessionmaker()() as session:
        session.add(Tenant(id=_TENANT, slug="probe-tenant", name="Probe tenant"))
        await session.commit()


async def _probe_row() -> AuditLog:
    async with get_sessionmaker()() as session:
        return (await session.scalars(select(AuditLog).where(AuditLog.path == _PROBE))).one()


@pytest.mark.parametrize("build", list(_BUILDERS.values()), ids=list(_BUILDERS))
def test_a_key_bound_before_the_request_is_not_on_the_audit_row(
    build: Callable[[], FastAPI],
) -> None:
    asyncio.run(_seed_tenant())
    app = build()
    app.add_api_route(_PROBE, _probe, methods=["GET"])
    left_over_request_id = uuid.uuid4()
    structlog.contextvars.bind_contextvars(
        request_id=str(left_over_request_id),
        **{ACTOR_SUB_KEY: "left-over-actor", "left_over": time.time()},
    )

    response = TestClient(app).get(_PROBE)

    assert response.status_code == 200, response.text
    row = asyncio.run(_probe_row())
    assert row.request_id != left_over_request_id
    assert row.actor_sub is None
    assert "left_over" not in row.payload["keys"]
