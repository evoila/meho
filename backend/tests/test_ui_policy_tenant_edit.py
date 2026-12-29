# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The forms for one agent rule and for the stricter approvals on the policy page.

* An Admin adds, changes and removes one rule, or changes who approves, sees
  first what that loosens, and asks. After the approval only that part of the
  stored policy changed.
* Everyone else, and every login that is not a person, gets 403 and no form.
* Nothing is asked with a changed form, after the policy changed, with no
  fresh sign-in, or when the stored policy cannot be read in full.
"""

from __future__ import annotations

import base64
import copy
import logging
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import FormData
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AuditLog,
    EndpointDescriptor,
    PolicyRevision,
    TenantOperationSetting,
    TenantPolicy,
)
from meho_backplane.policy.document import MAX_POLICY_BYTES, canonical_sha256
from meho_backplane.policy.service import INSTALL_POLICY_UNREADABLE
from meho_backplane.policy.tenant_edit import (
    CHANGED_SINCE_PAGE,
    NO_SUCH_RULE,
    TENANT_POLICY_NOT_READABLE,
    PolicyEditError,
    TenantPolicyNotReadableError,
    readable_tenant_document,
    with_approver_levels,
    with_operation,
    with_rule,
    without_operation,
    without_rule,
)
from meho_backplane.ui.routes.policy import edit
from meho_backplane.ui.routes.policy.tenant_edit import _UNKNOWN_OPERATION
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
    _run,
    _store_tenant_policy,
    _upload,
)
from tests.test_ui_policy_install_limits import _change_install, _stored
from tests.test_ui_policy_loosening import _change_policy, _import
from tests.test_ui_policy_page import _signed_in
from tests.test_ui_policy_run_approvals_browser_flow import _open, _Page, _submit

_FORM = "/ui/policy/agents/form"
_RULE = "/ui/policy/agents/preview"
_APPROVALS = "/ui/policy/approvals/preview"
_IMPORT = "/ui/policy/file/import"
_SECRET = "made-up-edit-value"
_INSLIM = "inslim-1.x"
_HELPER: dict[str, Any] = {
    "name": "helper",
    "caller": "personal_agent",
    "roles": ["Admin"],
    "up_to": "caution",
    "connectors": [_INSLIM],
}
_ROBOTS: dict[str, Any] = {
    "name": "robots",
    "caller": "service_agent",
    "roles": ["Operator"],
    "up_to": "safe",
}
#: A tenant's policy with every part that a tenant's file can hold.
_FULL: dict[str, Any] = {
    "description": "<b>all</b> parts: yes\nline two\u0085end",
    "taxonomy": {"categories": ["team-a"]},
    "classifications": [
        {"match": {"connector": "inslim-*"}, "category": "team-a", "labels": {"on": "2026-01-01"}}
    ],
    "routing": [
        {"match": {"risk": "dangerous"}, "approvers": ["Admins"]},
        {"match": {"risk": "caution"}, "approvers": ["Operators", "Admins"]},
    ],
    "bindings": [{"match": {"group": "/Team/A"}, "kind": "Operators", "categories": ["team-a"]}],
    "agents": [_HELPER, _ROBOTS],
    "approvals": {
        "levels": {"dangerous": "Admin"},
        "operations": [{"op_id": "inslim.vm.restart", "approver": "Admin", "preview": True}],
    },
}
_INSTALL: dict[str, Any] = {
    "classifications": [],
    "limits": {"personal_agent": "caution", "service_agent": "safe"},
    "approvals": {"levels": {"caution": "Admin"}},
}
_RULE_ADD: dict[str, Any] = {
    "name": "new-rule",
    "action": "add",
    "rule": "",
    "caller": "personal_agent",
    "up_to": "caution",
    "roles": ["Operator", "Admin"],
    "connector_scope": "named",
    "connectors": [_INSLIM],
}
_NO_LEVELS = {"safe": "", "caution": "", "dangerous": "", "destructive": ""}
_LEVELS: dict[str, Any] = {"action": "levels", **_NO_LEVELS, "dangerous": "Platform Admin"}
_OPERATION = {"action": "operation", "op_id": "kb.create", "approver": "Admin", "preview": "yes"}
_UNREADABLE: dict[str, Any] = {
    "null": None,
    "list": [],
    "text": _SECRET,
    "unknown part": {**_FULL, "zzunknown": _SECRET},
    "agents text": {**_FULL, "agents": _SECRET},
    "agents rule": {**_FULL, "agents": [_HELPER, {**_ROBOTS, "caller": _SECRET}]},
    "agents same name": {**_FULL, "agents": [_HELPER, _HELPER]},
    "approvals role": {**_FULL, "approvals": {"levels": {"dangerous": _SECRET}}},
    "bindings text": {**_FULL, "bindings": _SECRET},
    "classifications false": {**_FULL, "classifications": False},
}


@pytest.fixture(autouse=True)
def _install() -> None:
    """Two tenants, two operations, and an install that lets a personal agent go to ``caution``."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    embedding = AsyncMock(dimension=384)
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.return_value = [[0.25] * 384]
    _run(h.setup_ops(embedding))
    _run(h.store_install(_INSTALL))


def _admin(monkeypatch: pytest.MonkeyPatch, **more: Any) -> Any:
    return _signed_in(monkeypatch, TenantRole.TENANT_ADMIN, **more)


def _based_on(document: dict[str, Any] | None = None) -> dict[str, str]:
    return {"based_on": canonical_sha256(_FULL if document is None else document)}


def _post(client: TestClient, csrf: str, path: str, fields: dict[str, Any]) -> str:
    answer = client.post(path, headers=_edit_headers(csrf), data=fields)
    assert answer.status_code == 200, answer.text
    return answer.text


def _form(page: _Page, path: str, action: str) -> Any:
    (found,) = [f for f in page.forms if f.post == path and f.fields.get("action") == action]
    return found


def _document() -> dict[str, Any]:
    (row,) = _stored(TenantPolicy, _TENANT_A)
    document: dict[str, Any] = row.document
    return document


def _without(document: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: part for name, part in document.items() if name != key}


def _seed_own_operations() -> None:
    """One operation that only tenant A has, ``GET:/mine``, and one of tenant B, ``GET:/theirs``."""

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for tenant, impl in ((_TENANT_A, "mine"), (_TENANT_B, "theirs")):
                session.add(
                    EndpointDescriptor(
                        tenant_id=tenant,
                        product=impl,
                        version="1",
                        impl_id=impl,
                        op_id=f"GET:/{impl}",
                        source_kind="ingested",
                        method="GET",
                        path=f"/{impl}",
                        summary="made up",
                        description="made up",
                        parameter_schema={},
                        safety_level="safe",
                        is_enabled=True,
                    )
                )

    _run(_seed())


# --- From the form to the stored policy ----------------------------------------------------


@pytest.mark.parametrize(
    ("path", "fields", "part", "after"),
    [
        (
            _RULE,
            _RULE_ADD,
            "agents",
            [
                _HELPER,
                _ROBOTS,
                {
                    "name": "new-rule",
                    "caller": "personal_agent",
                    "roles": ["Operator", "Admin"],
                    "up_to": "caution",
                    "connectors": [_INSLIM],
                },
            ],
        ),
        (
            _RULE,
            {
                **_RULE_ADD,
                "action": "change",
                "rule": "helper",
                "name": "renamed",
                "connector_scope": "every",
                "connectors": [],
            },
            "agents",
            [
                {
                    "name": "renamed",
                    "caller": "personal_agent",
                    "roles": ["Operator", "Admin"],
                    "up_to": "caution",
                },
                _ROBOTS,
            ],
        ),
        (_RULE, {"action": "remove", "rule": "helper"}, "agents", [_ROBOTS]),
        (
            _APPROVALS,
            _LEVELS,
            "approvals",
            {**_FULL["approvals"], "levels": {"dangerous": "Platform Admin"}},
        ),
        (
            _APPROVALS,
            {"action": "levels", **_NO_LEVELS},
            "approvals",
            {"operations": _FULL["approvals"]["operations"]},
        ),
        (
            _APPROVALS,
            _OPERATION,
            "approvals",
            {
                "levels": {"dangerous": "Admin"},
                "operations": [
                    *_FULL["approvals"]["operations"],
                    {"op_id": "kb.create", "approver": "Admin", "preview": True},
                ],
            },
        ),
        (
            _APPROVALS,
            {"action": "operation", "op_id": "inslim.vm.restart", "approver": "Operator"},
            "approvals",
            {
                "levels": {"dangerous": "Admin"},
                "operations": [
                    {"op_id": "inslim.vm.restart", "approver": "Operator", "preview": False}
                ],
            },
        ),
        (
            _APPROVALS,
            {"action": "remove_operation", "op_id": "inslim.vm.restart"},
            "approvals",
            {"levels": {"dangerous": "Admin"}},
        ),
    ],
    ids=[
        "add-rule",
        "change-rule",
        "remove-rule",
        "raise-level",
        "clear-levels",
        "add-operation",
        "replace-operation",
        "remove-operation",
    ],
)
def test_one_change_waits_and_then_changes_only_its_part(
    monkeypatch: pytest.MonkeyPatch, path: str, fields: dict[str, Any], part: str, after: Any
) -> None:
    _store_tenant_policy(_TENANT_A, _FULL)
    _store_tenant_policy(_TENANT_B, _FULL)
    with _admin(monkeypatch) as (client, csrf):
        preview = _post(client, csrf, path, {**fields, **_based_on()})
        assert "data-policy-file-mistake" not in preview, preview
        assert "Ask to apply" in preview and "<b>all</b>" not in preview
        assert _approval_requests() == []
        asked = _import(client, csrf, _hidden(preview))
        assert "data-policy-file-requested" in asked, asked
        (request,) = _approval_requests()
        assert (request.tenant_id, request.status) == (_TENANT_A, "pending")
        assert _document() == _FULL
        approved = client.post(
            f"/ui/approvals/{request.id}/approve",
            headers=_edit_headers(csrf),
            data={"reason": "checked"},
        )
    assert approved.status_code == 200, approved.text
    stored = _document()
    assert stored[part] == after
    assert _without(stored, part) == _without(_FULL, part)
    (other,) = _stored(TenantPolicy, _TENANT_B)
    assert other.document == _FULL
    assert len(_stored(PolicyRevision, _TENANT_A)) == 1


def test_an_admin_uses_the_forms_of_the_page_in_a_tenant_with_no_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Page, "Add a rule", preview, ask: each step uses only the fields the page gave."""
    with _admin(monkeypatch) as (client, _csrf):
        page = _open(client, "/ui/policy")
        form = _open(client, _FORM)
        form.ids |= page.ids
        add = _form(form, _RULE, "add")
        assert f'value="{_INSLIM}"' in form.text
        add.fields.update(connector_scope="every", roles="Admin")
        del add.fields["connectors"]
        preview = _submit(client, form, add, {"name": "first", "up_to": "caution"})
        asked = _submit(client, preview, preview.form(_IMPORT))
        levels = _submit(
            client, page, _form(page, _APPROVALS, "levels"), {"destructive": "Platform Admin"}
        )
    assert 'data-policy-loosens="runs_at_once"' in preview.text
    assert preview.text.index("data-policy-loosening") < preview.text.index("data-policy-file-diff")
    assert "data-policy-file-requested" in asked.text
    assert "data-policy-loosens-nothing" in levels.text
    assert levels.form(_IMPORT).target == "#policy-approvals-result"


def test_a_lower_approver_role_is_shown_first_as_loosening(monkeypatch: pytest.MonkeyPatch) -> None:
    _store_tenant_policy(_TENANT_A, _FULL)
    with _admin(monkeypatch) as (client, csrf):
        preview = _post(client, csrf, _APPROVALS, {"action": "levels", **_NO_LEVELS, **_based_on()})
    sentence = "An Operator may approve a dangerous call. Today it needs an Admin."
    assert 0 < preview.index(sentence) < preview.index("data-policy-file-diff")


def test_the_same_values_change_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _store_tenant_policy(_TENANT_A, _FULL)
    with _admin(monkeypatch) as (client, csrf):
        page = _open(client, "/ui/policy")
        form = client.get(_FORM, params={"rule": "robots"}).text
        same_rule = _post(
            client,
            csrf,
            _RULE,
            {
                "action": "change",
                "rule": "robots",
                **{key: _ROBOTS[key] for key in ("name", "caller", "roles", "up_to")},
                "connector_scope": "every",
                **_based_on(),
            },
        )
        levels = {"action": "levels", **_NO_LEVELS, "dangerous": "Admin", **_based_on()}
        same_levels = _post(client, csrf, _APPROVALS, levels)
    assert 'name="caller" value="service_agent" data-limit="safe" checked' in form
    assert 'name="roles" value="Operator" checked' in form
    assert 'value="Admin" selected>Admin or higher' in page.text
    for answer in (same_rule, same_levels):
        assert "This is what the policy says now." in answer
        assert "data-policy-file-import" not in answer


# --- Who may use the forms -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "login"),
    [
        (TenantRole.OPERATOR, {"sub": _OP_OPERATOR}),
        (TenantRole.READ_ONLY, {"sub": _OP_OPERATOR}),
        (TenantRole.TENANT_ADMIN, {"principal_kind": "service"}),
        (TenantRole.TENANT_ADMIN, {"principal_kind": "service", "platform_admin": True}),
        (TenantRole.TENANT_ADMIN, {"principal_kind": "agent"}),
    ],
    ids=["operator", "reader", "service", "service-platform", "agent"],
)
def test_everyone_but_a_person_who_is_an_admin_gets_403_and_no_form(
    role: TenantRole, login: dict[str, Any]
) -> None:
    """Also with the fields of a real preview of an Admin."""
    _store_tenant_policy(_TENANT_A, _FULL)
    with pytest.MonkeyPatch.context() as patch, _admin(patch) as (client, csrf):
        signed = _hidden(_post(client, csrf, _RULE, {**_RULE_ADD, **_based_on()}))
    assert signed["preview_mac"]
    with pytest.MonkeyPatch.context() as patch, _signed_in(patch, role, **login) as (client, csrf):
        page = client.get("/ui/policy")
        answers = [client.get(_FORM), client.get(_FORM, params={"rule": "helper"})]
        for path, fields in (
            (_RULE, {**_RULE_ADD, **_based_on()}),
            (_RULE, {"action": "change", "rule": "helper"}),
            (_RULE, {"action": "remove", "rule": "helper", **_based_on()}),
            (_APPROVALS, {**_LEVELS, **_based_on()}),
            (_APPROVALS, {**_OPERATION, **_based_on()}),
            (_APPROVALS, {}),
            (_IMPORT, signed),
        ):
            answers.append(client.post(path, headers=_edit_headers(csrf), data=fields))
    assert [answer.status_code for answer in answers] == [403] * len(answers)
    # A service login with the Admin role reads the page; it gets no form that changes the policy.
    assert page.status_code in (200, 403)
    for form in (_FORM, _RULE, _APPROVALS, "/ui/policy/file/preview", "/ui/policy/limits/preview"):
        assert form not in page.text
    if page.status_code == 200:
        assert "data-policy-read-only" in page.text
        assert 'data-policy-operation-rule="inslim.vm.restart"' in page.text
    assert _approval_requests() == []
    assert _document() == _FULL


def test_an_admin_sees_and_changes_only_the_own_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    _store_tenant_policy(_TENANT_A, _FULL)
    with _admin(monkeypatch, tenant_id=_TENANT_B) as (client, csrf):
        page = client.get("/ui/policy").text
        form = client.get(_FORM, params={"rule": "helper"}).text
        remove = {"action": "remove", "rule": "helper"}
        with_hash_of_a = _post(client, csrf, _RULE, {**remove, **_based_on()})
        own_hash = _post(client, csrf, _RULE, {**remove, **_based_on({})})
    assert 'data-policy-agent-rule="helper"' not in page
    assert "inslim.vm.restart" not in page
    for answer in (form, own_hash):
        assert NO_SUCH_RULE in answer
    assert CHANGED_SINCE_PAGE in with_hash_of_a
    assert _document() == _FULL


# --- A drafted change is tried out before anybody asks for it -------------------------------

_EXPLAIN = "/ui/policy/explain"
_CALL = {"connector_id": _INSLIM, "op_id": "inslim.vm.restart", "via": "token"}


def test_a_drafted_rule_is_simulated_and_nothing_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _change_install({**_INSTALL, "approvals": {}})
    with _admin(monkeypatch) as (client, _csrf):
        page = _open(client, "/ui/policy")
        form = _open(client, _FORM)
        form.ids |= page.ids
        add = _form(form, _RULE, "add")
        add.fields.update(connector_scope="every", roles="Admin")
        del add.fields["connectors"]
        preview = _submit(client, form, add, {"name": "first", "up_to": "caution"})
        answer = _submit(client, preview, preview.form(_EXPLAIN), _CALL)
        web = _submit(client, preview, preview.form(_EXPLAIN), {**_CALL, "via": "web"})
    assert preview.form(_EXPLAIN).target == "#policy-rule-result-explain-result"
    said = "a personal agent with the role Admin runs up to caution on every connector."
    assert said in preview.text
    assert "This change changes the answer: wait now, run with this change." in answer.text
    assert "the file" not in answer.text
    assert 'data-policy-explain-change="none"' in web.text
    assert _approval_requests() == []
    assert _stored(TenantPolicy, _TENANT_A) == []


@pytest.mark.parametrize(
    ("fields", "says"),
    [
        ({"file_b64": ""}, "data-policy-explain-error"),
        ({"file_b64": "%%%"}, "Choose a policy file first."),
        ({"file_b64": "cG9saWN5OiB2MQp6ejogMQo="}, "data-policy-explain-mistake"),
        ({"file_b64": "cG9saWN5OiB2MQo=", "file": "x"}, "data-policy-explain-error"),
    ],
    ids=["empty", "no-base64", "mistake", "two-files"],
)
def test_a_broken_draft_gives_no_answer(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, str], says: str
) -> None:
    with _admin(monkeypatch) as (client, csrf):
        answer = _post(client, csrf, _EXPLAIN, {**_CALL, **fields})
    assert says in answer
    assert "data-policy-explain-answer" not in answer
    assert "data-policy-explain-with-file" not in answer


def test_a_draft_that_is_too_large_is_refused_before_it_is_decoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoded: list[int] = []
    real = base64.b64decode

    def record(text: str, **options: Any) -> bytes:
        decoded.append(len(text))
        return real(text, **options)

    monkeypatch.setattr(edit.base64, "b64decode", record)
    largest = base64.b64encode(b"#" * MAX_POLICY_BYTES).decode()
    assert edit._previewed_file(FormData({"file_b64": largest})) == b"#" * MAX_POLICY_BYTES
    assert decoded == [len(largest)]
    # One byte more has the same length in base64, so only decoding can tell.
    one_more = base64.b64encode(b"#" * (MAX_POLICY_BYTES + 1)).decode()
    assert edit._previewed_file(FormData({"file_b64": one_more})) == edit._TOO_LARGE
    decoded.clear()
    for text in (largest + "AAAA", "%" * (len(largest) + 1)):
        assert edit._previewed_file(FormData({"file_b64": text})) == edit._TOO_LARGE
    assert decoded == []


def test_a_draft_is_simulated_with_the_operations_of_the_own_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_own_operations()
    with _admin(monkeypatch, tenant_id=_TENANT_B) as (client, csrf):
        preview = _post(client, csrf, _RULE, {**_RULE_ADD, **_based_on({})})
        draft = {"file_b64": _hidden(preview)["file_b64"], "via": "token"}
        mine, theirs = (
            _post(client, csrf, _EXPLAIN, {**draft, "connector_id": c, "op_id": f"GET:/{i}"})
            for c, i in (("mine-1", "mine"), ("theirs-1", "theirs"))
        )
    assert "data-policy-explain-answer" not in mine + theirs
    # Tenant B has its own operation and may ask about it; the one of tenant A is unknown.
    assert "target_required" in theirs and "target_required" not in mine


def test_the_rule_form_knows_the_outer_limit_of_each_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _admin(monkeypatch) as (client, _csrf):
        form = client.get(_FORM).text
        _change_install({"limits": _SECRET})
        damaged = client.get(_FORM).text
    assert 'value="personal_agent" data-limit="caution"' in form
    assert 'value="service_agent" data-limit="safe"' in form
    # A limit that cannot be read is the strictest one.
    assert damaged.count('data-limit="safe"') == 2
    assert _SECRET not in damaged


def test_a_platform_admin_changes_a_rule_of_the_tenant_they_work_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _signed_in(monkeypatch, TenantRole.OPERATOR, platform_admin=True) as (client, csrf):
        preview = _post(client, csrf, _RULE, {**_RULE_ADD, **_based_on({})})
        assert "data-policy-file-requested" in _import(client, csrf, _hidden(preview))
    (request,) = _approval_requests()
    assert request.tenant_id == _TENANT_A


def test_the_forms_need_the_csrf_token_and_the_tenant_of_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _admin(monkeypatch) as (client, csrf):
        for path, fields in ((_RULE, _RULE_ADD), (_APPROVALS, _LEVELS)):
            sent = {**fields, **_based_on({})}
            no_token = client.post(path, headers={"HX-Request": "true"}, data=sent)
            other_tenant = client.post(
                path, headers={**_edit_headers(csrf), "Meho-Tenant": str(_TENANT_B)}, data=sent
            )
            assert no_token.status_code == 403 and "csrf_token_invalid" in no_token.text
            assert other_tenant.status_code == 409, other_tenant.text


# --- Only the previewed change is asked for ------------------------------------------------


def test_a_changed_or_unsigned_request_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _store_tenant_policy(_TENANT_A, _FULL)
    with _admin(monkeypatch) as (client, csrf):
        fields = _hidden(_post(client, csrf, _RULE, {**_RULE_ADD, **_based_on()}))
        other = _hidden(_post(client, csrf, _APPROVALS, {**_LEVELS, **_based_on()}))
        changes = [
            {**fields, "file_b64": other["file_b64"]},
            {**fields, "plan_sha256": "0" * 64},
            {**fields, "plan_sha256": other["plan_sha256"]},
            {**fields, "based_on": "0" * 64},
            {**fields, "tenant_id": str(_TENANT_B)},
            {**fields, "preview_mac": other["preview_mac"]},
            *({k: v for k, v in fields.items() if k != gone} for gone in fields),
        ]
        for sent in changes:
            assert "data-policy-file-error" in _import(client, csrf, sent), sent
        assert _approval_requests() == []


def test_a_preview_of_another_session_is_refused() -> None:
    fields: dict[str, str] = {}
    for session in ("first", "second"):
        with pytest.MonkeyPatch.context() as patch, _admin(patch) as (client, csrf):
            if session == "first":
                fields = _hidden(_post(client, csrf, _RULE, {**_RULE_ADD, **_based_on({})}))
            else:
                assert "This is not the file of the preview" in _import(client, csrf, fields)
    assert _approval_requests() == []


def test_a_policy_that_changed_since_the_page_or_the_preview_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store_tenant_policy(_TENANT_A, _FULL)
    now = {**_FULL, "approvals": {"levels": {"dangerous": "Platform Admin"}}}
    with _admin(monkeypatch) as (client, csrf):
        fields = _hidden(_post(client, csrf, _RULE, {**_RULE_ADD, **_based_on()}))
        _change_policy(_TENANT_A, now)
        after_preview = _import(client, csrf, fields)
        after_page = [
            _post(client, csrf, path, {**sent, **_based_on()})
            for path, sent in (
                (_RULE, _RULE_ADD),
                (_RULE, {"action": "remove", "rule": "helper"}),
                (_APPROVALS, _LEVELS),
                (_APPROVALS, _OPERATION),
            )
        ]
        bad_hash = _post(client, csrf, _RULE, {**_RULE_ADD, "based_on": _SECRET})
    assert "changed after the preview" in after_preview
    for answer in (*after_page, bad_hash):
        assert CHANGED_SINCE_PAGE in answer
        assert "data-policy-file-import" not in answer
    assert _approval_requests() == []
    assert _document() == now


def test_with_no_fresh_sign_in_nothing_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    with _admin(monkeypatch, fresh_sign_in=False) as (client, csrf):
        preview = _post(client, csrf, _RULE, {**_RULE_ADD, **_based_on({})})
        assert "data-policy-file-sign-in" in _import(client, csrf, _hidden(preview))
    assert _approval_requests() == []


# --- Clear mistakes, the checks of an import, and secrets -------------------------------------


@pytest.mark.parametrize(
    ("path", "fields", "says"),
    [
        (_RULE, {**_RULE_ADD, "name": "Not A Name"}, "is not a rule name"),
        (_RULE, {**_RULE_ADD, "name": "helper"}, "already a rule with this name"),
        (
            _RULE,
            {**_RULE_ADD, "action": "change", "rule": "helper", "name": "robots"},
            "already a rule with this name",
        ),
        (_RULE, {**_RULE_ADD, "action": "change", "rule": _SECRET}, NO_SUCH_RULE),
        (_RULE, {"action": "remove", "rule": _SECRET}, NO_SUCH_RULE),
        (_RULE, {**_RULE_ADD, "caller": "person"}, "a person in the web console"),
        (_RULE, {**_RULE_ADD, "caller": _SECRET}, "is not a kind of caller"),
        (_RULE, {**_RULE_ADD, "roles": []}, "roles"),
        (_RULE, {**_RULE_ADD, "roles": [_SECRET]}, "names a role that does not exist"),
        (_RULE, {**_RULE_ADD, "up_to": "destructive"}, "always waits for a person"),
        (_RULE, {**_RULE_ADD, "up_to": ["safe", "caution"]}, "The form is not complete"),
        (_RULE, {**_RULE_ADD, "up_to": "dangerous"}, "is above the outer limit"),
        (_RULE, {**_RULE_ADD, "connectors": []}, "Choose at least one connector"),
        (_RULE, {**_RULE_ADD, "connector_scope": "every"}, "Choose one of the two"),
        (_RULE, {**_RULE_ADD, "connectors": [_SECRET]}, "Choose the connectors from the list"),
        (_RULE, {**_RULE_ADD, "action": _SECRET}, "The form is not complete"),
        (_RULE, {}, "The form is not complete"),
        (_APPROVALS, {**_LEVELS, "dangerous": _SECRET}, "Choose a role from the list"),
        (_APPROVALS, {**_LEVELS, "destructive": "Operator"}, "lower than the default"),
        (_APPROVALS, {**_LEVELS, "caution": "Operator"}, "lower than the install"),
        (_APPROVALS, {"action": "levels", "safe": ""}, "The form is not complete"),
        (_APPROVALS, {**_OPERATION, "op_id": _SECRET}, "no operation with this id"),
        (_APPROVALS, {**_OPERATION, "approver": "Reader"}, "Choose who approves"),
        (_APPROVALS, {**_OPERATION, "preview": _SECRET}, "The form is not complete"),
        (_APPROVALS, {**_OPERATION, "preview": ["yes", "yes"]}, "The form is not complete"),
        (_APPROVALS, {"action": "remove_operation", "op_id": _SECRET}, "has no such rule"),
        (_APPROVALS, {}, "The form is not complete"),
    ],
)
def test_a_mistake_is_named_and_no_sent_value_is_shown_or_stored(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    path: str,
    fields: dict[str, Any],
    says: str,
) -> None:
    _store_tenant_policy(_TENANT_A, _FULL)
    caplog.set_level(logging.DEBUG)
    with _admin(monkeypatch) as (client, csrf), capture_logs() as logs:
        answer = _post(client, csrf, path, {**fields, **_based_on()})
    assert says in answer, answer
    assert "data-policy-file-import" not in answer
    assert _approval_requests() == []
    audit = [
        {column.name: getattr(row, column.name) for column in AuditLog.__table__.columns}
        for row in _stored(AuditLog, _TENANT_A)
    ]
    op_id = "policy.rule.preview" if path == _RULE else "policy.approvals.preview"
    assert op_id in {row["payload"].get("op_id") for row in audit}
    assert _SECRET not in "".join((answer, repr(logs), caplog.text, repr(audit)))


def test_the_picker_offers_the_connectors_of_this_tenant_that_are_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not one of another tenant, not one that is off; one that a stored rule names stays."""

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for op_id in ("inslim.vm.list", "inslim.vm.restart"):
                session.add(
                    TenantOperationSetting(
                        tenant_id=_TENANT_A,
                        product="inslim",
                        version="1.x",
                        impl_id="inslim",
                        op_id=op_id,
                        enabled=False,
                        set_by_sub="seed",
                        set_at=datetime.now(UTC),
                    )
                )

    _seed_own_operations()
    _run(_seed())
    _store_tenant_policy(_TENANT_A, _FULL)
    change = {**_RULE_ADD, "action": "change", "rule": "helper", "name": "helper"}
    with _admin(monkeypatch) as (client, csrf):
        new = client.get(_FORM).text
        old = client.get(_FORM, params={"rule": "helper"}).text
        add_off = _post(client, csrf, _RULE, {**_RULE_ADD, **_based_on()})
        add_theirs = _post(
            client, csrf, _RULE, {**_RULE_ADD, "connectors": ["theirs-1"], **_based_on()}
        )
        keep = _post(client, csrf, _RULE, {**change, **_based_on()})
    assert 'value="mine-1"' in new
    assert "theirs-1" not in new + old + add_theirs
    assert _INSLIM not in new
    assert f'value="{_INSLIM}" checked' in old and "not in this tenant now" in old
    for refused in (add_off, add_theirs):
        assert "Choose the connectors from the list" in refused
    assert "data-policy-file-import" in keep


def test_an_operation_of_another_tenant_is_unknown_here(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_own_operations()
    _store_tenant_policy(_TENANT_A, _FULL)
    with _admin(monkeypatch) as (client, csrf):
        mine, theirs = (
            _post(client, csrf, _APPROVALS, {**_OPERATION, "op_id": op_id, **_based_on()})
            for op_id in ("GET:/mine", "GET:/theirs")
        )
    assert "data-policy-file-import" in mine, mine
    assert _UNKNOWN_OPERATION in theirs, theirs
    assert "data-policy-file-import" not in theirs and "GET:/theirs" not in theirs
    assert _approval_requests() == []


def test_a_rule_that_loses_its_last_connector_never_becomes_a_rule_for_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store_tenant_policy(_TENANT_A, _FULL)
    change = {**_RULE_ADD, "action": "change", "rule": "helper", "name": "helper", "connectors": []}
    with _admin(monkeypatch) as (client, csrf):
        answer = _post(client, csrf, _RULE, {**change, **_based_on()})
    assert "Choose at least one connector" in answer, answer
    assert "data-policy-file-import" not in answer
    assert _approval_requests() == []
    assert _document() == _FULL


@pytest.mark.parametrize("name", _UNREADABLE)
def test_a_stored_policy_that_cannot_be_read_is_never_counted_as_empty(name: str) -> None:
    row = TenantPolicy(tenant_id=_TENANT_A, document=_UNREADABLE[name], set_by_sub="seed")
    with pytest.raises(TenantPolicyNotReadableError) as refused:
        readable_tenant_document(row)
    assert _SECRET not in str(refused.value)
    assert refused.value.__cause__ is None


@pytest.mark.parametrize("name", ["list", "unknown part", "agents rule", "approvals role"])
def test_an_unreadable_policy_stays_as_stored_and_leaks_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    """The policy breaks after the preview: no form, no request, no stored value shown."""
    _store_tenant_policy(_TENANT_A, _FULL)
    caplog.set_level(logging.DEBUG)
    with _admin(monkeypatch) as (client, csrf), capture_logs() as logs:
        fields = _hidden(_post(client, csrf, _RULE, {**_RULE_ADD, **_based_on()}))
        _change_policy(_TENANT_A, _UNREADABLE[name])
        page = client.get("/ui/policy")
        asked = _import(client, csrf, fields)
        answers = [client.get(_FORM).text]
        # Also with the hash of the empty policy, as if the tenant had none.
        for based_on in (_based_on(), _based_on({})):
            answers.append(_post(client, csrf, _RULE, {**_RULE_ADD, **based_on}))
            answers.append(_post(client, csrf, _APPROVALS, {**_LEVELS, **based_on}))
    assert page.status_code == 200, page.text
    assert "data-policy-tenant-edit-error" in page.text
    assert "data-policy-approvals-error" in page.text
    assert _FORM not in page.text and _APPROVALS not in page.text
    assert "data-policy-file-error" in asked
    for answer in answers:
        assert TENANT_POLICY_NOT_READABLE.split(",")[0] in answer
        assert "data-policy-file-import" not in answer
    assert _approval_requests() == []
    assert _document() == _UNREADABLE[name]
    audit = [row.payload for row in _stored(AuditLog, _TENANT_A)]
    assert _SECRET not in "".join(
        (page.text, asked, *answers, repr(logs), caplog.text, repr(audit))
    )


@pytest.mark.parametrize(
    "stored",
    [
        {**_INSTALL, "approvals": {"levels": {"dangerous": _SECRET}}},
        {**_INSTALL, "zzunknown": _SECRET},
        {**_INSTALL, "agents": [{"caller": _SECRET}]},
        {**_INSTALL, "agents": [_SECRET]},
        {**_INSTALL, "agents": [_ROBOTS]},
        {**_INSTALL, "limits": {"personal_agent": _SECRET}},
        {**_INSTALL, "limits": [_SECRET]},
        {**_INSTALL, "taxonomy": {"categories": [f"{_SECRET} with spaces"]}},
        {**_INSTALL, "taxonomy": {"categories": {_SECRET: "x"}}},
        {**_INSTALL, "taxonomy": {"categories": 7, "default": _SECRET}},
        None,
        False,
        0,
        [],
        {},
        _SECRET,
        [_SECRET],
    ],
    ids=[
        "approvals",
        "unknown part",
        "agents rule",
        "agents text",
        "agents of a tenant",
        "limits level",
        "limits list",
        "category name",
        "categories map",
        "categories number",
        "null",
        "false",
        "zero",
        "list",
        "empty map",
        "text",
        "list of text",
    ],
)
def test_unreadable_approvals_of_the_install_offer_no_form_and_no_change(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, stored: Any
) -> None:
    """MEHO does not know who approves, so it never shows the default role."""
    _change_install(stored)
    caplog.set_level(logging.DEBUG)
    with _admin(monkeypatch) as (client, csrf), capture_logs() as logs:
        page = client.get("/ui/policy")
        answers = [
            _post(client, csrf, path, {**fields, **_based_on({})})
            for path, fields in (
                (_APPROVALS, _LEVELS),
                (_APPROVALS, _OPERATION),
                (_RULE, _RULE_ADD),
            )
        ]
        file = client.post(
            "/ui/policy/file/preview",
            headers=_edit_headers(csrf),
            **_upload("policy: v1\nclassifications: []\ndescription: made up\n"),
        )
    assert page.status_code == 200, page.text
    assert "MEHO cannot read the whole stored policy of the install" in page.text
    assert _APPROVALS not in page.text
    assert "Operator or higher" not in page.text
    for answer in answers:
        assert INSTALL_POLICY_UNREADABLE in answer
        assert "data-policy-file-import" not in answer
    assert file.status_code == 200, file.text
    # Also a whole file is refused, not checked against the defaults.
    assert INSTALL_POLICY_UNREADABLE in file.text
    assert "data-policy-file-import" not in file.text
    assert _approval_requests() == []
    assert _stored(TenantPolicy, _TENANT_A) == []
    audit = [row.payload for row in _stored(AuditLog, _TENANT_A)]
    assert _SECRET not in "".join(
        (page.text, file.text, *answers, repr(logs), caplog.text, repr(audit))
    )


# --- The page, and the change itself --------------------------------------------------------


def test_the_page_says_where_each_setting_lives(monkeypatch: pytest.MonkeyPatch) -> None:
    with _admin(monkeypatch) as (client, _csrf):
        page = _open(client, "/ui/policy")
        assert "Where does each setting live?" in page.text
        for link in ("/ui/grants", "/ui/connectors", "/ui/connectors/registry"):
            assert link in page.links
            assert client.get(link).status_code == 200


def test_a_change_leaves_its_input_and_every_other_part_alone() -> None:
    before = copy.deepcopy(_FULL)
    rule = {**_ROBOTS, "name": "third"}
    entry = {"op_id": "kb.create", "approver": "Admin", "preview": False}
    changed = {
        "agents": [
            with_rule(_FULL, rule, replaces=None, connectors=()),
            with_rule(_FULL, rule, replaces="helper", connectors=()),
            without_rule(_FULL, "robots"),
        ],
        "approvals": [
            with_approver_levels(_FULL, {"dangerous": "", "caution": "Admin"}),
            with_operation(_FULL, entry),
            without_operation(_FULL, "inslim.vm.restart"),
        ],
    }
    for part, documents in changed.items():
        for document in documents:
            assert document[part] != _FULL[part]
            assert canonical_sha256(_without(document, part)) == canonical_sha256(
                _without(_FULL, part)
            )
    assert before == _FULL
    # The last rule goes: the part goes too, and an empty policy stays an empty policy.
    assert with_approver_levels({}, _NO_LEVELS) == {}
    assert without_rule({"agents": [_HELPER]}, "helper") == {}
    with pytest.raises(PolicyEditError):
        without_rule({}, "helper")
