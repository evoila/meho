# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One audit row per try to show a secret value, on all three console pages.

The Vault read (``GET /ui/vault/read``), a call with ``reveal_secret`` on
the Operations page (``POST /ui/operations/call``) and the value page
(``POST /ui/secret-values/{id}``) are tries to show a secret value. Each
try writes exactly one ``secret_value.web_console`` row, and the row says
what really happened: ``shown`` only when a value is in the answer, else
``refused`` or ``failed`` with a reason from ``REASONS``. A try that ends
early writes its row too. The audit middleware writes the row in the same
commit as the request's own row. A target of another tenant gets the same
answer and the same row as a target that does not exist. The last tests
send each request through the production app, so the real order of the
middlewares is used.
"""

from __future__ import annotations

import asyncio
import uuid
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from meho_backplane import audit as request_audit
from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AuditLog, Tenant
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.no_store import mark_answer_holds_secret
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._secret_values import register_caller_only_fields
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME, UISessionMiddleware
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.auth.flow import clear_discovery_cache, reset_verifier_store_for_testing
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRFMiddleware, mint_csrf_token
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.routes.operations import routes as operations_routes
from meho_backplane.ui.routes.secret_values import audit as secret_value_audit
from meho_backplane.ui.routes.secret_values import routes as page_routes
from meho_backplane.ui.routes.secret_values.audit import REASONS
from meho_backplane.ui.routes.vault import routes as vault_routes
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import AUDIENCE, ISSUER, make_rsa_keypair, mint_token, public_jwks
from tests._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_discovery_and_jwks
from tests._production_log_lines import production_logging
from tests._reveal_fetch_helpers import (
    CONNECTOR_ID,
    READ_OP,
    SECRET_VALUE,
    approved_reveal,
    register_vault_read,
)
from tests._secret_value_sign_in import (
    audit_write_takes,
    keep_second_sign_in,
    second_sign_in_token,
    sign_in_load_takes,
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

    def __init__(self, age: int, app: Any = None, role: str = "operator") -> None:
        access = mint_token(_KEYPAIR, sub=_SUB, tenant_id=str(_TENANT), tenant_role=role)
        self.session_id = asyncio.run(self._session(access))
        keep_second_sign_in(
            self.session_id,
            second_sign_in_token(
                _KEYPAIR, sub=_SUB, tenant_id=_TENANT, tenant_role=role, age_seconds=age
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

    def operations_call(self, target: str = "", **fields: str) -> Any:
        with self.mock:
            return self.client.post(
                "/ui/operations/call",
                headers={"X-CSRF-Token": self.csrf, "HX-Request": "true"},
                data={
                    "connector_id": CONNECTOR_ID,
                    "op_id": READ_OP,
                    "target": target,
                    "params": '{"path": "app/db", "reveal_secret": true}',
                    **fields,
                },
            )

    def show_value(self, request_id: uuid.UUID | str) -> Any:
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
        assert rows[0]["fields"] == ["password"]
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
@pytest.mark.parametrize("slow", ["sign-in-load", "commit"])
def test_the_last_step_decides_once_right_before_the_commit(
    monkeypatch: pytest.MonkeyPatch, page: str, slow: str
) -> None:
    """One decision, right before the commit; one row that is true for that moment.

    The sign-in load is slow before the decision: the sign-in is too old by
    then, so the stand-in goes out and the one row says so. The
    commit is slow after the decision: the value goes out, and the one row
    says ``shown``.
    """
    if slow == "commit":
        audit_write_takes(monkeypatch, 20, "commit")
    else:
        sign_in_load_takes(monkeypatch, 20)

    answer = _ask_through_the_production_app(monkeypatch, page, 290)

    assert answer.status_code == 200, answer.text
    rows = _rows()
    if slow == "commit":
        assert SECRET_VALUE in answer.text
        assert _says_no_store(answer)
        assert [(row["outcome"], row["reason"]) for row in rows] == [("shown", None)]
        return
    assert SECRET_VALUE not in answer.text
    assert "Your sign-in got too old while MEHO read the value" in " ".join(answer.text.split())
    assert [(row["outcome"], row["reason"], row["fields"]) for row in rows] == [
        ("refused", "sign_in_too_old_during_read", [])
    ]


def _commit_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit middleware's commit fails: the audit store refuses the write."""
    maker = request_audit.get_sessionmaker

    def _broken_maker() -> Any:
        make = maker()

        def _session() -> Any:
            session = make()

            async def _commit() -> None:
                raise RuntimeError("the audit store refused the write")

            monkeypatch.setattr(session, "commit", _commit)
            return session

        return _session

    monkeypatch.setattr(request_audit, "get_sessionmaker", _broken_maker)


@pytest.mark.parametrize("page", ["secret-values", "vault", "operations"])
def test_a_failed_commit_sends_no_value_and_leaves_no_shown_row(
    monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    """The request's row and the try's row share one commit: when it fails, neither is stored.

    MEHO answers the fixed 500 with no value. No row says ``shown``.
    """
    _commit_fails(monkeypatch)

    # The production log setup: no frame locals in a logged error.
    with production_logging():
        answer = _ask_through_the_production_app(monkeypatch, page, 0)

    assert answer.status_code == 500
    assert answer.json() == {"detail": "audit_write_failed"}
    assert SECRET_VALUE not in answer.text
    assert _rows() == []


def _step_raises(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    """Make one step of the last decision raise."""

    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"{step} failed")

    async def _raise_async(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"{step} failed")

    if step == "sign-in-load":
        monkeypatch.setattr(secret_value_audit, "approval_operator", _raise_async)
    elif step == "sign-in-check":
        monkeypatch.setattr(secret_value_audit, "is_fresh_secret_sign_in", _raise)
    else:
        # The sign-in is too old at the decision, and building the stand-in page fails.
        monkeypatch.setattr(secret_value_audit, "is_fresh_secret_sign_in", lambda o, p: False)
        monkeypatch.setattr(secret_value_audit.SecretValueTry, "_stand_in", _raise)


@pytest.mark.parametrize("page", ["secret-values", "vault", "operations"])
@pytest.mark.parametrize("step", ["sign-in-load", "sign-in-check", "stand-in-page"])
def test_an_error_in_the_last_decision_writes_one_error_row_and_sends_no_value(
    monkeypatch: pytest.MonkeyPatch, page: str, step: str
) -> None:
    """Each step of the one guarded decision raises in turn: the fixed 500, one ``error`` row.

    The request's own row is stored too, written once with status 500. Only a
    failed database write leaves no row.
    """
    _step_raises(monkeypatch, step)

    with production_logging(), _audit_log_updates() as updates:
        answer = _ask_through_the_production_app(monkeypatch, page, 0)

    assert answer.status_code == 500
    assert answer.json() == {"detail": "audit_write_failed"}
    assert SECRET_VALUE not in answer.text
    assert [(row["outcome"], row["reason"], row["fields"]) for row in _rows()] == [
        ("failed", "error", [])
    ]
    assert _statuses_of_path(answer.request.url.path) == [500]
    assert updates == []


class _Updates(list[str]):
    """The ``UPDATE`` and ``DELETE`` statements sent to ``audit_log``."""


@contextmanager
def _audit_log_updates() -> Iterator[_Updates]:
    updates = _Updates()

    def _seen(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        head = " ".join(statement.split()[:3]).upper()
        if head.startswith(("UPDATE AUDIT_LOG", "DELETE FROM AUDIT_LOG")):
            updates.append(head)

    event.listen(Engine, "before_cursor_execute", _seen)
    try:
        yield updates
    finally:
        event.remove(Engine, "before_cursor_execute", _seen)


def _statuses_of_path(path: str) -> list[int]:
    """The status codes of the audit rows with *path*: the request's own row."""

    async def _do() -> list[int]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(select(AuditLog.status_code).where(AuditLog.path == path))
            return list(rows.scalars())

    return asyncio.run(_do())


#: Paths of a try, each with what the test changes first.
_PATHS = ["shown", "too-old-at-the-decision", "check-fails", "no-connector", "commit-fails"]


@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("path", _PATHS)
def test_no_path_of_a_try_changes_an_audit_row(
    monkeypatch: pytest.MonkeyPatch, path: str, retired: bool
) -> None:
    """Each audit row is written once, with its final status: no ``UPDATE`` on ``audit_log``.

    With ``AUDIT_WRAPPER_ROWS_RETIRED`` on and off.
    """
    if retired:
        monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
        monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "true")
        get_settings.cache_clear()
    if path == "too-old-at-the-decision":
        monkeypatch.setattr(secret_value_audit, "is_fresh_secret_sign_in", lambda o, p: False)
    if path == "check-fails":
        _step_raises(monkeypatch, "sign-in-check")
    if path == "no-connector":
        _no_vault_connector(monkeypatch)
    if path == "commit-fails":
        _commit_fails(monkeypatch)

    with production_logging(), _audit_log_updates() as updates:
        answer = _ask_through_the_production_app(monkeypatch, "vault", 0)

    assert updates == []
    assert (SECRET_VALUE in answer.text) is (path == "shown")
    assert len(_rows()) == (0 if path == "commit-fails" else 1)


_FIRST = "made-up-" + "first-7700"
_SECOND = "made-up-" + "second-7700"
_LIST_VALUE = "made-up-" + "list-7700"
_LABEL_VALUE = "made-up-" + "label-7700"
_ALL_PAGES = ("vault", "secret-values", "operations")

#: Odd results: the pages, the op, the result, the fields of the row, the
#: words the page must hold, and the words it must not hold.
_ODD_RESULTS: list[
    tuple[str, tuple[str, ...], str, dict[str, Any], list[str], list[str], list[str]]
] = [
    (
        "a-key-with-a-dot-next-to-an-object",
        ("operations",),
        "app.config.read",
        {"db.password": _FIRST, "db": {"password": _SECOND}},
        ["db.password", "db"],
        [_FIRST, _SECOND],
        [],
    ),
    (
        "vault-key-with-a-dot-next-to-an-object",
        _ALL_PAGES,
        READ_OP,
        {"data": {"db.password": _FIRST, "db": {"password": _SECOND}}, "version": 1},
        ["db.password", "db"],
        [_FIRST, _SECOND],
        [],
    ),
    (
        "caller-only-object-with-a-null-inside",
        ("operations",),
        "test.bundle.read",
        {"bundle": {"label-7700": None}},
        ["bundle"],
        ["label-7700"],
        [],
    ),
    (
        "vault-nested-object-is-one-json-text",
        _ALL_PAGES,
        READ_OP,
        {"data": {"labels-7700": {"keep-7700": _LABEL_VALUE, "drop-7700": None}}, "version": 1},
        ["labels-7700"],
        [_LABEL_VALUE, "drop-7700"],
        [],
    ),
    (
        "vault-object-with-only-null-inside",
        _ALL_PAGES,
        READ_OP,
        {"data": {"labels-7700": {"private-label-7700": None}}, "version": 1},
        ["labels-7700"],
        ["private-label-7700"],
        [],
    ),
    (
        "vault-null-at-the-top-is-no-value",
        _ALL_PAGES,
        READ_OP,
        {"data": {"gone-7700": None}, "version": 1},
        [],
        [],
        ["gone-7700"],
    ),
    (
        "a-list-and-a-plain-field",
        ("operations",),
        "app.config.read",
        {"items-7700": [{"token": _LIST_VALUE}, {"token": None}], "plain-7700": "seen-7700"},
        ["items-7700"],
        [_LIST_VALUE],
        ["plain-7700", "seen-7700"],
    ),
    ("an-empty-text", ("operations",), "app.config.read", {"password": ""}, ["password"], [], []),
]

_ODD_CASES = [
    pytest.param(page, op_id, result, fields, seen, unseen, id=f"{name}-{page}")
    for name, pages, op_id, result, fields, seen, unseen in _ODD_RESULTS
    for page in pages
]


def _ask_with_result(
    monkeypatch: pytest.MonkeyPatch, page: str, op_id: str, result: dict[str, Any]
) -> Any:
    """Send one try on *page* whose run answers *result*, marked as holding a value."""
    answer_of_run = {**_answer("ok", result), "op_id": op_id}
    if page == "secret-values":

        async def _fetch(*args: Any, **kwargs: Any) -> OperationResult:
            mark_answer_holds_secret()
            return OperationResult(status="ok", op_id=op_id, result=result, duration_ms=1.0)

        monkeypatch.setattr(page_routes, "fetch_approved_reveal", _fetch)
        return _ask_through_the_production_app(monkeypatch, page, 0)
    module = vault_routes if page == "vault" else operations_routes
    monkeypatch.setattr(module, "call_operation", _marked(answer_of_run))
    console = _production_console(0)
    return console.vault_read() if page == "vault" else console.operations_call(op_id=op_id)


@pytest.mark.parametrize(("page", "op_id", "result", "fields", "seen", "unseen"), _ODD_CASES)
def test_the_page_shows_each_field_of_the_secret_as_one_value(
    monkeypatch: pytest.MonkeyPatch,
    page: str,
    op_id: str,
    result: dict[str, Any],
    fields: list[str],
    seen: list[str],
    unseen: list[str],
) -> None:
    """A field is one key of the secret's root; the row names exactly the fields the page shows.

    A value that is a list or an object is one JSON text. ``null`` at the
    top is no value. The last sign-in check runs once whenever a value is
    shown.
    """
    register_caller_only_fields("test.bundle.read", ["bundle"])
    checks: list[bool] = []
    check = secret_value_audit.is_fresh_secret_sign_in

    def _counted(operator: Any, proof: Any) -> bool:
        checks.append(check(operator, proof))
        return checks[-1]

    monkeypatch.setattr(secret_value_audit, "is_fresh_secret_sign_in", _counted)

    answer = _ask_with_result(monkeypatch, page, op_id, result)

    assert answer.status_code == 200, answer.text
    rows = _rows()
    assert [row["fields"] for row in rows] == [fields]
    assert rows[0]["outcome"] == ("shown" if fields else "failed")
    assert checks == ([True] if fields else [])
    for word in seen:
        assert word in answer.text
    for word in unseen:
        assert word not in answer.text
    assert secret_value_audit.shown_field_names(op_id, result) == fields


@pytest.mark.parametrize("page", ["vault", "operations"])
@pytest.mark.parametrize(
    "result", [{"data": None, "version": 3}, {"data": {"password": None}, "version": 3}]
)
def test_a_deleted_vault_version_shows_no_value(
    monkeypatch: pytest.MonkeyPatch, page: str, result: dict[str, Any]
) -> None:
    """A deleted version (``data: null``) or a field with ``null`` holds no value: ``no_value``."""
    module = vault_routes if page == "vault" else operations_routes
    monkeypatch.setattr(module, "call_operation", _marked(_answer("ok", result)))

    _production_console(0).ask(page)

    assert [(row["outcome"], row["reason"], row["fields"]) for row in _rows()] == [
        ("failed", "no_value", [])
    ]


def _no_vault_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(operator: Operator) -> None:
        return None

    monkeypatch.setattr(vault_routes, "_vault_connector_id", _none)


def _sign_in_check_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _gone(session_id: uuid.UUID) -> None:
        return None

    monkeypatch.setattr(vault_routes, "load_fresh_session", _gone)


#: Tries that end early: the case, how to send it, the answer status, the row.
_EARLY_ENDS: list[tuple[str, Callable[[_Console], Any], int, str, str]] = [
    ("vault-no-connector", lambda c: c.vault_read(), 200, "failed", "no_connector"),
    ("vault-target-too-long", lambda c: c.vault_read("t" * 257), 422, "failed", "bad_request"),
    ("vault-sign-in-check-fails", lambda c: c.vault_read(), 401, "refused", "not_allowed"),
    (
        "operations-ticket-id-too-long",
        lambda c: c.operations_call(work_ref="x" * 257),
        422,
        "failed",
        "bad_request",
    ),
    (
        "value-page-id-not-a-uuid",
        lambda c: c.show_value("not-a-uuid"),
        422,
        "failed",
        "bad_request",
    ),
    ("reader-vault", lambda c: c.vault_read(), 403, "refused", "not_allowed"),
    ("reader-operations", lambda c: c.operations_call(), 403, "refused", "not_allowed"),
    ("reader-secret-values", lambda c: c.show_value(uuid.uuid4()), 403, "refused", "not_allowed"),
]


@pytest.mark.parametrize(
    ("case", "send", "status_code", "outcome", "reason"),
    _EARLY_ENDS,
    ids=[c[0] for c in _EARLY_ENDS],
)
def test_a_try_that_ends_early_keeps_its_answer_and_writes_one_row(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    send: Callable[[_Console], Any],
    status_code: int,
    outcome: str,
    reason: str,
) -> None:
    """The first step of the route opens the try, so an early end writes one row.

    The answer stays as it is. A missing Vault connector shows its panel.
    """
    console = _Console(
        0, _production_app(), "read_only" if case.startswith("reader-") else "operator"
    )
    if case == "vault-no-connector":
        _no_vault_connector(monkeypatch)
    if case == "vault-sign-in-check-fails":
        _sign_in_check_fails(monkeypatch)

    answer = send(console)

    assert answer.status_code == status_code, answer.text
    rows = _rows()
    assert [(row["outcome"], row["reason"], row["fields"]) for row in rows] == [
        (outcome, reason, [])
    ]
    assert reason in REASONS
    if case == "vault-no-connector":
        assert 'data-vault-error="no_vault_connector"' in answer.text
        assert rows[0]["connector_id"] is None


@pytest.mark.parametrize("page", ["vault", "operations"])
def test_a_route_that_raises_writes_one_error_row(
    monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    """The route stops on an error inside the try: the 500 stays, and one ``error`` row."""

    async def _broken(operator: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("the run broke")

    module = vault_routes if page == "vault" else operations_routes
    monkeypatch.setattr(module, "call_operation", _broken)
    console = _Console(0, _production_app())
    console.client = TestClient(
        _production_app(), base_url="https://testserver", raise_server_exceptions=False
    )
    console.client.cookies.set(SESSION_COOKIE_NAME, str(console.session_id))
    console.client.cookies.set(CSRF_COOKIE_NAME, console.csrf)

    with production_logging():
        answer = console.ask(page)

    assert answer.status_code == 500
    assert [(row["outcome"], row["reason"]) for row in _rows()] == [("failed", "error")]


def _rows_of_path(path: str) -> int:
    """How many audit rows have *path*: the request's own row has the request path."""

    async def _do() -> int:
        async with get_sessionmaker()() as session:
            paths = await session.execute(select(AuditLog.id).where(AuditLog.path == path))
            return len(paths.all())

    return asyncio.run(_do())


@pytest.mark.parametrize("page", ["secret-values", "vault", "operations"])
@pytest.mark.parametrize("retired", [False, True])
def test_with_the_cutover_the_try_row_is_the_requests_only_row(
    monkeypatch: pytest.MonkeyPatch, page: str, retired: bool
) -> None:
    """``AUDIT_WRAPPER_ROWS_RETIRED=true``: only the try row. Off: the request's row too."""
    if retired:
        monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
        monkeypatch.setenv("AUDIT_WRAPPER_ROWS_RETIRED", "true")
        get_settings.cache_clear()
    answer = _ask_through_the_production_app(monkeypatch, page, 0)

    assert SECRET_VALUE in answer.text
    assert [(row["outcome"], row["reason"]) for row in _rows()] == [("shown", None)]
    assert _rows_of_path(answer.request.url.path) == (0 if retired else 1)


def test_a_call_that_asks_for_no_value_opens_no_try(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call without ``reveal_secret``, or with params that are not JSON, writes no try row."""
    monkeypatch.setattr(operations_routes, "call_operation", _RUNS["shown"])
    console = _Console(0, _production_app())

    console.operations_call(params='{"path": "app/db"}')
    console.operations_call(params="not json")

    assert _rows() == []


def _production_app() -> Any:
    from meho_backplane.main import app as production_app

    return production_app
