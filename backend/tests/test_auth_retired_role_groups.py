# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The retired groups MEHO-SA-Operators and MEHO-Approvers give no access.

* A login whose role can only come from a retired group is refused with
  ``401 retired_role_group``, and the message names the group. This holds
  in both token forms (with the tenant list ``meho_tenants`` and without
  it), for a sub-group, and for a machine login.
* In a login with several tenants, a retired group takes away only its own
  tenant.
* A policy file that names an old group kind is refused.
* The ``approver`` claim gives no approval right and no approvals pages in
  any token form. Such a login reads like a Reader.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from meho_backplane.auth.current_tenant import select_current_tenant
from meho_backplane.auth.jwt import _operator_from_claims
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.rbac import require_approvals_access
from meho_backplane.operations.approval_queue import ApprovePolicy
from meho_backplane.operations.approval_rights import approve_right
from meho_backplane.policy.document import parse_policy_file
from meho_backplane.settings import get_settings
from meho_backplane.web_push.recipients import login_facts_for
from tests.test_approval_group_rules import _OTHER, _REQUESTER, _person
from tests.test_approval_rights import _row

_TENANT = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_OTHER_T = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    for name in ("JWT_ROLE_GROUPS",):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _login(claims: dict[str, Any]) -> Operator:
    base: dict[str, Any] = {"sub": "person-1"}
    base.update(claims)
    return _operator_from_claims(base, "raw.jwt.token", get_settings())


def _flat(role: str, groups: Any, **extra: Any) -> dict[str, Any]:
    return {"tenant_id": str(_TENANT), "tenant_role": role, "groups": groups, **extra}


def _refusal(claims: dict[str, Any]) -> str:
    """The 401 text of a refused login."""
    with pytest.raises(HTTPException) as refused:
        _login(claims)
    assert refused.value.status_code == 401
    return str(refused.value.detail)


_SA_ENTRY = f"{_TENANT}:lab-a:SA-Operators"
_APPROVERS_ENTRY = f"{_TENANT}:lab-a:Approvers"


@pytest.mark.parametrize(
    ("claims", "named"),
    [
        pytest.param(_flat("operator", ["MEHO-SA-Operators"]), "MEHO-SA-Operators", id="sa"),
        pytest.param(_flat("read_only", ["MEHO-Approvers"]), "MEHO-Approvers", id="approvers"),
        pytest.param(_flat("operator", ["/meho-sa-operators"]), "meho-sa-operators", id="path"),
        pytest.param(
            _flat("operator", ["/MEHO-SA-Operators/Network"]),
            "MEHO-SA-Operators/Network",
            id="sub-group",
        ),
        pytest.param(
            _flat("tenant_admin", ["MEHO-Admins", "MEHO-Approvers"]),
            "MEHO-Approvers",
            id="next-to-a-role-group",
        ),
        pytest.param(
            _flat("operator", [None, 42, "MEHO-SA-Operators"]), "MEHO-SA-Operators", id="bad-items"
        ),
        pytest.param(_flat("operator", "MEHO-SA-Operators"), "MEHO-SA-Operators", id="one-text"),
        pytest.param({"meho_tenants": [_SA_ENTRY]}, _SA_ENTRY, id="list-sa"),
        pytest.param({"meho_tenants": [_APPROVERS_ENTRY]}, _APPROVERS_ENTRY, id="list-approvers"),
        pytest.param({"meho_tenants": _SA_ENTRY}, _SA_ENTRY, id="list-is-one-text"),
        # The flat claims next to the list hold the role of the retired group.
        pytest.param(
            _flat("operator", ["some-team"], meho_tenants=[_SA_ENTRY]),
            _SA_ENTRY,
            id="list-with-flat-claims",
        ),
        pytest.param(
            {"meho_tenants": [_SA_ENTRY], "platform_admin": True}, _SA_ENTRY, id="platform-admin"
        ),
    ],
)
def test_a_login_from_a_retired_group_is_refused(claims: dict[str, Any], named: str) -> None:
    detail = _refusal(claims)

    assert detail.startswith("retired_role_group: ")
    assert f"({named})" in detail
    assert "MEHO-Readers, MEHO-Operators or MEHO-Admins" in detail


@pytest.mark.parametrize("kind", ["agent", "service", "runner"])
def test_a_machine_login_from_a_retired_group_is_refused(kind: str) -> None:
    claims = _flat("operator", ["MEHO-SA-Operators"], principal_kind=kind, runner_id=str(_OTHER_T))

    assert _refusal(claims).startswith("retired_role_group: ")


@pytest.mark.parametrize(
    "groups",
    [
        None,
        [],
        {"MEHO-SA-Operators": True},
        ["MEHO-SA-Operators-old"],
        ["/directory/MEHO-Approvers"],
        ["storage-approvers"],
        ["MEHO-Operators", "Staff"],
    ],
)
def test_other_groups_still_sign_in(groups: Any) -> None:
    assert _login(_flat("operator", groups)).tenant_role is TenantRole.OPERATOR


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["SA-Operators", "Approvers"])
async def test_a_retired_group_takes_away_only_its_own_tenant(kind: str) -> None:
    operator = _login({"meho_tenants": [f"{_TENANT}:lab-a:{kind}", f"{_OTHER_T}:lab-b:Operators"]})

    assert (operator.tenant_id, operator.tenant_role) == (_OTHER_T, TenantRole.OPERATOR)
    assert [entry.name for entry in operator.tenants] == ["lab-b"]
    in_b = await select_current_tenant(operator, "lab-b")
    assert in_b.tenant_id == _OTHER_T
    for wanted in ("lab-a", str(_TENANT)):
        with pytest.raises(HTTPException) as refused:
            await select_current_tenant(operator, wanted)
        assert refused.value.status_code == 403


def test_a_retired_group_next_to_a_role_group_of_the_same_tenant_is_refused() -> None:
    detail = _refusal({"meho_tenants": [f"{_TENANT}:lab-a:Operators", _SA_ENTRY]})

    assert detail.startswith("multiple_role_groups: ")
    assert _SA_ENTRY in detail


def test_old_kinds_stored_on_a_waiting_request_change_nothing() -> None:
    """A request from before the upgrade still names the kinds; the approve rule decides."""
    row = _row("caution")
    row.approver_roles = ["SA-Operators", "Approvers"]
    operator = _login({"sub": _OTHER, "meho_tenants": [f"{_TENANT}:lab-a:Operators"]})
    reader = _login({"sub": _OTHER, "meho_tenants": [f"{_TENANT}:lab-a:Readers"]})

    assert approve_right(operator, row, policy=ApprovePolicy()).may_approve is True
    assert approve_right(reader, row, policy=ApprovePolicy()).may_approve is False


#: Token forms that carry the ``approver`` claim. None of them gives a right.
_APPROVER_CLAIM_FORMS: dict[str, dict[str, Any]] = {
    "flat, no groups claim": {"tenant_id": str(_TENANT), "tenant_role": "read_only"},
    "flat, a readers group": {
        "tenant_id": str(_TENANT),
        "tenant_role": "read_only",
        "groups": ["MEHO-Readers"],
    },
    "flat, a directory group": {
        "tenant_id": str(_TENANT),
        "tenant_role": "read_only",
        "groups": ["/directory/ops-approvers"],
    },
    "tenant list": {"meho_tenants": [f"{_TENANT}:lab-a:Readers"]},
}


def _claim_approver(form: str) -> Operator:
    """A login whose only approval right would come from the ``approver`` claim."""
    claims = {"sub": _OTHER, "approver": True, **_APPROVER_CLAIM_FORMS[form]}
    return _login(claims)


@pytest.mark.parametrize("form", list(_APPROVER_CLAIM_FORMS))
def test_the_approver_claim_gives_no_right_in_any_token_form(form: str) -> None:
    operator = _claim_approver(form)

    assert operator.tenant_role is TenantRole.READ_ONLY
    assert operator.approver is False
    assert approve_right(operator, _row("safe"), policy=ApprovePolicy()).may_approve is False
    with pytest.raises(HTTPException) as refused:
        require_approvals_access(operator)
    assert refused.value.status_code == 403


@pytest.mark.parametrize("form", list(_APPROVER_CLAIM_FORMS))
def test_the_approver_claim_stores_no_push_flag(form: str) -> None:
    assert login_facts_for(_claim_approver(form)).approver is False


def test_an_admin_approves_their_own_change_at_every_risk_level() -> None:
    admin = _person(_REQUESTER, role=TenantRole.TENANT_ADMIN)

    for level in ("safe", "caution", "dangerous", "destructive"):
        right = approve_right(admin, _row(level), policy=ApprovePolicy())
        assert right.may_approve is True, level
        assert right.self_approval is True, level


@pytest.mark.parametrize("kind", ["SA-Operators", "Approvers"])
def test_a_policy_file_with_an_old_kind_is_refused(kind: str) -> None:
    parsed = parse_policy_file(
        "policy: v1\n"
        "bindings:\n"
        "  - match: {group: /MEHO-Operators/Network}\n"
        f"    kind: {kind}\n"
        "    categories: [network]\n"
        "routing:\n"
        "  - match: {category: network}\n"
        f"    approvers: [{kind}, Admins]\n".encode()
    )

    assert parsed.model is None
    assert sorted(parsed.mistakes) == [
        "`bindings[0].kind` is not a group kind; use Readers, Operators, Admins.",
        (
            "`routing[0].approvers`: names a group kind that does not exist; use Readers, "
            "Operators, Admins."
        ),
    ]


def test_the_shipped_separated_duties_file_names_no_old_kind() -> None:
    path = (
        Path(__file__).resolve().parents[2] / "deploy" / "policy-profiles" / "separated-duties.yaml"
    )
    text = path.read_text()

    assert "SA-Operators" not in text
    assert "Approvers" not in text
