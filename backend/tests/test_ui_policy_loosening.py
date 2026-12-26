# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The policy page: what a file loosens, the import of the previewed file only, and explain.

* The preview and the approval window show what a file loosens before the rest.
* An import is refused, and asks nothing, when the stored policy changed after
  the preview, when the preview was made in another tenant, or with no preview.
* The explain form asks for a real login, and shows the answer now and with a file.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import update

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.policy.apply import POLICY_APPLY_OP_ID
from meho_backplane.connectors.policy.classify import POLICY_REGISTRY_CONNECTOR_ID
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import MachineLogin, TenantPolicy
from tests import _agent_rules_helpers as a
from tests import _install_limits_helpers as h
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
    _register_policy_apply,
    _run,
    _store_tenant_policy,
    _upload,
)
from tests.test_ui_policy_page import _signed_in

_KC_ADMIN = "https://keycloak-admin.test/admin/realms/meho"
_STRICT = {"approvals": {"levels": {"dangerous": "Admin"}}}
_LOOSE_FILE = "policy: v1\ndescription: <b>looser</b>\n"
_STRICT_FILE = (
    f"policy: v1\napprovals: {{operations: [{{op_id: {POLICY_APPLY_OP_ID}, "
    "approver: Platform Admin}]}\n"
)
_ASK = {"connector_id": POLICY_REGISTRY_CONNECTOR_ID, "op_id": POLICY_APPLY_OP_ID}


def _embedding() -> AsyncMock:
    service = AsyncMock(dimension=384)
    service.encode_one.return_value = [0.25] * 384
    service.encode.return_value = [[0.25] * 384]
    return service


def _hidden(html: str) -> dict[str, str]:
    """The hidden fields of the import form."""
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', html))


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
        assert "The stored policy changed after the preview" in answer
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


@pytest.mark.parametrize("missing", ["based_on", "tenant_id"])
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


# --- Explain ----------------------------------------------------------------------------


@contextmanager
def _realm(monkeypatch: pytest.MonkeyPatch, *, status: int = 200) -> Iterator[None]:
    """A sign-in realm with one Admin in each of two tenants."""
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", _KC_ADMIN)
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "meho-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_SECRET", "made-up-admin-secret")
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
            200, json={"access_token": "made-up-token"}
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
