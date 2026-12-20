# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The role of the login that asked, read when its approved call runs.

An approved call runs with the role the login that asked had when it asked:
the role of its token then, kept on the request. Right before every run
(the agent's own wait, the run after an approve in the console, the CLI or
REST, and a re-run), MEHO reads the login's role as it is now from its own
sign-in realm, with the Keycloak admin client
(:func:`asker_role_now`). Who asked comes from the request, not from the
login that runs it:

* A person (also a person whose hosted agent run asked): their role
  groups, the way sign-in gives them
  (:func:`~meho_backplane.operations.approver_role_now.realm_role_of`).
* An agent, service or runner login: its Keycloak client, found by the
  client id the request recorded. A turned-off or missing client has no
  role. A fixed ``tenant_role`` claim of the client gives the role only
  with a fixed ``tenant_id`` claim of this tenant. A client with no fixed
  role takes the role of its service account user, read like a person's,
  but never as a platform admin, as sign-in never makes a machine login
  one. A client with a fixed value and another way to fill the same claim
  has no role, as MEHO cannot tell which one the token has. A mapper that
  is kept out of the access token does not count.

A Reader, a login with no role in the tenant, and a role below the lowest
role the operation needs are refused (``insufficient_role``): nothing
runs. A read that fails or is too slow refuses too
(``requester_role_not_read``). On a run, each refusal ends the request like
the block check (:func:`refuse_resume_if_asker_role_dropped`), and a re-run
of such a request is refused for good
(:func:`refused_for_asker_role`). With no admin client set up the role is
not read and the role of the token counts; MEHO warns once at start
(:func:`~meho_backplane.operations.approver_role_now.warn_if_role_is_not_read`).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, cast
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
from meho_backplane.operations.role_floors import READER_CHANGE_SENTENCE, role_floor_denial
from meho_backplane.operations.uncertain_outcome import UNCERTAIN_ADVICE, UNCERTAIN_OUTCOME
from meho_backplane.settings import Settings, get_settings

if TYPE_CHECKING:
    from meho_backplane.db.models import ApprovalRequest
    from meho_backplane.policy.approvals_part import Role

__all__ = [
    "ASKER_ROLE_KEY",
    "ROLE_NOT_READ_CODE",
    "AskerRoleNow",
    "RequesterRoleNotReadError",
    "asker_role_now",
    "refuse_resume_if_asker_role_dropped",
    "refused_for_asker_role",
    "requester_role_now",
    "with_role_now",
]

_log = structlog.get_logger(__name__)

#: The log line of a read that failed.
_NOT_READ_LOG: Final[str] = "approved_run_requester_role_not_read"

#: The whole read gives up after this many seconds.
_READ_TIMEOUT_S: Final[float] = 2.5

#: The code of the refusal when the role cannot be read.
ROLE_NOT_READ_CODE: Final[str] = "requester_role_not_read"

#: The key on a stored refusal of this check. A re-run of such a request is
#: refused (:func:`refused_for_asker_role`).
ASKER_ROLE_KEY: Final[str] = "asker_role_at_run"

_ROLE_NOT_READ_TEXT: Final[str] = (
    "MEHO cannot read the role of the login that asked, so the approved call did not run. "
    "Ask again."
)

_FIXED_CLAIM: Final[str] = "oidc-hardcoded-claim-mapper"

#: The roles that may not run an approved call: Reader, and no role.
_REFUSED: Final[frozenset[str | None]] = frozenset({None, "Reader"})


class RequesterRoleNotReadError(Exception):
    """MEHO could not read the role of the login that asked."""


@dataclass(frozen=True)
class AskerRoleNow:
    """The role of the login that asked, read now, and whether it may run the call.

    *read* is ``False`` when no admin client is set up: then the role of
    the token counts and nothing is refused. *code* and *text* are the
    refusal, ``None`` when the call may run.
    """

    read: bool
    role: str | None = None
    code: str | None = None
    text: str | None = None


def _check_status(status: int, what: str) -> None:
    if status == 403:
        raise KeycloakForbiddenError(f"Keycloak refused to read {what}: HTTP 403")
    if status != 200:
        raise KeycloakAdminError(f"Keycloak could not read {what}: HTTP {status}")


def _path_segment(value: object, what: str) -> str:
    """*value* as one path segment of a Keycloak admin route.

    Keycloak's ids are UUIDs. An id that is empty, a dot segment, or holds a
    separator, a ``%`` or a control character would reach another route, so
    the read fails instead.
    """
    if (
        not isinstance(value, str)
        or value in {"", ".", ".."}
        or any(c in value for c in "/\\%?#")
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)
    ):
        raise KeycloakAdminError(f"Keycloak answered {what} with an id MEHO cannot use")
    return quote(value, safe="")


def _in_access_token(config: dict[str, Any]) -> bool:
    """Whether a mapper puts its claim in the access token.

    Keycloak counts a mapper with no ``access.token.claim`` setting as on.
    """
    value = config.get("access.token.claim")
    return value is None or value == "true"


def _claim_values(client: dict[str, Any], claim: str) -> tuple[list[str], bool]:
    """The fixed values of *claim* in the client's mappers, and whether another mapper fills it."""
    fixed: list[str] = []
    other = False
    for mapper in client.get("protocolMappers") or []:
        config = mapper.get("config") if isinstance(mapper, dict) else None
        if not isinstance(config, dict) or config.get("claim.name") != claim:
            continue
        if not _in_access_token(config):
            continue
        value = config.get("claim.value")
        if mapper.get("protocolMapper") == _FIXED_CLAIM and isinstance(value, str):
            fixed.append(value.strip())
        else:
            other = True
    return fixed, other


def _names_only(fixed_tenants: list[str], tenant_id: uuid.UUID) -> bool:
    """True when every fixed tenant value names *tenant_id* (also when there is none)."""
    try:
        return all(uuid.UUID(value) == tenant_id for value in fixed_tenants)
    except ValueError:
        return False


def _fixed_role(fixed_roles: list[str]) -> str | None:
    """The role of a client's fixed role claims, in the approve rule's words; ``None``: no role."""
    from meho_backplane.operations.approval_queue import approver_role_of

    if len(set(fixed_roles)) != 1:
        return None
    try:
        role = TenantRole(fixed_roles[0])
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
    tenants, other_tenants = _claim_values(client, settings.jwt_tenant_claim_name)
    # A tenant MEHO cannot see, or a fixed tenant that is another one: no role here.
    if other_tenants or not _names_only(tenants, tenant_id):
        return None
    if roles:
        # A fixed role counts only with a fixed tenant: else the token's
        # tenant comes from somewhere MEHO does not read.
        return None if other_roles or not tenants else _fixed_role(roles)
    if client.get("serviceAccountsEnabled") is not True:
        return None
    client_path = _path_segment(client.get("id"), "the client")
    status, user = await kc.read(f"/clients/{client_path}/service-account-user")
    if status == 404:
        return None
    _check_status(status, "the service account of the client")
    if not isinstance(user, dict):
        raise KeycloakAdminError("Keycloak answered the service account with no object")
    user_id = user.get("id")
    _path_segment(user_id, "the service account")
    answer = await realm_role_of(
        kc, settings, str(user_id), tenant_id, machine=True, log_event=_NOT_READ_LOG
    )
    return answer.role


def _asker_login(
    operator: Operator, request: ApprovalRequest
) -> tuple[PrincipalKind, str, str | None]:
    """The kind, the id and the client id of the login that asked for *request*.

    Read from the request, not from *operator*, which may be the person who
    approved. The client id comes from the request's record of who asked,
    else from *operator* when it is the login that asked.
    """
    from meho_backplane.operations.secondary_target_policy import request_asker

    # A row with no kind is read as a person: a machine id is then no person, so no role.
    kind = PrincipalKind(request.principal_kind or PrincipalKind.USER)
    asker = request_asker(request)
    if asker is not None:
        client_id = asker.client_id
    elif operator.sub == request.principal_sub:
        client_id = operator.client_id
    else:
        client_id = None
    return kind, request.principal_sub, client_id


async def requester_role_now(operator: Operator, request: ApprovalRequest) -> str | None:
    """The role of the login that asked for *request*, now, in the approve rule's words.

    ``None`` means no role. Raises :class:`RequesterRoleNotReadError` when
    the read fails or is too slow, and
    :class:`~meho_backplane.auth.keycloak_admin.KeycloakAdminNotConfiguredError`
    when no admin client is set up.
    """
    settings = get_settings()
    kc = KeycloakAdminClient.from_settings(settings)
    try:
        kind, sub, client_id = _asker_login(operator, request)
        async with asyncio.timeout(_READ_TIMEOUT_S), kc:
            if kind is PrincipalKind.USER:
                _path_segment(sub, "the person")
                answer = await realm_role_of(
                    kc, settings, sub, request.tenant_id, log_event=_NOT_READ_LOG
                )
                return answer.role
            return await _client_role(kc, settings, client_id, request.tenant_id)
    except Exception as exc:
        reason = "too_slow" if isinstance(exc, TimeoutError) else type(exc).__name__
        _log.warning(_NOT_READ_LOG, reason=reason)
        raise RequesterRoleNotReadError(reason) from exc


async def asker_role_now(operator: Operator, request: ApprovalRequest) -> AskerRoleNow:
    """Read the role of the login that asked for *request* and check it against the call.

    The role must be Operator or higher, and at least the lowest role the
    operation needs. Writes nothing.
    """
    from meho_backplane.operations.approval_queue import tenant_role_of

    try:
        role = await requester_role_now(operator, request)
    except KeycloakAdminNotConfiguredError:
        return AskerRoleNow(read=False)
    except RequesterRoleNotReadError:
        return AskerRoleNow(read=True, code=ROLE_NOT_READ_CODE, text=_ROLE_NOT_READ_TEXT)
    if role in _REFUSED:
        return AskerRoleNow(
            read=True, role=role, code=INSUFFICIENT_ROLE, text=READER_CHANGE_SENTENCE
        )
    floor = role_floor_denial(request.op_id, tenant_role_of(cast("Role", role)))
    if floor is not None:
        return AskerRoleNow(read=True, role=role, code=INSUFFICIENT_ROLE, text=floor)
    return AskerRoleNow(read=True, role=role)


def with_role_now(operator: Operator, now: AskerRoleNow) -> Operator:
    """*operator* with no more rights than the role it has now.

    The role in the tenant is the lower of the token's and the one read
    now. A platform admin stays one only when the read says so. With no
    read, *operator* as it is.
    """
    from meho_backplane.mcp.registry import role_at_least
    from meho_backplane.operations.approval_queue import tenant_role_of

    if not now.read or now.role is None:
        return operator
    role_now = tenant_role_of(cast("Role", now.role))
    lower = operator.tenant_role if role_at_least(role_now, operator.tenant_role) else role_now
    return operator.model_copy(
        update={
            "tenant_role": lower,
            "platform_admin": operator.platform_admin and now.role == "Platform Admin",
        }
    )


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
        extras={
            "error_code": code,
            "reason_code": code,
            "reason": text,
            ASKER_ROLE_KEY: code,
            **outcome,
        },
    )


async def refuse_resume_if_asker_role_dropped(
    operator: Operator, request: ApprovalRequest
) -> tuple[OperationResult | None, AskerRoleNow]:
    """Refuse the run of *request* when the login that asked may not run it now.

    *operator* is the login that runs the call: the login that asked in the
    agent's wait, the person who approved on an approvals surface. Gives
    no refusal when the role now may run the call, or when no admin client
    is set up. Otherwise nothing runs, and the refusal is recorded like the
    block check's
    (:func:`~meho_backplane.operations.approval_queue.refuse_resume_if_asker_blocked`):
    the claim is taken, so the request never runs later, the stored run
    input is deleted, one audit row (``reason_code``) records it, and the
    refusal is the stored run result. The role read now comes back too
    (:func:`with_role_now`).
    """
    from meho_backplane.operations.approval_queue import _refuse_resume

    now = await asker_role_now(operator, request)
    if now.code is None or now.text is None:
        return None, now
    status: Literal["denied", "error"] = "error" if now.code == ROLE_NOT_READ_CODE else "denied"
    refusal = _refusal(request, now.code, now.text, status)
    stored = await _refuse_resume(
        operator, request, refusal, audit_payload={"reason_code": now.code}
    )
    return stored, now


def refused_for_asker_role(request: ApprovalRequest) -> bool:
    """True when the stored result of *request* is a refusal of this check.

    Such a refusal is final: the approval covers no later run, as for a
    blocked asker.
    """
    stored = request.resume_result if isinstance(request.resume_result, dict) else {}
    extras = stored.get("extras")
    return isinstance(extras, dict) and extras.get(ASKER_ROLE_KEY) is not None
