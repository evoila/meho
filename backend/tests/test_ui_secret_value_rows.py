# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One audit row per try to show a secret value, on the Vault and Operations pages.

The Vault read (``GET /ui/vault/read``) and a call with ``reveal_secret`` on
the Operations page (``POST /ui/operations/call``) are tries to show a
secret value. Each try writes exactly one ``secret_value.web_console`` row,
and the row says what really happened: ``shown`` only when a value is in
the answer, else ``refused`` or ``failed`` with a reason from ``REASONS``.
A target of another tenant gets the same answer and the same row as a
target that does not exist. The last tests send one request per page
through the production app, so the real order of the middlewares is used.
"""

from __future__ import annotations

import asyncio
import uuid
import warnings
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane import audit as request_audit
from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AuditLog, Tenant
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.no_store import mark_answer_holds_secret
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME, UISessionMiddleware
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.auth.flow import clear_discovery_cache, reset_verifier_store_for_testing
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRFMiddleware, mint_csrf_token
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.routes.operations import routes as operations_routes
from meho_backplane.ui.routes.secret_values.audit import REASONS
from meho_backplane.ui.routes.vault import routes as vault_routes
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import AUDIENCE, ISSUER, make_rsa_keypair, mint_token, public_jwks
from tests._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_discovery_and_jwks
from tests._reveal_fetch_helpers import (
    CONNECTOR_ID,
    READ_OP,
    SECRET_VALUE,
    approved_reveal,
    register_vault_read,
)
from tests._secret_value_sign_in import (
    keep_second_sign_in,
    second_sign_in_token,
    time_passes_during,
)

_TENANT = uuid.UUID("76827682-7682-7682-7682-768276827682")
_OTHER_TENANT = uuid.UUID("76820000-0000-0000-0000-000000007682")
_SUB = "requester-7682"
#: The target name of the target cases: unknown in the person's tenant.
_TARGET = "db-7682"

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    _KEYPAIR = make_rsa_keypair(f"ui-secret-value-rows-{uuid.uuid4().hex[:8]}")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://testserver")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "test-client-secret")
    # A Run call waits for its answer in the same response.
    monkeypatch.setattr(operations_routes, "ANSWER_WAIT_SECONDS", 120.0)
    _reset()
    for tenant_id, slug in ((_TENANT, "tenant-7682"), (_OTHER_TENANT, "other-7682")):
        _seed_tenant(tenant_id, slug)
    asyncio.run(register_vault_read())

    async def _vault_connector(operator: Operator) -> str:
        return CONNECTOR_ID

    monkeypatch.setattr(vault_routes, "_vault_connector_id", _vault_connector)
    yield
    _reset()


def _reset() -> None:
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()
    clear_registry()
    reset_dispatcher_caches()


def _seed_tenant(tenant_id: uuid.UUID, slug: str) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=tenant_id, slug=slug, name=slug))

    asyncio.run(_do())


def _seed_target(tenant_id: uuid.UUID, name: str) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                TargetORM(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    name=name,
                    aliases=[],
                    product="vault",
                    version="1.x",
                    host="vault.test",
                    port=8200,
                    fqdn=None,
                    secret_ref=None,
                    auth_model="shared_service_account",
                    vpn_required=False,
                    extras={},
                    notes=None,
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )

    asyncio.run(_do())


def _build_app() -> FastAPI:
    app = FastAPI()
    # The production audit middleware: it sends each answer, as the last step.
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(UISessionMiddleware)
    app.include_router(build_ui_auth_router())
    app.include_router(build_ui_router())
    return app


class _Console:
    """A console session of the requester, with a second sign-in *age* seconds old."""

    def __init__(self, age: int, app: Any = None) -> None:
        access = mint_token(_KEYPAIR, sub=_SUB, tenant_id=str(_TENANT), tenant_role="operator")
        self.session_id = asyncio.run(self._session(access))
        keep_second_sign_in(
            self.session_id,
            second_sign_in_token(
                _KEYPAIR, sub=_SUB, tenant_id=_TENANT, tenant_role="operator", age_seconds=age
            ),
        )
        self.mock = respx.mock(assert_all_called=False)
        _mock_discovery_and_jwks(self.mock, public_jwks(_KEYPAIR))
        self.client = TestClient(
            app or _build_app(), base_url="https://testserver", follow_redirects=False
        )
        self.client.cookies.set(SESSION_COOKIE_NAME, str(self.session_id))
        self.csrf = mint_csrf_token(str(self.session_id))
        self.client.cookies.set(CSRF_COOKIE_NAME, self.csrf)

    async def _session(self, access: str) -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            row = await create_session(
                session,
                operator_sub=_SUB,
                tenant_id=_TENANT,
                access_token=access,
                refresh_token="refresh-token-plaintext",
                lifetime=timedelta(hours=1),
            )
            return row.id

    def vault_read(self, target: str = "", headers: dict[str, str] | None = None) -> Any:
        with self.mock:
            return self.client.get(
                "/ui/vault/read",
                # No mount: the stand-in read takes only ``path``.
                params={"mount": "", "path": "app/db", "target": target},
                headers={"HX-Request": "true"} if headers is None else headers,
            )

    def operations_call(self, target: str = "") -> Any:
        with self.mock:
            return self.client.post(
                "/ui/operations/call",
                headers={"X-CSRF-Token": self.csrf, "HX-Request": "true"},
                data={
                    "connector_id": CONNECTOR_ID,
                    "op_id": READ_OP,
                    "target": target,
                    "params": '{"path": "app/db", "reveal_secret": true}',
                },
            )

    def show_value(self, request_id: uuid.UUID) -> Any:
        with self.mock:
            return self.client.post(
                f"/ui/secret-values/{request_id}",
                headers={"X-CSRF-Token": self.csrf, "HX-Request": "true"},
            )

    def ask(self, page: str, target: str = "") -> Any:
        return self.vault_read(target) if page == "vault" else self.operations_call(target)


def _rows() -> list[dict[str, Any]]:
    """The payloads of the ``secret_value.web_console`` rows, oldest first."""

    async def _do() -> list[dict[str, Any]]:
        async with get_sessionmaker()() as session:
            rows = (
                await session.execute(
                    select(AuditLog.payload)
                    .where(AuditLog.path == "secret_value.web_console")
                    .order_by(AuditLog.occurred_at)
                )
            ).scalars()
            return [dict(row) for row in rows]

    return asyncio.run(_do())


def _says_no_store(response: Any) -> bool:
    return (
        response.headers.get("cache-control") == "no-store"
        and response.headers.get("pragma") == "no-cache"
    )


def _answer(status: str, result: Any = None, **extra: Any) -> dict[str, Any]:
    return {
        "status": status,
        "op_id": READ_OP,
        "result": result,
        "error": None,
        "duration_ms": 1.0,
        "handle": None,
        "extras": {},
        **extra,
    }


def _marked(answer: dict[str, Any]) -> Callable[..., Any]:
    """A run that marks its answer as holding a value, as the dispatcher does."""

    async def _call(operator: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        mark_answer_holds_secret()
        return answer

    return _call


#: A run that shows a value, one that fails, and one with no hidden field.
_RUNS: dict[str, Callable[..., Any]] = {
    "shown": _marked(_answer("ok", {"data": {"password": SECRET_VALUE}, "version": 1})),
    "sign-in-too-old-during-read": _marked(_answer("ok", {"data": {"password": SECRET_VALUE}})),
    "run-fails": _marked(_answer("error", {"issues": ["step 2"]}, error="step 2")),
    "no-hidden-field": _marked(_answer("ok", {"data": {}, "version": 1})),
}

_CASES = [
    ("shown", "shown", None),
    ("sign-in-too-old", "refused", "sign_in_too_old"),
    ("sign-in-too-old-during-read", "refused", "sign_in_too_old_during_read"),
    ("target-does-not-resolve", "failed", "run_error"),
    ("target-of-another-tenant", "failed", "run_error"),
    ("run-fails", "failed", "run_error"),
    ("waits-for-approval", "refused", "run_awaiting_approval"),
    ("no-hidden-field", "failed", "no_value"),
]


def _arrange(monkeypatch: pytest.MonkeyPatch, page: str, case: str) -> tuple[_Console, str]:
    """Set up *case* on *page*; return the console and the target name to send."""
    module = vault_routes if page == "vault" else operations_routes
    if case in _RUNS:
        monkeypatch.setattr(module, "call_operation", _RUNS[case])
    if case == "sign-in-too-old-during-read":
        time_passes_during(monkeypatch, module, "call_operation", 20)
    if case == "target-of-another-tenant":
        _seed_target(_OTHER_TENANT, _TARGET)
    age = {"sign-in-too-old": 301, "sign-in-too-old-during-read": 290}.get(case, 0)
    target = _TARGET if case.startswith("target-") else ""
    return _Console(age), target


@pytest.mark.parametrize("page", ["vault", "operations"])
@pytest.mark.parametrize(("case", "outcome", "reason"), _CASES, ids=[c[0] for c in _CASES])
def test_each_try_writes_exactly_one_row_that_says_what_happened(
    monkeypatch: pytest.MonkeyPatch, page: str, case: str, outcome: str, reason: str | None
) -> None:
    """One try, one row: ``shown`` only when a value is in the answer.

    A ``shown`` row names at least one field, and its answer says
    ``no-store``. Every reason comes from ``REASONS``.
    """
    console, target = _arrange(monkeypatch, page, case)

    answer = console.ask(page, target)

    rows = _rows()
    assert [(row["outcome"], row["reason"]) for row in rows] == [(outcome, reason)]
    assert reason is None or reason in REASONS
    assert (SECRET_VALUE in answer.text) is (outcome == "shown")
    assert (rows[0]["fields"] != []) is (outcome == "shown")
    if outcome == "shown":
        assert rows[0]["fields"] == ["data.password"]
        assert _says_no_store(answer)
    assert rows[0]["op_id"] == READ_OP
    assert rows[0]["target"] == (target or None)
    assert SECRET_VALUE not in str(rows)


@pytest.mark.parametrize("page", ["vault", "operations"])
def test_a_target_of_another_tenant_gets_the_answer_and_row_of_an_unknown_target(
    page: str,
) -> None:
    """The person cannot tell a target of another tenant from one that does not exist."""
    console = _Console(0)
    unknown = console.ask(page, _TARGET)
    _seed_target(_OTHER_TENANT, _TARGET)
    other = console.ask(page, _TARGET)

    assert (other.status_code, other.text) == (unknown.status_code, unknown.text)
    first, second = ({k: v for k, v in row.items() if k != "try_id"} for row in _rows())
    assert first == second
    assert (first["outcome"], first["reason"], first["target_id"]) == ("failed", "run_error", None)


def test_opening_the_vault_read_as_a_whole_page_runs_no_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole-page request gets a redirect to the Vault page: no read, no value, no row."""
    calls: list[dict[str, Any]] = []

    async def _call(operator: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        calls.append(arguments)
        mark_answer_holds_secret()
        return _answer("ok", {"data": {"password": SECRET_VALUE}})

    monkeypatch.setattr(vault_routes, "call_operation", _call)
    console = _Console(0)

    answer = console.vault_read(headers={"Sec-Fetch-Dest": "document", "Accept": "text/html"})

    assert answer.status_code == 303
    assert answer.headers["location"] == "/ui/vault"
    assert SECRET_VALUE not in answer.text
    assert calls == []
    assert _rows() == []


def _production_console(age: int) -> _Console:
    from meho_backplane.main import app as production_app

    return _Console(age, production_app)


def _ask_through_the_production_app(
    monkeypatch: pytest.MonkeyPatch, page: str, console_age: int
) -> Any:
    if page == "secret-values":
        requester = Operator(
            sub=_SUB,
            raw_jwt="fixture-jwt-not-real",
            tenant_id=_TENANT,
            tenant_role=TenantRole.OPERATOR,
            principal_kind=PrincipalKind.USER,
        )
        request_id = asyncio.run(approved_reveal(requester))
        return _production_console(console_age).show_value(request_id)
    module = vault_routes if page == "vault" else operations_routes
    monkeypatch.setattr(module, "call_operation", _RUNS["shown"])
    return _production_console(console_age).ask(page)


@pytest.mark.parametrize("page", ["secret-values", "vault", "operations"])
def test_a_shown_value_through_the_production_app(
    monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    """With the real middlewares the value goes out with its one ``shown`` row."""
    answer = _ask_through_the_production_app(monkeypatch, page, 0)

    assert answer.status_code == 200, answer.text
    assert SECRET_VALUE in answer.text
    assert _says_no_store(answer)
    rows = _rows()
    assert [(row["outcome"], row["reason"]) for row in rows] == [("shown", None)]
    assert rows[0]["fields"] != []


@pytest.mark.parametrize("page", ["secret-values", "vault", "operations"])
def test_the_production_app_holds_the_value_back_when_the_sign_in_gets_too_old_late(
    monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    """The request's own audit row is slow: the real audit middleware sends no value.

    It is the last middleware that sends the answer, so its last check sees
    the sign-in after the request's own row is written.
    """
    time_passes_during(monkeypatch, request_audit, "_write_audit_row", 20)

    answer = _ask_through_the_production_app(monkeypatch, page, 290)

    assert answer.status_code == 200, answer.text
    assert SECRET_VALUE not in answer.text
    assert "Your sign-in got too old while MEHO read the value" in " ".join(answer.text.split())
    rows = _rows()
    assert [(row["outcome"], row["reason"]) for row in rows] == [
        ("shown", None),
        ("refused", "sign_in_too_old_after_write"),
    ]
    assert len({row["try_id"] for row in rows}) == 1
