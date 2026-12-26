# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The policy page: what a file loosens, the import of the previewed file only, and explain.

* The preview and the approval window show what a file loosens before the rest.
* An import is refused, and asks nothing, when the plan changed after the
  preview (the stored policy, the install's policy or a standing grant), also
  while the request is handed to ``policy.apply``, when
  the file is not the one of the preview, when the preview was made in another
  tenant or session, or with no preview.
* The explain form asks for a real login, and shows the answer now and with a file.
"""

from __future__ import annotations

import base64
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.policy.apply import POLICY_APPLY_OP_ID
from meho_backplane.connectors.policy.classify import POLICY_REGISTRY_CONNECTOR_ID
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentPrincipal,
    AuditLog,
    MachineLogin,
    ServicePrincipalGrant,
    TenantPolicy,
)
from meho_backplane.operations.dispatcher import dispatch
from meho_backplane.ui.csrf import session_mac
from meho_backplane.ui.routes.policy import edit
from tests import _agent_rules_helpers as a
from tests import _install_limits_helpers as h
from tests._grant_rows import seed_grant_row
from tests._oidc_jwt_helpers import ISSUER as _DEFAULT_ISSUER
from tests.test_ui_connectors_registry_review import (  # noqa: F401 -- the autouse fixture applies by import
    _OP_OPERATOR,
    _TENANT_A,
    _bff_env,
    _edit_headers,
    _seed_tenant,
    get_settings_cache_clear,
)
from tests.test_ui_policy_editor import (
    _TENANT_B,
    _approval_requests,
    _hidden,
    _register_policy_apply,
    _run,
    _store_tenant_policy,
    _upload,
)
from tests.test_ui_policy_page import _signed_in

_ADMIN_SECRET = "made-up-admin-secret"
_ADMIN_TOKEN = "made-up-token"
_REALM_SECRET = "made-up-realm-value"
_FILE_SECRET = "made-up-file-value"
_KC_ADMIN = "https://keycloak-admin.test/admin/realms/meho"
_STRICT = {"approvals": {"levels": {"dangerous": "Admin"}}}
_LOOSE_FILE = "policy: v1\ndescription: <b>looser</b>\n"
_STRICT_FILE = (
    f"policy: v1\napprovals: {{operations: [{{op_id: {POLICY_APPLY_OP_ID}, "
    "approver: Platform Admin}]}\n"
)
_STALE = "changed after the preview, so the file would now change something else"
_ASK = {"connector_id": POLICY_REGISTRY_CONNECTOR_ID, "op_id": POLICY_APPLY_OP_ID}


def _embedding() -> AsyncMock:
    service = AsyncMock(dimension=384)
    service.encode_one.return_value = [0.25] * 384
    service.encode.return_value = [[0.25] * 384]
    return service


def _preview(client: TestClient, csrf: str, content: str) -> str:
    answer = client.post("/ui/policy/file/preview", headers=_edit_headers(csrf), **_upload(content))
    assert answer.status_code == 200, answer.text
    return answer.text


def _import(client: TestClient, csrf: str, fields: dict[str, str]) -> str:
    answer = client.post(
        "/ui/policy/file/import",
        headers=_edit_headers(csrf),
        files={name: (None, value) for name, value in fields.items()},
    )
    assert answer.status_code == 200, answer.text
    return answer.text


def _change_policy(tenant_id: uuid.UUID, document: dict[str, Any]) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(TenantPolicy)
                .where(TenantPolicy.tenant_id == tenant_id)
                .values(document=document)
            )

    _run(_do())


# --- What the file loosens ------------------------------------------------------------


def test_the_preview_and_the_approval_window_show_the_loosening_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    _store_tenant_policy(_TENANT_A, _STRICT)
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        preview = _preview(client, csrf, _LOOSE_FILE)
        asked = _import(client, csrf, _hidden(preview))
        assert "data-policy-file-requested" in asked, asked
        (request,) = _approval_requests()
        window = client.get(f"/ui/approvals/{request.id}", headers={"HX-Request": "true"})
    assert window.status_code == 200, window.text
    sentence = "An Operator may approve a dangerous call. Today it needs an Admin."
    for page, later in (
        (preview, "data-policy-file-diff"),
        (window.text, 'aria-label="Proposed effect fields"'),
    ):
        assert 'data-policy-loosens="approver_role_lowered"' in page
        assert 0 < page.index(sentence) < page.index(later)
        assert "<b>looser</b>" not in page
    stored = request.proposed_effect["preview"]["diff"]["loosening"]
    assert [item["text"] for item in stored] == [sentence]


def test_a_stricter_file_says_it_loosens_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        preview = _preview(client, csrf, _STRICT_FILE)
    assert "data-policy-loosens-nothing" in preview
    assert "data-policy-loosening" not in preview


def test_a_mistyped_connector_has_no_import_form(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    content = (
        "policy: v1\nagents:\n  - {name: r, caller: personal_agent, roles: [Admin], "
        "up_to: safe, connectors: [policy-registry-1x]}\n"
    )
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        preview = _preview(client, csrf, content)
    assert "data-policy-file-mistake" in preview
    assert f"Did you mean `{POLICY_REGISTRY_CONNECTOR_ID}`?" in preview
    assert "data-policy-file-import" not in preview


# --- The import of the previewed file only ----------------------------------------------


def test_an_import_after_the_stored_policy_changed_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    _store_tenant_policy(_TENANT_A, _STRICT)
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        fields = _hidden(_preview(client, csrf, _LOOSE_FILE))
        _change_policy(_TENANT_A, {"approvals": {"levels": {"caution": "Admin"}}})
        answer = _import(client, csrf, fields)
        assert _STALE in answer
        assert _approval_requests() == []
        # A new preview of the same file can be imported.
        again = _import(client, csrf, _hidden(_preview(client, csrf, _LOOSE_FILE)))
    assert "data-policy-file-requested" in again
    assert len(_approval_requests()) == 1


def test_a_preview_of_another_tenant_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither tenant stores a policy, so only the tenant of the preview tells them apart."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _register_policy_apply()
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        fields = _hidden(_preview(client, csrf, _LOOSE_FILE))
        assert fields["tenant_id"] == str(_TENANT_A)
        for other in (str(_TENANT_B), "not-a-tenant"):
            answer = _import(client, csrf, {**fields, "tenant_id": other})
            assert "made in another tenant" in answer
            assert _approval_requests() == []


@pytest.mark.parametrize("missing", ["based_on", "tenant_id", "plan_sha256", "preview_mac"])
@pytest.mark.parametrize("value", [None, ""])
def test_an_import_with_no_preview_is_refused(
    monkeypatch: pytest.MonkeyPatch, missing: str, value: str | None
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        fields = _hidden(_preview(client, csrf, _LOOSE_FILE))
        del fields[missing]
        answer = _import(client, csrf, fields if value is None else {**fields, missing: value})
    assert "Look at what the file changes first" in answer
    assert _approval_requests() == []


def test_an_import_after_the_installs_policy_changed_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tenant's own policy is the same, but the file now loosens something else."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    _store_tenant_policy(_TENANT_A, _STRICT)
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        fields = _hidden(_preview(client, csrf, _LOOSE_FILE))
        _run(h.store_install(_STRICT))
        assert _STALE in _import(client, csrf, fields)
        again = _hidden(_preview(client, csrf, _LOOSE_FILE))
    assert again["based_on"] == fields["based_on"]
    assert again["plan_sha256"] != fields["plan_sha256"]
    assert _approval_requests() == []


def test_an_import_after_a_new_standing_grant_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _run(h.setup_ops(_embedding()))
    _register_policy_apply()
    _store_tenant_policy(_TENANT_A, {"approvals": {"levels": {"caution": "Platform Admin"}}})
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        fields = _hidden(_preview(client, csrf, _LOOSE_FILE))
        _run(
            seed_grant_row(
                model=ServicePrincipalGrant,
                tenant_id=_TENANT_A,
                principal_sub="svc-new",
                op_id="inslim.vm.restart",
                connector_id="inslim-1.x",
            )
        )
        answer = _import(client, csrf, fields)
        again = _preview(client, csrf, _LOOSE_FILE)
    assert _STALE in answer
    assert "The standing grant of svc-new" in again and "svc-new" not in answer
    assert _approval_requests() == []


async def _new_grant(tenant_id: uuid.UUID) -> None:
    await seed_grant_row(
        model=ServicePrincipalGrant,
        tenant_id=tenant_id,
        principal_sub="svc-new",
        op_id="inslim.vm.restart",
        connector_id="inslim-1.x",
    )


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        (lambda: _new_grant(_TENANT_A), True),
        (lambda: h.store_install({"approvals": {"levels": {"caution": "Admin"}}}), True),
        # A grant of another tenant changes nothing in this one.
        (lambda: _new_grant(_TENANT_B), False),
    ],
    ids=["grant", "install", "other-tenant"],
)
def test_a_change_between_the_check_and_the_request_is_refused(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[], Awaitable[None]], refused: bool
) -> None:
    """The form is still right at its own check; ``policy.apply`` plans again."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _run(h.setup_ops(_embedding()))
    _register_policy_apply()
    _store_tenant_policy(_TENANT_A, {"approvals": {"levels": {"caution": "Platform Admin"}}})
    handed_over: list[dict[str, Any]] = []

    async def _changed_first(**call: Any) -> Any:
        handed_over.append(call["params"])
        await change()
        return await dispatch(**call)

    monkeypatch.setattr(edit, "dispatch", _changed_first)
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        fields = _hidden(_preview(client, csrf, _LOOSE_FILE))
        answer = _import(client, csrf, fields)
    assert [params["plan_sha256"] for params in handed_over] == [fields["plan_sha256"]]
    assert (_STALE in answer) is refused
    assert ("data-policy-file-requested" in answer) is not refused
    assert "svc-new" not in answer
    assert len(_approval_requests()) == (0 if refused else 1)


def test_only_the_file_of_the_preview_can_be_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    """A swapped file, an upload, and changed fields are all refused with the preview's fields."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    swapped = base64.b64encode(_STRICT_FILE.encode()).decode()
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        fields = _hidden(_preview(client, csrf, _LOOSE_FILE))
        other = _hidden(_preview(client, csrf, _STRICT_FILE))
        for change in (
            {"file_b64": swapped},
            {"plan_sha256": other["plan_sha256"]},
            {"based_on": "0" * 64},
            {"preview_mac": "0" * 64},
            {"preview_mac": "\u00e4"},
            {"preview_mac": other["preview_mac"]},
        ):
            answer = _import(client, csrf, {**fields, **change})
            assert "This is not the file of the preview" in answer, change
        kept = {name: value for name, value in fields.items() if name != "file_b64"}
        for sent in (kept, fields, {}):
            upload = client.post(
                "/ui/policy/file/import",
                headers=_edit_headers(csrf),
                data=sent,
                **_upload(_LOOSE_FILE),
            )
            assert "Look at what the file changes first" in upload.text
        assert _approval_requests() == []
        assert "data-policy-file-requested" in _import(client, csrf, fields)


def test_a_preview_of_another_session_is_refused() -> None:
    """The same person in the same tenant, signed in a second time."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    fields: dict[str, str] = {}
    for session in ("first", "second"):
        with (
            pytest.MonkeyPatch.context() as patch,
            _signed_in(patch, TenantRole.TENANT_ADMIN) as (client, csrf),
        ):
            if session == "first":
                fields = _hidden(_preview(client, csrf, _LOOSE_FILE))
            else:
                assert "This is not the file of the preview" in _import(client, csrf, fields)
    assert _approval_requests() == []


def test_the_mac_differs_for_each_session_purpose_and_split_of_the_parts() -> None:
    macs = {
        session_mac("s", "a", ("ab", "c")),
        session_mac("s", "a", ("a", "bc")),
        session_mac("s", "b", ("ab", "c")),
        session_mac("t", "a", ("ab", "c")),
    }
    assert len(macs) == 4


# --- Explain ----------------------------------------------------------------------------


@contextmanager
def _realm(monkeypatch: pytest.MonkeyPatch, *, status: int = 200) -> Iterator[None]:
    """A sign-in realm with one Admin in each of two tenants."""
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", _KC_ADMIN)
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "meho-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_SECRET", _ADMIN_SECRET)
    get_settings_cache_clear()
    groups = [
        {
            "id": name,
            "name": name,
            "path": f"/{name}",
            "attributes": {"meho_tenant": [f"{tenant}:main:Admins"]},
            "subGroupCount": 0,
        }
        for name, tenant in (("a-admins", _TENANT_A), ("b-admins", _TENANT_B))
    ]
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{_DEFAULT_ISSUER}/protocol/openid-connect/token").respond(
            200, json={"access_token": _ADMIN_TOKEN}
        )
        mock.get(f"{_KC_ADMIN}/clients/kc-a/service-account-user").respond(
            status, json={"id": "sa-a", "note": _REALM_SECRET}
        )
        mock.get(f"{_KC_ADMIN}/groups").respond(status, json=groups)
        for group, user in (("a-admins", "adam"), ("b-admins", "ben")):
            mock.get(f"{_KC_ADMIN}/groups/{group}/members").respond(
                200, json=[{"id": f"u-{user}", "username": f"{user}<i>"}]
            )
        yield


def _explain(client: TestClient, csrf: str, content: str = "", **fields: str) -> str:
    answer = client.post(
        "/ui/policy/explain",
        headers=_edit_headers(csrf),
        data={**_ASK, **fields},
        **(_upload(content) if content else {}),
    )
    assert answer.status_code == 200, answer.text
    return answer.text


def test_explain_offers_and_asks_for_a_login_of_this_tenant_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _register_policy_apply()

    async def _seen() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(MachineLogin(tenant_id=_TENANT_A, sub="svc-a", kind="service"))
            session.add(MachineLogin(tenant_id=_TENANT_B, sub="svc-b", kind="service"))

    _run(_seen())
    with (
        _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf),
        _realm(monkeypatch),
    ):
        logins = client.get("/ui/policy/explain/logins")
        assert logins.status_code == 200, logins.text
        assert re.findall(r'<option value="([^"]+)"', logins.text) == ["u-adam", "svc-a"]
        assert "adam&lt;i&gt;" in logins.text and "made-up-admin-secret" not in logins.text
        own = _explain(client, csrf, login="u-adam", via="web")
        for other in ("u-ben", "svc-b", "nobody"):
            refused = _explain(client, csrf, login=other)
            assert "MEHO knows no such login in this tenant" in refused
            assert "data-policy-explain-answer" not in refused
    assert 'data-policy-explain-answer="wait"' in own
    assert "Asked as user with the role tenant_admin, in the web console, login u-adam" in own
    assert _approval_requests() == []


def test_people_that_cannot_be_read_are_not_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    with (
        _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf),
        _realm(monkeypatch, status=500),
    ):
        logins = client.get("/ui/policy/explain/logins")
        answer = _explain(client, csrf, login="u-adam")
    assert "data-policy-explain-people-not-read" in logins.text
    assert "cannot read the people of this tenant" in answer
    assert "data-policy-explain-answer" not in answer


def test_explain_shows_the_answer_now_and_with_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _run(h.setup_ops(_embedding()))
    _run(a.set_limit("caution"))
    ask = {"connector_id": "inslim-1.x", "op_id": "inslim.vm.restart", "via": "token"}
    stricter = "policy: v1\napprovals: {levels: {caution: Admin}}\n"
    rule = (
        "policy: v1\nagents:\n"
        "  - {name: r, caller: personal_agent, roles: [Admin], up_to: caution}\n"
    )
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        approvers = _explain(client, csrf, stricter, **ask)
        runs = _explain(client, csrf, rule, **ask)
        same = _explain(client, csrf, _LOOSE_FILE, **ask)
        console = _explain(client, csrf, **{**ask, "via": "web"})
        broken = _explain(client, csrf, "policy: v1\nzz: 1\n", **ask)
        page = client.get("/ui/policy")
    assert 'data-policy-explain-answer="wait"' in approvers
    assert 'data-policy-explain-with-file="wait"' in approvers
    assert (
        "who may approve: Operator, Admin, Platform Admin now, Admin, Platform Admin with the file"
        in approvers
    )
    assert "The file changes the answer: wait now, run with the file." in runs
    assert 'data-policy-explain-change="none"' in same
    assert 'data-policy-explain-answer="run"' in console and "in the web console" in console
    assert "with a tool" in same
    assert "data-policy-explain-mistake" in broken
    assert "data-policy-explain-answer" not in broken
    assert "data-policy-history-empty" in page.text
    assert _approval_requests() == []


def test_explain_says_when_the_approver_depends_on_the_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The approver of a policy import depends on the file, so "nobody" would be wrong."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        answer = _explain(client, csrf, _STRICT_FILE)
    assert "Who may approve: This depends on the values of the call." in answer
    assert "nobody" not in answer
    assert 'data-policy-explain-change="not-known"' in answer


def test_an_operator_does_not_get_the_logins(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    with _signed_in(monkeypatch, TenantRole.OPERATOR, sub=_OP_OPERATOR) as (client, _csrf):
        assert client.get("/ui/policy/explain/logins").status_code == 403


# --- No secret in a refusal ---------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        f"policy: v1\nzzunknown: {_FILE_SECRET}\n",
        f"policy: v1\nagents: {_FILE_SECRET}\n",
        f"policy: v1\nagents: [{{name: r, caller: {_FILE_SECRET}, connectors: 7}}]\n",
        f"policy: v1\nagents: [{_FILE_SECRET}\n",
        f"policy: {_FILE_SECRET}\n",
        f"{_FILE_SECRET}",
    ],
)
def test_a_secret_of_a_refused_request_is_in_no_answer_log_or_audit_row(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    """A broken file with a made-up secret, and a realm that fails with one in its answer."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_policy_apply()

    async def _agent() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                AgentPrincipal(
                    tenant_id=_TENANT_A,
                    name="a",
                    keycloak_client_id="agent:a",
                    keycloak_internal_id="kc-a",
                    owner_sub="admin-a",
                    created_by_sub="admin-a",
                )
            )

    _run(_agent())
    caplog.set_level(logging.DEBUG)
    with (
        _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf),
        _realm(monkeypatch, status=500),
        capture_logs() as logs,
    ):
        preview = _preview(client, csrf, content)
        forced = _import(client, csrf, {"file_b64": base64.b64encode(content.encode()).decode()})
        with_file = _explain(client, csrf, content)
        person = _explain(client, csrf, login="u-adam")
        agent = _explain(client, csrf, login="agent:a")
    assert "data-policy-file-mistake" in preview
    assert "data-policy-file-error" in forced
    assert "data-policy-explain-mistake" in with_file
    assert "cannot read the people of this tenant" in person
    assert "cannot read the login id of this agent" in agent
    assert "data-policy-explain-answer" not in with_file + person + agent

    async def _audit() -> list[Any]:
        async with get_sessionmaker()() as session:
            return [
                {column.name: getattr(row, column.name) for column in AuditLog.__table__.columns}
                for row in await session.scalars(select(AuditLog))
            ]

    audit = _run(_audit())
    assert {"policy.file.preview", "policy.file.import", "policy.explain"} <= {
        row["payload"].get("op_id") for row in audit
    }
    assert any(entry["event"] == "explain_agent_login_not_read" for entry in logs)
    seen = "".join(
        (preview, forced, with_file, person, agent, repr(logs), caplog.text, repr(audit))
    )
    for secret in (_FILE_SECRET, _ADMIN_SECRET, _ADMIN_TOKEN, _REALM_SECRET):
        assert secret not in seen
