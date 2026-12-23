# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answers for a target secret that MEHO cannot read.

``target_secret_not_found``: Vault has no secret at the target's own
``secret_ref``. The result names the target and the ref, says whether MEHO
built the ref from the target name (a target added without a
``secret_ref`` gets ``tenants/<tenant_id>/<name>``), and says how to fix
it. It never carries the hvac text or the Vault URL.

:func:`target_secret_error_detail` gives the same answer, and the one for
a refused read (``connector_vault_forbidden``), to the probe of a target.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from meho_backplane.auth.store_errors import log_store_error
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
    TargetSecretUnconfiguredError,
)
from meho_backplane.operations._cli_hint import format_meho_command
from meho_backplane.operations._errors import result_connector_vault_forbidden
from meho_backplane.operations._errors.vault_access import safe_target_name_for_output

__all__ = [
    "result_target_no_login",
    "result_target_secret_not_found",
    "target_no_login_parts",
    "target_secret_error_detail",
    "target_secret_not_found_parts",
]


def target_secret_not_found_parts(
    exc: TargetSecretNotFoundError, *, tenant_id: UUID, hide_secret_ref: bool = False
) -> tuple[bool, str, str]:
    """Return ``(derived, message, remediation)`` for a target with no secret.

    Shared by the dispatch result and the probe route, so both say the same
    thing. *derived* is true when MEHO built the ref from the target name.
    When *hide_secret_ref* is true (agent callers), the returned text omits
    the credential store path and refers to "the target's secret".
    """
    # Call-time import: ``tenant_paths`` pulls in the Vault ops module, and
    # the dispatcher that imports this module stays light to import.
    from meho_backplane.connectors.vault.tenant_paths import is_derived_secret_ref

    derived = is_derived_secret_ref(
        exc.secret_ref, tenant_id=tenant_id, target_name=exc.target_name
    )
    origin = (
        "This is the default path MEHO builds from the target name for a "
        "target added without a secret_ref."
        if derived
        else "This is the secret_ref set on the target."
    )
    if hide_secret_ref:
        remediation = (
            f"Ask an operator to store the credential for target {exc.target_name!r} "
            f"in Vault, or update the target's secret_ref. Then run the operation again."
        )
        message = (
            f"target_secret_not_found: Vault has no secret for target "
            f"{exc.target_name!r} (the target's secret). {origin} "
            f"The operation did not run. {remediation}"
        )
        return derived, message, remediation
    own_line, cmd = format_meho_command(
        "targets update",
        value_label="target name",
        value=exc.target_name,
        suffix="--secret-ref <path>",
    )
    if cmd is not None:
        remediation = (
            f"Store the credential in Vault at {exc.secret_ref!r}, or point the "
            f"target at the path where the credential is: {cmd}. "
            "Then run the operation again."
        )
    else:
        remediation = (
            f"Store the credential in Vault at {exc.secret_ref!r}, or update the "
            f"target's secret_ref to point at the path where the credential is. "
            f"Then run the operation again.{own_line}"
        )
    message = (
        f"target_secret_not_found: Vault has no secret at secret_ref "
        f"{exc.secret_ref!r} of target {exc.target_name!r}. {origin} "
        f"The operation did not run. {remediation}"
    )
    return derived, message, remediation


def result_target_secret_not_found(
    op_id: str,
    exc: TargetSecretNotFoundError,
    *,
    tenant_id: UUID,
    duration_ms: float,
    hide_secret_ref: bool = False,
) -> OperationResult:
    """Build the result for a target whose ``secret_ref`` has no secret in Vault."""
    derived, message, remediation = target_secret_not_found_parts(
        exc, tenant_id=tenant_id, hide_secret_ref=hide_secret_ref
    )
    log_store_error(exc, op_id=op_id)
    extras: dict[str, Any] = {
        "error_code": "target_secret_not_found",
        "target": exc.target_name,
        "secret_ref_derived": derived,
        "remediation": remediation,
    }
    if not hide_secret_ref:
        extras["secret_ref"] = exc.secret_ref
    return OperationResult(
        status="error",
        op_id=op_id,
        error=message,
        duration_ms=duration_ms,
        extras=extras,
    )


def target_no_login_parts(
    exc: TargetSecretUnconfiguredError, *, hide_secret_ref: bool = False
) -> tuple[str, str]:
    """Return ``(message, remediation)`` for a target with no login configured.

    Shared by the dispatch result, REST probe, and console probe, so every
    connector and surface answers with the same plain-English explanation
    and never blames the secret store when no ``secret_ref`` is set.
    """
    if hide_secret_ref:
        remediation = (
            f"Ask an operator to set a login for target {exc.target_name!r}, "
            "then run the operation again."
        )
    else:
        own_line, cmd = format_meho_command(
            "targets update",
            value_label="target name",
            value=exc.target_name,
            suffix="--secret-ref <path>",
        )
        if cmd is not None:
            remediation = (
                f"Set a secret path on target {exc.target_name!r} ({cmd}) "
                "or store a credential in the Credential card, then run the operation again."
            )
        else:
            remediation = (
                f"Set a secret path on target {exc.target_name!r} "
                "or store a credential in the Credential card, then run the operation again."
                f"{own_line}"
            )
    message = (
        f"target_no_login: target {exc.target_name!r} has no login configured "
        "(this target has no secret path). MEHO did not call the secret store. "
        f"This connector needs a login to run. {remediation}"
    )
    return message, remediation


def result_target_no_login(
    op_id: str,
    exc: TargetSecretUnconfiguredError,
    *,
    duration_ms: float,
    hide_secret_ref: bool = False,
) -> OperationResult:
    """Build the result for a target that has no ``secret_ref`` configured."""
    message, remediation = target_no_login_parts(exc, hide_secret_ref=hide_secret_ref)
    return OperationResult(
        status="error",
        op_id=op_id,
        error=message,
        duration_ms=duration_ms,
        extras={
            "error_code": "target_no_login",
            "target": exc.target_name,
            "remediation": remediation,
        },
    )


def target_secret_error_detail(
    exc: TargetSecretNotFoundError | TargetSecretForbiddenError | TargetSecretUnconfiguredError,
    *,
    tenant_id: UUID,
    hide_secret_ref: bool = False,
) -> dict[str, Any]:
    """Return the probe answer for a target secret MEHO cannot read.

    The same fields and text as the operation result of a call, so a probe
    and a call say the same thing: ``error`` (``target_no_login``,
    ``target_secret_not_found`` or ``connector_vault_forbidden``), ``message``,
    and the result's extras (``target`` or ``secret_ref``,
    ``secret_ref_derived``, ...). It has no Vault text and no Vault address.
    When *hide_secret_ref* is true, store paths are omitted from both text
    and extras.
    """
    if isinstance(exc, TargetSecretUnconfiguredError):
        result = result_target_no_login(
            "targets.probe",
            exc,
            duration_ms=0.0,
            hide_secret_ref=hide_secret_ref,
        )
    elif isinstance(exc, TargetSecretNotFoundError):
        result = result_target_secret_not_found(
            "targets.probe",
            exc,
            tenant_id=tenant_id,
            duration_ms=0.0,
            hide_secret_ref=hide_secret_ref,
        )
    else:
        # Call-time import, as in target_secret_not_found_parts.
        from meho_backplane.connectors.vault.tenant_paths import tenant_secret_ref

        try:
            expected: str | None = tenant_secret_ref(tenant_id, exc.target_name)
        except ValueError:
            expected = None
        result = result_connector_vault_forbidden(
            "targets.probe",
            exc,
            None,
            0.0,
            expected_secret_ref=expected,
            check_runner=exc.check_runner,
            tenant_id=tenant_id,
            hide_secret_ref=hide_secret_ref,
        )
    extras = dict(result.extras or {})
    detail: dict[str, Any] = {"error": extras.pop("error_code"), "message": result.error}
    detail.update(extras)
    detail["target"] = (
        safe_target_name_for_output(exc.target_name)
        if isinstance(exc, TargetSecretForbiddenError)
        else exc.target_name
    )
    detail["docs"] = "docs/codebase/error-message-shape.md"
    return detail
