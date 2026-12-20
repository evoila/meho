# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The role of the login that asked, read when its approved call runs.

The agent's own wait (:mod:`meho_backplane.agent.approval_wait`) runs an
approved call with the login object of the ask. Its role is the role of the
token it had then. Right before the run, MEHO reads the login's role as it
is now from its own sign-in realm, with the Keycloak admin client:

* A person (also a person whose hosted agent run asked): their role
  groups, the way sign-in gives them
  (:func:`~meho_backplane.operations.approver_role_now.realm_role_of`).
* An agent, service or runner login: its Keycloak client, found by the
  client id of the token. A turned-off or missing client has no role. A
  fixed ``tenant_role`` claim of the client gives the role, unless a fixed
  ``tenant_id`` claim names another tenant. A client with no fixed role
  takes the role of its service account user, read like a person's. A
  client with both a fixed role and another way to fill the claim has no
  role, as MEHO cannot tell which one the token has.

A Reader, and a login with no role in the tenant, is refused with the
Reader refusal (``insufficient_role``): nothing runs. A read that fails or
is too slow refuses too (``requester_role_not_read``). Each refusal ends
the request like the block check (:func:`refuse_resume_if_asker_role_dropped`).
With no admin client set up the role is not read and the role of the token
counts; MEHO warns once at start
(:func:`~meho_backplane.operations.approver_role_now.warn_if_role_is_not_read`).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import quote

import structlog

from meho_backplane.auth.keycloak_admin import (
    KeycloakAdminClient,
    KeycloakAdminError,
    KeycloakAdminNotConfiguredError,
    KeycloakForbiddenError,
)
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors import OperationResult
from meho_backplane.operations.approval_parent_check import earlier_step_sent
from meho_backplane.operations.approver_role_now import realm_role_of
from meho_backplane.operations.deny_reasons import INSUFFICIENT_ROLE
from meho_backplane.operations.role_floors import READER_CHANGE_SENTENCE
from meho_backplane.operations.uncertain_outcome import UNCERTAIN_ADVICE, UNCERTAIN_OUTCOME
from meho_backplane.settings import Settings, get_settings

if TYPE_CHECKING:
    from meho_backplane.db.models import ApprovalRequest

__all__ = [
    "ROLE_NOT_READ_CODE",
    "RequesterRoleNotReadError",
    "refuse_resume_if_asker_role_dropped",
    "requester_role_now",
]

_log = structlog.get_logger(__name__)

#: The whole read gives up after this many seconds.
_READ_TIMEOUT_S: Final[float] = 2.5

#: The code of the refusal when the role cannot be read.
ROLE_NOT_READ_CODE: Final[str] = "requester_role_not_read"

_ROLE_NOT_READ_TEXT: Final[str] = (
    "MEHO cannot read the role of the login that asked, so the approved call did not run. "
    "Ask again."
)

_FIXED_CLAIM: Final[str] = "oidc-hardcoded-claim-mapper"

#: The roles that may not run an approved call: Reader, and no role.
_REFUSED: Final[frozenset[str | None]] = frozenset({None, "Reader"})


class RequesterRoleNotReadError(Exception):
    """MEHO could not read the role of the login that asked."""


def _check_status(status: int, what: str) -> None:
    if status == 403:
        raise KeycloakForbiddenError(f"Keycloak refused to read {what}: HTTP 403")
    if status != 200:
        raise KeycloakAdminError(f"Keycloak could not read {what}: HTTP {status}")


def _claim_values(client: dict[str, Any], claim: str) -> tuple[list[str], bool]:
    """The fixed values of *claim* in the client's mappers, and whether another mapper fills it."""
    fixed: list[str] = []
    other = False
    for mapper in client.get("protocolMappers") or []:
        config = mapper.get("config") if isinstance(mapper, dict) else None
        if not isinstance(config, dict) or config.get("claim.name") != claim:
            continue
        value = config.get("claim.value")
        if mapper.get("protocolMapper") == _FIXED_CLAIM and isinstance(value, str):
            fixed.append(value.strip())
        else:
            other = True
    return fixed, other


def _fixed_role(
    fixed_roles: list[str], fixed_tenants: list[str], tenant_id: uuid.UUID
) -> str | None:
    """The role of a client's fixed claims, in the approve rule's words; ``None``: no role."""
    from meho_backplane.operations.approval_queue import approver_role_of

    if len(set(fixed_roles)) != 1:
        return None
    try:
        role = TenantRole(fixed_roles[0])
        if any(uuid.UUID(value) != tenant_id for value in fixed_tenants):
            return None
    except ValueError:
        return None
    return approver_role_of(role, platform_admin=False)


async def _client_role(
    kc: KeycloakAdminClient, settings: Settings, client_id: str | None, tenant_id: uuid.UUID
) -> str | None:
    """The role in *tenant_id* that sign-in gives the client *client_id*."""
    if not client_id:
        return None
    status, body = await kc.read("/clients", {"clientId": client_id})
    _check_status(status, "the client")
    if not isinstance(body, list):
        raise KeycloakAdminError("Keycloak answered the clients with no list")
    found = [c for c in body if isinstance(c, dict) and c.get("clientId") == client_id]
    if len(found) > 1:
        raise KeycloakAdminError("Keycloak has more than one client with this client id")
    if not found or found[0].get("enabled") is not True:
        return None
    client = found[0]
    roles, other_roles = _claim_values(client, settings.jwt_tenant_role_claim_name)
    tenants, _ = _claim_values(client, settings.jwt_tenant_claim_name)
    if roles:
        return None if other_roles else _fixed_role(roles, tenants, tenant_id)
    if client.get("serviceAccountsEnabled") is not True or not isinstance(client.get("id"), str):
        return None
    status, user = await kc.read(f"/clients/{quote(client['id'], safe='')}/service-account-user")
    if status == 404:
        return None
    _check_status(status, "the service account of the client")
    if not isinstance(user, dict) or not isinstance(user.get("id"), str) or not user["id"]:
        raise KeycloakAdminError("Keycloak answered the service account with no id")
    return (await realm_role_of(kc, settings, user["id"], tenant_id)).role


async def requester_role_now(operator: Operator) -> str | None:
    """The role of the login *operator* in its tenant now, in the approve rule's words.

    ``None`` means no role. Raises :class:`RequesterRoleNotReadError` when
    the read fails or is too slow, and
    :class:`~meho_backplane.auth.keycloak_admin.KeycloakAdminNotConfiguredError`
    when no admin client is set up.
    """
    settings = get_settings()
    kc = KeycloakAdminClient.from_settings(settings)
    try:
        async with asyncio.timeout(_READ_TIMEOUT_S), kc:
            if operator.principal_kind is PrincipalKind.USER:
                answer = await realm_role_of(kc, settings, operator.sub, operator.tenant_id)
                return answer.role
            return await _client_role(kc, settings, operator.client_id, operator.tenant_id)
    except Exception as exc:
        reason = "too_slow" if isinstance(exc, TimeoutError) else type(exc).__name__
        _log.warning("approved_run_requester_role_not_read", reason=reason)
        raise RequesterRoleNotReadError(reason) from exc


def _refusal(
    request: ApprovalRequest, code: str, text: str, status: Literal["denied", "error"]
) -> OperationResult:
    outcome: dict[str, object] = {"execution_outcome": "not_started"}
    if earlier_step_sent(request):
        text = f"{text} A part of the operation may have run. {UNCERTAIN_ADVICE}"
        outcome = {
            "execution_outcome": UNCERTAIN_OUTCOME,
            "retry": False,
            "remediation": UNCERTAIN_ADVICE,
        }
    return OperationResult(
        status=status,
        op_id=request.op_id,
        error=f"{code}: {text}",
        duration_ms=0.0,
        extras={"error_code": code, "reason_code": code, "reason": text, **outcome},
    )


async def refuse_resume_if_asker_role_dropped(
    operator: Operator, request: ApprovalRequest
) -> OperationResult | None:
    """Refuse the agent's wait when the login that asked has no role to run the call now.

    *operator* is the login that asked. Returns ``None`` when its role now
    is Operator or higher, or when no admin client is set up. Otherwise
    nothing runs, and the refusal is recorded like the block check's
    (:func:`~meho_backplane.operations.approval_queue.refuse_resume_if_asker_blocked`):
    the claim is taken, so the request never runs later, the stored run
    input is deleted, one audit row (``reason_code``) records it, and the
    refusal is the stored run result.
    """
    from meho_backplane.operations.approval_queue import _refuse_resume

    try:
        role = await requester_role_now(operator)
    except KeycloakAdminNotConfiguredError:
        return None
    except RequesterRoleNotReadError:
        refusal = _refusal(request, ROLE_NOT_READ_CODE, _ROLE_NOT_READ_TEXT, "error")
    else:
        if role not in _REFUSED:
            return None
        refusal = _refusal(request, INSUFFICIENT_ROLE, READER_CHANGE_SENTENCE, "denied")
    code = str((refusal.extras or {})["reason_code"])
    return await _refuse_resume(operator, request, refusal, audit_payload={"reason_code": code})
