# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The form of the install's outer limits on the policy page.

* A Platform Admin previews two levels, sees first what they loosen, and asks.
  After the approval only the limits of the stored policy changed.
* Everyone else sees the limits and gets 403 from both routes.
* Nothing is asked when the form is not the one of the preview, when the
  policy changed since, with no fresh sign-in, or when the stored policy of
  the install cannot be read in full.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.policy.apply import POLICY_APPLY_OP_ID
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, PolicyRevision, TenantPolicy
from meho_backplane.operations.dispatcher import dispatch
from meho_backplane.policy.install_limits import (
    INSTALL_POLICY_NOT_READABLE,
    InstallPolicyNotReadableError,
    document_with_limits,
    readable_install_document,
)
from meho_backplane.policy.service import builtin_install_document
from meho_backplane.ui.routes.policy import edit
from meho_backplane.ui.routes.policy.limits_edit import LIMITS_NEED_PLATFORM_ADMIN
from tests import _install_limits_helpers as h
from tests.test_ui_connectors_registry_review import (  # noqa: F401 -- the autouse fixture applies by import
    _OP_OPERATOR,
    _TENANT_A,
    _bff_env,
    _edit_headers,
    _seed_tenant,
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
from tests.test_ui_policy_run_approvals_browser_flow import _open, _submit

_PREVIEW = "/ui/policy/limits/preview"
_REQUEST = "/ui/policy/limits/request"
_SECRET = "made-up-limits-value"
_RAISED = {"personal_agent": "caution", "service_agent": "safe"}
_CAUTION_RULE = (
    "policy: v1\nagents:\n  - {name: helper, caller: personal_agent, roles: [Admin], "
    "up_to: caution}\n"
)
#: An install policy with every part a file of the install can hold.
_INSTALL: dict[str, Any] = {
    "description": "<b>all</b> parts: yes\nline two\u0085end",
    "taxonomy": {"default": "other", "categories": ["network", "other"]},
    "classifications": [
        {
            "match": {"connector": "policy-*"},
            "category": "network",
            "labels": {"team": "2026-01-01"},
        }
    ],
    "routing": [{"match": {"risk": "dangerous"}, "approvers": ["Admins"]}],
    "limits": {"personal_agent_up_to": "safe", "service_agent": "safe"},
    "approvals": {
        "levels": {"dangerous": "Admin"},
        "operations": [{"op_id": POLICY_APPLY_OP_ID, "approver": "Admin", "preview": True}],
    },
}
_UNREADABLE: dict[str, Any] = {
    "empty": {},
    "list": [],
    "text": _SECRET,
    "unknown part": {**_INSTALL, "zzunknown": _SECRET},
    "limits text": {**_INSTALL, "limits": _SECRET},
    "limits level": {**_INSTALL, "limits": {"personal_agent": _SECRET}},
    "limits both keys": {
        **_INSTALL,
        "limits": {"personal_agent": "safe", "personal_agent_up_to": "safe"},
    },
    "approvals role": {**_INSTALL, "approvals": {"levels": {"dangerous": _SECRET}}},
    "approvals type": {**_INSTALL, "approvals": {"levels": {"dangerous": 42}}},
    "classifications text": {**_INSTALL, "classifications": _SECRET},
}


@pytest.fixture(autouse=True)
def _tenants() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _register_policy_apply()


def _platform_admin(monkeypatch: pytest.MonkeyPatch, **more: Any) -> Any:
    return _signed_in(monkeypatch, TenantRole.TENANT_ADMIN, platform_admin=True, **more)


def _post(client: TestClient, csrf: str, path: str, fields: dict[str, Any]) -> str:
    answer = client.post(path, headers=_edit_headers(csrf), data=fields)
    assert answer.status_code == 200, answer.text
    return answer.text


def _change_install(document: Any) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(TenantPolicy)
                .where(TenantPolicy.tenant_id.is_(None))
                .values(document=document)
            )

    _run(_do())


def _stored(model: type, tenant_id: uuid.UUID | None = None) -> list[Any]:
    async def _do() -> list[Any]:
        async with get_sessionmaker()() as session:
            rows = (await session.scalars(select(model))).all()
            return [row for row in rows if row.tenant_id == tenant_id]

    return list(_run(_do()))


# --- The change, from the page to the stored policy ----------------------------------------


@pytest.mark.parametrize("stored", [_INSTALL, None], ids=["stored", "shipped"])
def test_a_platform_admin_raises_a_limit_and_every_other_part_stays(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any] | None
) -> None:
    """Page, preview, request, approve: then a tenant's file may use ``caution``."""
    before = builtin_install_document() if stored is None else stored
    if stored is not None:
        _run(h.store_install(stored))
    with _platform_admin(monkeypatch) as (client, csrf):
        page = _open(client, "/ui/policy")
        too_high = client.post(
            "/ui/policy/file/preview", headers=_edit_headers(csrf), **_upload(_CAUTION_RULE)
        )
        preview = _submit(client, page, page.form(_PREVIEW), _RAISED)
        assert _approval_requests() == []
        asked = _submit(client, preview, preview.form(_REQUEST))
        (request,) = _approval_requests()
        waiting = _open(client, "/ui/policy")
        window = client.get(f"/ui/approvals/{request.id}", headers={"HX-Request": "true"})
        approved = client.post(
            f"/ui/approvals/{request.id}/approve",
            headers=_edit_headers(csrf),
            data={"reason": "checked"},
        )
        assert approved.status_code == 200, approved.text
        after = _open(client, "/ui/policy")
        allowed = client.post(
            "/ui/policy/file/preview", headers=_edit_headers(csrf), **_upload(_CAUTION_RULE)
        )
    sentence = "may let a personal agent run calls at once up to caution. Today the limit is safe."
    for shown in (preview.text, window.text):
        assert 0 < shown.index('data-policy-loosens="limit_raised"') < shown.index(sentence)
        assert 'data-policy-loosens="tenants_not_listed"' in shown
        assert "<b>all</b>" not in shown
    assert preview.text.index(sentence) < preview.text.index("data-policy-limits-ask")
    assert "data-policy-file-requested" in asked.text
    assert (request.tenant_id, request.status) == (_TENANT_A, "pending")
    assert 'data-policy-limit="personal_agent">personal agent: up to safe' in waiting.text
    assert 'data-policy-limit="personal_agent">personal agent: up to caution' in after.text
    (row,) = _stored(TenantPolicy)
    assert row.document["limits"]["personal_agent"] == "caution"
    assert "personal_agent_up_to" not in row.document["limits"]
    rest = {key: value for key, value in row.document.items() if key != "limits"}
    assert rest == {key: value for key, value in before.items() if key != "limits"}
    assert len(_stored(PolicyRevision)) == 1
    assert _stored(PolicyRevision, _TENANT_A) == []
    assert "data-policy-file-mistake" in too_high.text
    assert "data-policy-file-mistake" not in allowed.text
    assert "data-policy-file-import" in allowed.text


def test_a_lower_limit_loosens_nothing_and_the_same_limits_change_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _run(h.store_install({**_INSTALL, "limits": {"personal_agent_up_to": "dangerous"}}))
    same = {"personal_agent": "dangerous", "service_agent": "safe"}
    with _platform_admin(monkeypatch) as (client, csrf):
        lower = _post(client, csrf, _PREVIEW, _RAISED)
        unchanged = _post(client, csrf, _PREVIEW, same)
    assert "data-policy-loosens-nothing" in lower
    assert "data-policy-loosening" not in lower
    assert "data-policy-limits-ask" in lower
    assert "These are the stored limits." in unchanged
    assert "data-policy-limits-ask" not in unchanged


# --- Who may change the limits -------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "login"),
    [
        (TenantRole.TENANT_ADMIN, {}),
        (TenantRole.TENANT_ADMIN, {"tenant_id": _TENANT_B}),
        (TenantRole.OPERATOR, {"sub": _OP_OPERATOR}),
        (TenantRole.READ_ONLY, {"sub": _OP_OPERATOR}),
        (TenantRole.TENANT_ADMIN, {"principal_kind": "service", "platform_admin": True}),
        (TenantRole.TENANT_ADMIN, {"principal_kind": "agent", "platform_admin": True}),
    ],
    ids=["admin", "admin-of-tenant-b", "operator", "reader", "service", "agent"],
)
def test_everyone_but_a_platform_admin_gets_403_and_no_form(
    role: TenantRole, login: dict[str, Any]
) -> None:
    """Also with the fields of a real preview of a Platform Admin."""
    with (
        pytest.MonkeyPatch.context() as patch,
        _platform_admin(patch) as (client, csrf),
    ):
        fields = _hidden(_post(client, csrf, _PREVIEW, _RAISED))
    assert fields["personal_agent"] == "caution"
    with (
        pytest.MonkeyPatch.context() as patch,
        _signed_in(patch, role, **login) as (client, csrf),
    ):
        page = client.get("/ui/policy")
        answers = [
            client.post(path, headers=_edit_headers(csrf), data=sent)
            for path in (_PREVIEW, _REQUEST)
            for sent in (fields, _RAISED, {})
        ]
    assert [answer.status_code for answer in answers] == [403] * 6
    assert "data-policy-limits-form" not in page.text
    if role is TenantRole.TENANT_ADMIN and "principal_kind" not in login:
        assert "data-policy-limits-read-only" in page.text
        assert 'data-policy-limit="personal_agent">personal agent: up to safe' in page.text
        assert all(LIMITS_NEED_PLATFORM_ADMIN in answer.text for answer in answers)
    assert _approval_requests() == []
    assert _stored(TenantPolicy) == []


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.READ_ONLY])
def test_a_platform_admin_with_a_lower_role_in_the_tenant_gets_the_form(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole
) -> None:
    with _signed_in(monkeypatch, role, platform_admin=True) as (client, csrf):
        assert "data-policy-limits-form" in client.get("/ui/policy").text
        assert "data-policy-limits-ask" in _post(client, csrf, _PREVIEW, _RAISED)


def test_the_forms_need_the_csrf_token_and_the_tenant_of_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _platform_admin(monkeypatch) as (client, csrf):
        fields = _hidden(_post(client, csrf, _PREVIEW, _RAISED))
        for path in (_PREVIEW, _REQUEST):
            no_token = client.post(path, headers={"HX-Request": "true"}, data=fields)
            other_tenant = client.post(
                path, headers={**_edit_headers(csrf), "Meho-Tenant": str(_TENANT_B)}, data=fields
            )
            assert no_token.status_code == 403 and "csrf_token_invalid" in no_token.text
            assert other_tenant.status_code == 409, other_tenant.text
    assert _approval_requests() == []


# --- Only the previewed change is asked for ------------------------------------------------


def test_with_no_fresh_sign_in_nothing_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    with _platform_admin(monkeypatch, fresh_sign_in=False) as (client, csrf):
        answer = _post(client, csrf, _REQUEST, _hidden(_post(client, csrf, _PREVIEW, _RAISED)))
    assert "data-policy-file-sign-in" in answer
    assert _approval_requests() == []


def test_a_changed_form_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Other levels, other fields, a missing field, and the fields of a file preview."""
    with _platform_admin(monkeypatch) as (client, csrf):
        fields = _hidden(_post(client, csrf, _PREVIEW, _RAISED))
        file_preview = client.post(
            "/ui/policy/file/preview",
            headers=_edit_headers(csrf),
            **_upload("policy: v1\ndescription: x\n"),
        )
        of_a_file = {**_hidden(file_preview.text), **_RAISED}
        changes: list[dict[str, str]] = [
            {**fields, "personal_agent": "dangerous"},
            {**fields, "service_agent": "caution"},
            {**fields, "tenant_id": str(_TENANT_B)},
            {**fields, "based_on": "0" * 64},
            {**fields, "plan_sha256": "0" * 64},
            {**fields, "preview_mac": "\u00e4"},
            of_a_file,
            *(
                {k: v for k, v in fields.items() if k != gone}
                for gone in fields
                if gone not in _RAISED
            ),
        ]
        for sent in changes:
            answer = _post(client, csrf, _REQUEST, sent)
            assert "These are not the limits of a preview" in answer, sent
        assert _approval_requests() == []
        assert "data-policy-file-requested" in _post(client, csrf, _REQUEST, fields)


def test_a_preview_of_another_session_is_refused() -> None:
    fields: dict[str, str] = {}
    for session in ("first", "second"):
        with (
            pytest.MonkeyPatch.context() as patch,
            _platform_admin(patch) as (client, csrf),
        ):
            if session == "first":
                fields = _hidden(_post(client, csrf, _PREVIEW, _RAISED))
            else:
                answer = _post(client, csrf, _REQUEST, fields)
                assert "These are not the limits of a preview" in answer
    assert _approval_requests() == []


def test_a_policy_that_changed_after_the_preview_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored policy of the install, or a tenant's rule that the plan names."""
    _run(h.store_install({**_INSTALL, "limits": {"personal_agent": "dangerous"}}))
    with _platform_admin(monkeypatch) as (client, csrf):
        fields = _hidden(_post(client, csrf, _PREVIEW, _RAISED))
        rule = {"name": "r", "caller": "personal_agent", "roles": ["Admin"], "up_to": "dangerous"}
        _store_tenant_policy(_TENANT_B, {"agents": [rule]})
        tenant_changed = _post(client, csrf, _REQUEST, fields)
        fields = _hidden(_post(client, csrf, _PREVIEW, _RAISED))
        _change_install({**_INSTALL, "description": "another admin was here"})
        install_changed = _post(client, csrf, _REQUEST, fields)
    for answer in (tenant_changed, install_changed):
        assert "changed after the preview" in answer
    assert _approval_requests() == []
    (row,) = _stored(TenantPolicy)
    assert row.document["description"] == "another admin was here"


def test_a_change_between_the_check_and_the_request_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _run(h.store_install(_INSTALL))

    async def _changed_first(**call: Any) -> Any:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(TenantPolicy).values(document={**_INSTALL, "description": "changed"})
            )
        return await dispatch(**call)

    monkeypatch.setattr(edit, "dispatch", _changed_first)
    with _platform_admin(monkeypatch) as (client, csrf):
        answer = _post(client, csrf, _REQUEST, _hidden(_post(client, csrf, _PREVIEW, _RAISED)))
    assert "data-policy-file-error" in answer
    assert "data-policy-file-requested" not in answer
    assert _approval_requests() == []


# --- Bad input, a stored policy that cannot be read, and secrets -----------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"personal_agent": "caution"},
        {**_RAISED, "service_agent": ""},
        {**_RAISED, "service_agent": "destructive"},
        {**_RAISED, "service_agent": "Safe"},
        {**_RAISED, "service_agent": _SECRET},
        {**_RAISED, "service_agent": ["safe", "dangerous"]},
    ],
)
def test_a_level_that_is_no_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    with _platform_admin(monkeypatch) as (client, csrf):
        for path in (_PREVIEW, _REQUEST):
            answer = _post(client, csrf, path, fields)
            assert "Choose safe, caution or dangerous" in answer
            assert _SECRET not in answer
    assert _approval_requests() == []


@pytest.mark.parametrize("name", _UNREADABLE)
def test_a_stored_policy_that_cannot_be_read_is_never_counted_as_empty(name: str) -> None:
    with pytest.raises(InstallPolicyNotReadableError) as refused:
        readable_install_document(_UNREADABLE[name])
    assert _SECRET not in str(refused.value)
    assert refused.value.__cause__ is None


@pytest.mark.parametrize("name", ["list", "unknown part", "limits level", "approvals role"])
def test_an_unreadable_install_policy_stays_as_stored_and_leaks_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    """The policy breaks after the preview: no form, no request, no stored value shown."""
    _run(h.store_install(_INSTALL))
    caplog.set_level(logging.DEBUG)
    with _platform_admin(monkeypatch) as (client, csrf), capture_logs() as logs:
        fields = _hidden(_post(client, csrf, _PREVIEW, _RAISED))
        _change_install(_UNREADABLE[name])
        page = client.get("/ui/policy")
        preview = _post(client, csrf, _PREVIEW, {**_RAISED})
        asked = _post(client, csrf, _REQUEST, fields)
    assert page.status_code == 200, page.text
    assert "data-policy-limits-error" in page.text
    assert "data-policy-limits-form" not in page.text
    for answer in (preview, asked):
        assert INSTALL_POLICY_NOT_READABLE.split("(")[0] in answer
        assert "data-policy-limits-ask" not in answer
    assert _approval_requests() == []
    (row,) = _stored(TenantPolicy)
    assert row.document == _UNREADABLE[name]
    audit = [
        {column.name: getattr(each, column.name) for column in AuditLog.__table__.columns}
        for each in _stored(AuditLog, _TENANT_A)
    ]
    refused = {
        each["payload"].get("op_id")
        for each in audit
        if each["payload"].get("outcome") == "refused"
    }
    assert {"policy.limits.preview", "policy.limits.request"} <= refused
    assert _SECRET not in "".join((page.text, preview, asked, repr(logs), caplog.text, repr(audit)))


def test_only_a_limit_that_changes_is_written() -> None:
    assert document_with_limits(_INSTALL, {"personal_agent": "safe", "service_agent": "safe"}) == (
        _INSTALL
    )
    changed = document_with_limits(_INSTALL, {"personal_agent": "safe", "service_agent": "caution"})
    assert changed["limits"] == {"personal_agent_up_to": "safe", "service_agent": "caution"}
    assert _INSTALL["limits"] == {"personal_agent_up_to": "safe", "service_agent": "safe"}
