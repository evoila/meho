# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Store the new Harbor robot secret in Vault (``vault_target`` of ``harbor.robot.create``).

Harbor shows a robot's secret only once, in the answer to the create call.
``vault_target`` is required: MEHO writes the secret to Vault itself and
returns only the place, a keyed fingerprint and the length of the secret.
Nobody sees the secret: not the caller, not the approver, not the audit row.
A call without ``vault_target`` is refused before Harbor is asked.

``vault_target`` is ``vault:<path>#<field>``, the same form ``secret.move``
takes. The path is below the default KV v2 mount. The write merges the
field into the item, so the other fields of the item stay.

Order of work
=============

1. Before the Harbor call: check that ``vault_target`` is set, its form
   and the tenant scope of the path. A missing or bad target stops the
   call before a robot exists.
2. Before the call waits for approval: a params check refuses a missing
   ``vault_target`` or a bad form,
   and a permission preflight asks Vault whether the write will be denied
   (:func:`robot_vault_preflight`). A write that would be denied is refused
   before an approval card exists.
3. After the Harbor call: write the secret to Vault. When the write fails,
   or Harbor's answer has no secret, MEHO deletes the new robot, because
   its secret would be lost. The error result has the code
   ``robot_secret_not_stored`` and says, with ``robot_id`` and
   ``robot_deleted``, whether the robot was deleted.

No secret in an error
=====================

Errors name the exception class only. The Vault client message is never
passed on.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, NamedTuple

import hvac.exceptions
import structlog

from meho_backplane.auth.principal_block_run import cleanup_without_block_check, note_not_removed
from meho_backplane.connectors._shared.vault_creds import DEFAULT_KV_MOUNT
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.connectors.secret.endpoints import SecretMaterial
from meho_backplane.connectors.vault import ops as _kv_ops
from meho_backplane.connectors.vault.tenant_scope import (
    VaultTenantScopeError,
    enforce_tenant_scope,
)
from meho_backplane.operations._preview import register_permission_preflight
from meho_backplane.operations._validate import params_problem, register_params_check

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.harbor.connector import HarborConnector
    from meho_backplane.connectors.harbor.session import HarborTargetLike
    from meho_backplane.operations._preview import PreviewContext

__all__ = [
    "ROBOT_SECRET_NOT_STORED",
    "RobotVaultTarget",
    "RobotVaultTargetError",
    "check_robot_vault_target",
    "parse_vault_target",
    "robot_vault_preflight",
    "secret_destination",
    "store_new_robot_secret",
]

_log = structlog.get_logger(__name__)

_CREATE_OP_ID = "harbor.robot.create"
_FORM = "vault:<path>#<field>"

#: The one sentence a call without ``vault_target`` gets.
_NEEDS_TARGET = (
    f"Set vault_target to {_FORM}: MEHO writes the new robot secret to that Vault "
    "place and answers with the place, never the secret."
)

#: Error code when the new robot secret did not reach Vault.
ROBOT_SECRET_NOT_STORED = "robot_secret_not_stored"


class RobotVaultTargetError(ValueError):
    """``vault_target`` has a wrong form, or a path the caller may not write."""


class RobotVaultTarget(NamedTuple):
    """The Vault place the new robot secret goes to."""

    mount: str
    path: str
    field: str


def _parse_form(raw: Any) -> RobotVaultTarget:
    """Split ``vault:<path>#<field>``; raise :class:`RobotVaultTargetError` on a bad form."""
    if not isinstance(raw, str):
        raise RobotVaultTargetError(f"vault_target must be a string like {_FORM}")
    kind, colon, ref = raw.partition(":")
    path, hash_sign, field = ref.rpartition("#")
    path, field = path.strip(), field.strip()
    if kind != "vault" or not colon or not hash_sign or not path or not field:
        raise RobotVaultTargetError(
            f"vault_target must look like {_FORM}: a Vault KV path and the field "
            "that gets the secret"
        )
    if path.startswith("/") or path.endswith("/") or "//" in path or ".." in path.split("/"):
        raise RobotVaultTargetError(
            "vault_target path must be plain: no leading or trailing slash, no '//', no '..'"
        )
    try:
        mount, path = _kv_ops._extract_mount_and_path(
            _CREATE_OP_ID, {"mount": DEFAULT_KV_MOUNT, "path": path}
        )
    except _kv_ops.VaultPathShapeError as exc:
        raise RobotVaultTargetError(str(exc)) from None
    return RobotVaultTarget(mount, path, field)


def parse_vault_target(operator: Operator, params: dict[str, Any]) -> RobotVaultTarget:
    """The checked Vault place of *params*.

    Checks that ``vault_target`` is set, its form and the tenant scope of the
    path. Raises :class:`RobotVaultTargetError` on a problem. Runs before any
    Harbor call.
    """
    raw = params.get("vault_target")
    if raw is None:
        raise RobotVaultTargetError(_NEEDS_TARGET)
    dest = _parse_form(raw)
    try:
        enforce_tenant_scope(operator, mount=dest.mount, path=dest.path, read_only=False)
    except VaultTenantScopeError as exc:
        raise RobotVaultTargetError(str(exc)) from None
    return dest


def check_robot_vault_target(params: dict[str, Any]) -> dict[str, Any] | None:
    """Params check: refuse a missing or malformed ``vault_target`` before the call can park."""
    raw = params.get("vault_target")
    if raw is None:
        return params_problem("vault_target", _FORM, _NEEDS_TARGET)
    try:
        _parse_form(raw)
    except RobotVaultTargetError as exc:
        return params_problem("vault_target", _FORM, str(exc))
    return None


def secret_destination(params: dict[str, Any]) -> dict[str, Any]:
    """Where the new robot secret goes, for the approval request. Holds no secret."""
    if params.get("vault_target") is None:
        return {"kind": "missing", "note": _NEEDS_TARGET}
    dest = _parse_form(params["vault_target"])
    return {
        "kind": "vault",
        "mount": dest.mount,
        "path": dest.path,
        "field": dest.field,
        "note": (
            "An existing value in this field is replaced. The other fields of the Vault item stay."
        ),
    }


#: What the write needs: ``vault.kv.patch`` for an item that exists, and
#: ``vault.kv.put`` to create it when it does not.
_WRITE_CAPABILITIES = (
    _kv_ops.VAULT_KV_WRITE_CAPABILITIES["vault.kv.put"]
    | _kv_ops.VAULT_KV_WRITE_CAPABILITIES["vault.kv.patch"]
)


async def robot_vault_preflight(ctx: PreviewContext) -> dict[str, Any] | None:
    """Park-time check: will Vault refuse the write of the new secret?

    Returns ``None`` without ``vault_target``. A path outside the tenant
    scope counts as denied. Otherwise asks Vault (``sys/capabilities-self``)
    for the same path and login the write uses (no Vault target: the default
    role). A check that fails, for example a refused Vault login, also counts
    as denied: the robot secret would be lost. The answer holds capability
    names only, never a secret.
    """
    if ctx.params.get("vault_target") is None:
        return None
    try:
        dest = parse_vault_target(ctx.operator, ctx.params)
    except RobotVaultTargetError as exc:
        return {
            "check": "vault.capabilities-self",
            "will_be_denied": True,
            "reason": str(exc),
            "principal_sub": ctx.operator.sub,
        }
    return await _kv_ops.vault_capability_preflight(
        ctx.operator,
        _CREATE_OP_ID,
        _kv_ops.vault_kv_write_target_path(
            "vault.kv.put", {"mount": dest.mount, "path": dest.path}
        ),
        _WRITE_CAPABILITIES,
        None,
        report_probe_failure=True,
    )


async def _write(operator: Operator, dest: RobotVaultTarget, secret: str) -> dict[str, Any]:
    """Merge the secret into the KV item; create the item only when it is still missing.

    ``vault.kv.patch`` raises ``InvalidPath`` when the item does not exist.
    The ``vault.kv.put`` that then creates it runs with ``cas=0``: Vault
    writes only when the item still does not exist, so another writer's
    fields are never replaced.
    """
    kv_params = {"mount": dest.mount, "path": dest.path, "data": {dest.field: secret}}
    try:
        written = await _kv_ops.vault_kv_patch(operator, None, kv_params)
    except hvac.exceptions.InvalidPath:
        written = await _kv_ops.vault_kv_put(operator, None, {**kv_params, "cas": 0})
    return {
        "kind": "vault_kv",
        "mount": dest.mount,
        "path": dest.path,
        "field": dest.field,
        "version": written.get("version"),
    }


async def _undo(
    connector: HarborConnector,
    operator: Operator,
    target: HarborTargetLike,
    project: str,
    robot_id: int,
) -> bool:
    """Delete the new robot. Return whether that worked.

    A clean-up: the read of the robot and the delete run with no block
    check, so the robot is deleted also when the caller was blocked while
    the call ran. *robot_id* comes from Harbor's answer to the create. When
    the delete fails, the answer names the robot id, also when the answer
    is the block refusal.
    """
    try:
        with cleanup_without_block_check():
            await connector.robot_delete(operator, target, {"project": project, "id": robot_id})
    except Exception as exc:
        _log.warning("harbor_robot_undo_failed", robot_id=robot_id, error=type(exc).__name__)
        note_not_removed(f"the new Harbor robot with id {robot_id} was not deleted")
        return False
    _log.info("harbor_robot_undo_deleted", robot_id=robot_id)
    return True


def _not_stored(
    dest: RobotVaultTarget,
    exc: Exception,
    robot_id: int | None,
    robot_deleted: bool,
) -> OperationResult:
    """The error result when the secret did not reach Vault. It holds no secret.

    The caller's answer and the audit row both get ``robot_id`` and
    ``robot_deleted``, so they show whether the new robot is still there.
    """
    if robot_id is None:
        outcome = "Harbor's answer had no robot id, so MEHO could not delete the robot"
        remediation = "Find the new robot in the project and delete it with harbor.robot.delete."
    elif robot_deleted:
        outcome = f"the new robot (id {robot_id}) was deleted"
        remediation = "Check that the Vault write is allowed there, then call the operation again."
    else:
        outcome = f"the new robot (id {robot_id}) could not be deleted"
        remediation = (
            f"Delete robot {robot_id} with harbor.robot.delete, then call the operation again."
        )
    outcome_fields = {"robot_id": robot_id, "robot_deleted": robot_deleted}
    return OperationResult(
        status="error",
        op_id=_CREATE_OP_ID,
        error=(
            f"{ROBOT_SECRET_NOT_STORED}: the new robot secret was not written to Vault at "
            f"{dest.mount}/{dest.path} ({type(exc).__name__}); {outcome}."
        ),
        result=outcome_fields,
        duration_ms=0.0,
        extras={
            "error_code": ROBOT_SECRET_NOT_STORED,
            "exception_class": type(exc).__name__,
            **outcome_fields,
            "remediation": remediation,
        },
    )


def _safe_robot_permissions(created: Any, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Return only safe permission fields (kind, namespace, access) for a robot."""
    from meho_backplane.connectors.harbor.connector import robot_access_actions

    raw_perms = created.get("permissions") if isinstance(created, dict) else None
    if isinstance(raw_perms, list) and raw_perms:
        cleaned: list[dict[str, Any]] = []
        for entry in raw_perms:
            if not isinstance(entry, dict):
                continue
            raw_access = entry.get("access")
            access_list: list[dict[str, str]] = []
            if isinstance(raw_access, list):
                for item in raw_access:
                    if isinstance(item, dict):
                        res = item.get("resource")
                        act = item.get("action")
                        if isinstance(res, str) and isinstance(act, str):
                            access_list.append({"resource": res, "action": act})
            perm: dict[str, Any] = {"access": access_list}
            if isinstance(entry.get("kind"), str):
                perm["kind"] = entry["kind"]
            if isinstance(entry.get("namespace"), str):
                perm["namespace"] = entry["namespace"]
            cleaned.append(perm)
        if cleaned:
            return cleaned
    return [
        {
            "kind": "project",
            "namespace": str(params["project"]),
            "access": [
                {"resource": "repository", "action": action}
                for action in robot_access_actions(params)
            ],
        }
    ]


async def store_new_robot_secret(
    connector: HarborConnector,
    operator: Operator,
    target: HarborTargetLike,
    params: dict[str, Any],
    dest: RobotVaultTarget,
    created: Any,
) -> dict[str, Any] | OperationResult:
    """Write the secret of the robot Harbor just made to *dest*; return no secret.

    *created* is Harbor's answer to the create call. When the answer has no
    secret, or the write fails or is cancelled, the new robot is deleted
    (its secret would be lost) and an error result with the error code
    :data:`ROBOT_SECRET_NOT_STORED` says whether that worked.
    """
    robot_id: int | None = None
    try:
        robot_id = int(created["id"])
        secret = created["secret"]
        if not isinstance(secret, str) or not secret:
            raise KeyError("secret")
        material = SecretMaterial(secret)
        stored_to = await _write(operator, dest, secret)
    except BaseException as exc:
        robot_deleted = False
        if robot_id is not None:
            robot_deleted = await asyncio.shield(
                _undo(connector, operator, target, str(params["project"]), robot_id)
            )
        if not isinstance(exc, Exception):
            raise
        return _not_stored(dest, exc, robot_id, robot_deleted)
    raw_expires = created.get("expires_at") if isinstance(created, dict) else None
    expires_at = raw_expires if isinstance(raw_expires, (int, str)) else None
    return {
        "id": robot_id,
        "name": created["name"],
        "permissions": _safe_robot_permissions(created, params),
        "duration": int(params["duration"]),
        "expires_at": expires_at,
        "status": "stored",
        "stored_to": stored_to,
        "value_fingerprint": material.fingerprint,
        "length": material.length,
    }


def _register() -> None:
    """Wire the params check and the permission preflight. Import-time."""
    register_params_check(_CREATE_OP_ID, check_robot_vault_target)
    register_permission_preflight(_CREATE_OP_ID, robot_vault_preflight)


_register()
