# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests of the "Get started" page, its menu entry and its dashboard card.

The harness is the one of the "Test connection" tests: a small app with the
console session and CSRF layers, and a connector for the made-up product
``tcprod``. The site checks and the two reads of the secret store are faked
where the page calls them, and each fake records its call.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from meho_backplane import first_start
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.target_form import CredentialField, CredentialWay
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.first_start import FirstStartLine
from meho_backplane.ui.routes import get_started
from tests.test_ui_connectors_test_connection import _Base, _versions
from tests.test_ui_operations import (  # noqa: F401  (_bff_env is an autouse fixture)
    _OP_ADMIN,
    _OP_OPERATOR,
    _TENANT_A,
    _TENANT_B,
    _bff_env,
    _client_with_role_and_csrf,
    _seed_group_and_op,
    _seed_tenant,
)

_ADMIN = TenantRole.TENANT_ADMIN
_OPERATOR = TenantRole.OPERATOR
_VERSIONS = "meho_backplane.ui.routes.vault.routes.call_operation"
_STEPS = ["install", "product", "target", "credential", "test"]
_DETECTED = {"product": "tcprod", "version": "3.1", "reachable": True}
_MARKER = "made-up-secret-7f31"


class _Declared(_Base):
    summary = "A made-up system for tests."
    default_port = 8443
    credential_ways = (
        CredentialWay(
            key="password",
            label="Password",
            fields=(CredentialField(name="password", label="Password"),),
        ),
    )


class _NothingDeclared(_Base):
    credential_ways = None  # type: ignore[assignment]


def _site(status: Any = "ok", message: str = "The clock is right.") -> list[FirstStartLine]:
    fine = [FirstStartLine(name=n, status="ok", message=f"{n} fine") for n in ("dns", "network")]
    return [*fine, FirstStartLine(name="clock", status=status, message=message)]


@pytest.fixture(autouse=True)
def calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """A green site and secret store with a stored credential; records the reads."""
    seen: dict[str, list[str]] = {"ops": [], "site": []}

    async def dispatch(**kwargs: Any) -> Any:
        seen["ops"].append(kwargs["op_id"])
        return SimpleNamespace(status="ok", result={"version": 1}, extras={}, error=None)

    async def call_operation(operator: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        seen["ops"].append(arguments["op_id"])
        answer: dict[str, Any] = await _versions()(operator, arguments)
        return answer

    async def site() -> list[FirstStartLine]:
        seen["site"].append("run")
        return _site()

    monkeypatch.setattr("meho_backplane.api.v1.health.dispatch", dispatch)
    monkeypatch.setattr(_VERSIONS, call_operation)
    monkeypatch.setattr(get_started, "_vault_connector_id", AsyncMock(return_value="vault-1.x"))
    monkeypatch.setattr(get_started, "run_site_checks", site)
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    return seen


def _register(cls: type[_Base] = _Declared) -> None:
    register_connector_v2(product="tcprod", version="3", impl_id="tcprod-rest", cls=cls)
    _seed_group_and_op(
        tenant_id=None,
        product="tcprod",
        version="3",
        impl_id="tcprod-rest",
        group_key="things",
        group_name="Things",
        op_id="GET:/things",
    )


def _add(*rows: Any) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(rows)

    asyncio.run(_do())


def _target(
    name: str = "tc-1",
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    fingerprint: Any = None,
    secret_ref: str | None = "tenants/x/tc-1",
    worked: str | None = None,
    **columns: Any,
) -> None:
    """Store a target; with *worked*, also one operation on it with that result status."""
    target_id = uuid.uuid4()
    _add(
        TargetORM(
            id=target_id,
            tenant_id=tenant_id,
            name=name,
            aliases=[],
            product="tcprod",
            host="host.example.test",
            secret_ref=secret_ref,
            auth_model="shared_service_account",
            vpn_required=False,
            extras={},
            fingerprint=fingerprint,
            **columns,
        )
    )
    if worked is not None:
        _audit(target_id, worked, tenant_id=tenant_id)


def _audit(target_id: uuid.UUID, status: str, *, tenant_id: uuid.UUID) -> None:
    _add(
        AuditLog(
            id=uuid.uuid4(),
            occurred_at=datetime.now(UTC),
            operator_sub="op-x",
            tenant_id=tenant_id,
            target_id=target_id,
            method="DISPATCH",
            path="GET:/things",
            status_code=200,
            duration_ms=1,
            event_class="operation_execution",
            payload={"op_id": "GET:/things", "result_status": status},
        )
    )


def _get(
    path: str = "/ui/get-started",
    role: TenantRole = _ADMIN,
    tenant_id: uuid.UUID = _TENANT_A,
) -> Any:
    # Each client signs with a new key, so the keys of an earlier one must go.
    clear_jwks_cache()
    sub = _OP_ADMIN if role is _ADMIN else _OP_OPERATOR
    client, mock, _csrf = _client_with_role_and_csrf(
        tenant_id=tenant_id, operator_sub=sub, role=role
    )
    with mock:
        return client.get(path)


def _states(body: str) -> dict[str, str]:
    return dict(re.findall(r'data-step="(\w+)" data-state="(\w+)"', body))


def _open_page(**kwargs: Any) -> str:
    response = _get(**kwargs)
    assert response.status_code == 200, response.text
    body = str(response.text)
    assert list(_states(body)) == _STEPS
    return body


# ---------------------------------------------------------------------------
# The five steps
# ---------------------------------------------------------------------------


def test_a_tenant_with_no_target_has_only_the_install_step_done() -> None:
    _register()
    body = _open_page()
    assert _states(body) == {
        "install": "done",
        "product": "not_done",
        "target": "not_done",
        "credential": "not_done",
        "test": "not_done",
    }
    assert "3 of 3 checks of this MEHO&#39;s own site found no problem." in body
    assert "MEHO can read the secret store." in body
    assert 'href="/ui/first-start"' in body
    assert 'hx-get="/ui/connectors/create"' in body
    assert 'id="connectors-modal-container"' in body
    assert "/ui/connectors/target/tc-1" not in body
    assert 'data-field="next"' not in body


def test_a_tested_target_with_a_credential_has_all_steps_done() -> None:
    _register()
    _target(fingerprint=_DETECTED, worked="ok")
    body = _open_page()
    assert set(_states(body).values()) == {"done"}
    # What is next: the Operations page, the agent docs, and the next target.
    following = body.split('data-field="next"')[1]
    assert 'href="/ui/operations"' in following
    assert 'href="https://evoila.github.io/meho/latest/clients/"' in following
    assert 'hx-get="/ui/connectors/create"' in following


def test_each_button_opens_the_page_or_form_of_its_step() -> None:
    _register()
    _target(name="web 1/a")
    body = _open_page(path="/ui/get-started?product=tcprod")
    assert 'href="/ui/first-start"' in body
    assert 'href="/ui/get-started?product=tcprod#step-3"' in body
    assert 'hx-get="/ui/connectors/create?product=tcprod"' in body
    assert 'href="/ui/connectors/target/web%201%2Fa#credential-card-slot"' in body
    assert 'href="/ui/connectors/target/web%201%2Fa#test-connection-card"' in body


def test_the_target_page_has_the_two_cards_the_buttons_point_to() -> None:
    _register()
    _target()
    page = _get("/ui/connectors/target/tc-1").text
    assert 'id="credential-card-slot"' in page
    assert 'id="test-connection-card"' in page


def test_picking_a_product_marks_step_two_done() -> None:
    _register()
    body = _open_page(path="/ui/get-started?product=tcprod")
    assert _states(body)["product"] == "done"
    assert _states(body)["target"] == "not_done"


@pytest.mark.parametrize("product", ["", "no-such-product", "%3Cscript%3Ealert(1)%3C/script%3E"])
def test_a_product_that_is_not_installed_is_not_picked(product: str) -> None:
    _register()
    body = _open_page(path=f"/ui/get-started?product={product}")
    assert _states(body)["product"] == "not_done"
    assert "You picked" not in body
    assert "alert(1)" not in body


def test_the_guide_follows_the_newest_target_until_one_is_tested() -> None:
    _register()
    now = datetime.now(UTC)
    _target("old", created_at=now - timedelta(days=2))
    _target("new", created_at=now)
    assert "/ui/connectors/target/new#credential-card-slot" in _open_page()
    _target("tested", created_at=now - timedelta(days=9), fingerprint=_DETECTED, worked="ok")
    assert "/ui/connectors/target/tested#credential-card-slot" in _open_page()


# ---------------------------------------------------------------------------
# Step 1: the install checks
# ---------------------------------------------------------------------------


def test_a_red_site_check_is_shown_and_step_one_is_not_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    red = _site("fail", "The clock is wrong. Fix it.")
    monkeypatch.setattr(get_started, "run_site_checks", AsyncMock(return_value=red))
    body = _open_page()
    assert _states(body)["install"] == "not_done"
    assert "2 of 3 checks" in body
    assert "The clock is wrong. Fix it." in body


def test_a_warning_is_shown_and_does_not_fail_step_one(monkeypatch: pytest.MonkeyPatch) -> None:
    warned = _site("warn", "The address is public.")
    monkeypatch.setattr(get_started, "run_site_checks", AsyncMock(return_value=warned))
    body = _open_page()
    assert _states(body)["install"] == "done"
    assert "The address is public." in body


@pytest.mark.parametrize(
    ("error_class", "sentence"),
    [
        ("VaultUnreachableError", "MEHO could not reach the secret store or sign in to it."),
        ("InvalidPath", "MEHO reached the secret store, but could not read its test secret."),
    ],
)
def test_a_failed_secret_store_check_is_not_done_and_shows_no_raw_error(
    monkeypatch: pytest.MonkeyPatch, error_class: str, sentence: str
) -> None:
    failed = SimpleNamespace(
        status="error", result=None, extras={"exception_class": error_class}, error=_MARKER
    )
    monkeypatch.setattr("meho_backplane.api.v1.health.dispatch", AsyncMock(return_value=failed))
    body = _open_page()
    assert _states(body)["install"] == "not_done"
    assert sentence in body
    assert error_class not in body
    assert _MARKER not in body


# ---------------------------------------------------------------------------
# Step 2: the products
# ---------------------------------------------------------------------------


def _product_row(body: str) -> str:
    return body.split('data-product="tcprod"')[1].split("</li>")[0]


def test_a_product_shows_its_summary() -> None:
    _register()
    row = _product_row(_open_page())
    assert "A made-up system for tests." in row
    assert "command line" not in row


def test_a_connector_without_declared_credential_fields_is_marked() -> None:
    _register(_NothingDeclared)
    row = _product_row(_open_page())
    assert "Its credential is set up with the command line for now." in row


def test_a_connector_that_is_not_installed_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    _register()
    rows = [
        SimpleNamespace(product="tcprod", state="package_not_installed"),
        SimpleNamespace(product="no-class", state="ingested"),
    ]
    monkeypatch.setattr(get_started, "list_ingested_connectors", AsyncMock(return_value=rows))
    body = _open_page()
    assert "data-product=" not in body
    assert "No connector is installed." in body


# ---------------------------------------------------------------------------
# Step 4: the credential
# ---------------------------------------------------------------------------


def test_a_path_with_no_secret_is_not_done(monkeypatch: pytest.MonkeyPatch) -> None:
    _register()
    _target(fingerprint=_DETECTED, worked="ok")
    monkeypatch.setattr(_VERSIONS, _versions(fault="InvalidPath"))
    assert _states(_open_page())["credential"] == "not_done"


def test_a_secret_store_that_fails_is_not_known_never_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register()
    _target(fingerprint=_DETECTED, worked="ok")
    monkeypatch.setattr(_VERSIONS, _versions(fault="Forbidden"))
    body = _open_page()
    assert _states(body)["credential"] == "unknown"
    assert "MEHO cannot tell if a credential is stored." in body


@pytest.mark.parametrize(
    ("secret_ref", "worked", "state"),
    [
        (None, None, "not_done"),
        (None, "ok", "done"),
        ("gsm:made-up-project/tc-1", None, "unknown"),
        ("gsm:made-up-project/tc-1", "ok", "done"),
    ],
)
def test_a_credential_outside_vault_counts_only_when_an_operation_worked(
    secret_ref: str | None, worked: str | None, state: str
) -> None:
    _register()
    _target(secret_ref=secret_ref, fingerprint=_DETECTED, worked=worked)
    assert _states(_open_page())["credential"] == state


def test_a_connector_that_needs_no_credential_is_done() -> None:
    _register(_Base)
    _target(secret_ref=None)
    body = _open_page()
    assert _states(body)["credential"] == "done"
    assert "This connector needs no credential." in body


# ---------------------------------------------------------------------------
# Who sees what, and what the page does not do
# ---------------------------------------------------------------------------


def test_an_operator_sees_the_steps_but_no_admin_button(calls: dict[str, list[str]]) -> None:
    _register()
    _target()
    body = _open_page(role=_OPERATOR, path="/ui/get-started?product=tcprod")
    assert "An Admin of this tenant adds targets." in body
    assert "An Admin of this tenant tests the connection." in body
    assert "/ui/connectors/create" not in body
    assert "#test-connection-card" not in body
    # Step 4 stays open to an Operator.
    assert 'href="/ui/connectors/target/tc-1#credential-card-slot"' in body
    # The site checks are for an Admin, so they do not run and are not "done".
    assert _states(body)["install"] == "unknown"
    assert calls["site"] == []


def test_a_reader_gets_403() -> None:
    assert _get(role=TenantRole.READ_ONLY).status_code == 403


def test_another_tenants_tested_target_does_not_count_or_show() -> None:
    _register()
    _target("theirs", tenant_id=_TENANT_B, fingerprint=_DETECTED, worked="ok")
    body = _open_page()
    assert "theirs" not in body
    assert _states(body)["target"] == "not_done"
    assert _states(body)["test"] == "not_done"
    assert _states(_open_page(tenant_id=_TENANT_B))["test"] == "done"


def _count(model: Any) -> int:
    async def _do() -> int:
        async with get_sessionmaker()() as session:
            return int(
                (await session.execute(select(func.count()).select_from(model))).scalar_one()
            )

    return asyncio.run(_do())


def test_loading_the_page_writes_nothing_and_reads_no_secret_value(
    calls: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only two reads run, and both answer without a value. No target is contacted."""
    contacted = AsyncMock()
    monkeypatch.setattr(first_start, "check_reachability", contacted)
    monkeypatch.setattr(_Declared, "fingerprint", contacted)
    _register()
    _target(fingerprint=_DETECTED, worked="ok")
    before = [_count(m) for m in (TargetORM, AuditLog, ApprovalRequest)]
    _open_page()
    assert sorted(calls["ops"]) == ["vault.kv.read_hidden", "vault.kv.versions"]
    assert [_count(m) for m in (TargetORM, AuditLog, ApprovalRequest)] == before
    contacted.assert_not_called()


# ---------------------------------------------------------------------------
# The target form with the product already picked
# ---------------------------------------------------------------------------


def test_the_target_form_opens_with_the_product_picked() -> None:
    _register()
    form = _get("/ui/connectors/create?product=tcprod").text
    assert re.search(r'<option value="tcprod" selected>', form)
    assert "A made-up system for tests." in form
    assert re.search(r'name="port"[^>]*value="8443"', form)
    assert 'name="declared_port" value="8443"' in form


@pytest.mark.parametrize("query", ["", "?product=", "?product=no-such-product"])
def test_the_target_form_without_a_known_product_opens_blank(query: str) -> None:
    _register()
    response = _get(f"/ui/connectors/create{query}")
    assert response.status_code == 200
    assert "no-such-product" not in response.text
    assert '<option value="" disabled selected>' in response.text


def test_the_target_form_stays_closed_to_an_operator() -> None:
    _register()
    assert _get("/ui/connectors/create?product=tcprod", role=_OPERATOR).status_code == 403


# ---------------------------------------------------------------------------
# The menu and the dashboard
# ---------------------------------------------------------------------------


def _has_card(role: TenantRole, **kwargs: Any) -> bool:
    response = _get("/ui/", role=role, **kwargs)
    # Nothing opens by itself: the dashboard answers with its own page.
    assert response.status_code == 200, response.headers.get("location")
    # MEHO read the role: a card that is missing is not missing for want of it.
    reads_audit = "/ui/dashboard/recent-operations" in response.text
    assert reads_audit is (role is not TenantRole.READ_ONLY)
    return 'data-card="get-started"' in response.text


def test_the_guide_is_a_tab_next_to_the_dashboard() -> None:
    body = _open_page()
    tabs = body.split('<nav class="meho-tabs"')[1].split("</nav>")[0]
    assert re.findall(r'href="(/ui/[^"]*)"', tabs) == ["/ui/", "/ui/get-started"]
    assert re.findall(r'href="(/ui/[^"]*)" aria-current="page"', tabs) == ["/ui/get-started"]


def test_the_dashboard_card_goes_away_with_the_first_tested_system() -> None:
    assert _has_card(role=_OPERATOR)
    _target(fingerprint=_DETECTED)
    assert _has_card(role=_ADMIN)
    _target("tc-2", fingerprint=_DETECTED, worked="ok")
    assert not _has_card(role=_ADMIN)
    assert not _has_card(role=_OPERATOR)
    # The other tenant has no tested system of its own.
    assert _has_card(role=_OPERATOR, tenant_id=_TENANT_B)


@pytest.mark.parametrize(
    ("fingerprint", "worked", "columns"),
    [
        (_DETECTED, "error", {}),
        (None, "ok", {}),
        ({}, "ok", {}),
        ([], "ok", {}),
        ({"product": "tcprod", "version": None}, "ok", {}),
        ({"product": "tcprod", "version": " "}, "ok", {}),
        ({"product": 5, "version": 3}, "ok", {}),
        (_DETECTED, "ok", {"deleted_at": datetime(2026, 1, 1, tzinfo=UTC)}),
    ],
    ids=[
        "operation-failed",
        "never-probed",
        "empty-probe",
        "probe-is-a-list",
        "no-version",
        "blank-version",
        "wrong-types",
        "deleted-target",
    ],
)
def test_a_target_that_is_not_tested_keeps_the_card(
    fingerprint: Any, worked: str, columns: dict[str, Any]
) -> None:
    _target(fingerprint=fingerprint, worked=worked, **columns)
    assert _has_card(role=_OPERATOR)


def test_an_audit_row_of_another_tenant_does_not_make_a_system_tested() -> None:
    _target(fingerprint=_DETECTED)

    async def _id() -> uuid.UUID:
        async with get_sessionmaker()() as session:
            return (await session.execute(select(TargetORM.id))).scalar_one()

    _audit(asyncio.run(_id()), "ok", tenant_id=_TENANT_B)
    assert _has_card(role=_OPERATOR)


def test_a_reader_sees_no_card_for_a_page_they_cannot_open() -> None:
    assert not _has_card(role=TenantRole.READ_ONLY)
