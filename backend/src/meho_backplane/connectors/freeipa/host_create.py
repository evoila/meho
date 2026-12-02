# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``freeipa.host.create``: a new host with a one-time join password kept in Vault.

The body runs ``host_add`` with ``random``. FreeIPA makes a one-time password
and returns it in the field ``randompassword``. The body takes it out of the
answer at once and writes it to Vault with the Vault login of whoever runs
the approved call (the person who runs it from an approval surface, or the
asking agent on its own resume): the ``secret`` mount, the path of
:func:`otp_vault_path`, the field ``otp``. The answer holds only where it is,
in the form that ``secret_env`` of ``linux.script.run`` takes
(``<path>#otp``). The password never reaches the result, the audit row, a log
line or an error.

* Before ``host_add``, the path must be one that ``secret_env`` reads from
  Vault on this install: the default store is Vault, and the path passes the
  tenant check (``check_param_secret_ref``). Otherwise the call stops with no
  change.
* When ``host_add`` fails (for example, the host exists already), the call
  fails with FreeIPA's error, and nothing is written to Vault.
* When the Vault write fails after the host was added, the answer says so:
  ``created: true``, ``otp_ref: null`` and the class name of the Vault error.
  It never holds the password. The host then has a password that nobody
  knows, so the answer says to delete the host and try again.

The flight recorder records FreeIPA's answer before the body sees it. Two
things keep the password out of the trace: the op class ``credential_mint``
(``op_classes.py``) makes the recorder leave out both bodies of this call, and
:func:`trace_body_without_password` masks the password fields in every FreeIPA
answer it records (the connector's ``trace_response_body``).

The approval preview shows the host, ``force``, the Vault path and that the
answer holds only the path.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import structlog

from meho_backplane.auth.send_check import to_thread_checked
from meho_backplane.auth.vault import vault_client_for_operator
from meho_backplane.connectors._shared.credential_backend import split_credential_ref
from meho_backplane.connectors._shared.vault_creds import (
    SecretRefScopeError,
    check_param_secret_ref,
)
from meho_backplane.connectors.freeipa._write_common import description_option, result_dict
from meho_backplane.connectors.freeipa.rpc import HOST_ADD_COMMAND, FreeipaCommandError
from meho_backplane.operations._preview import PreviewContext, register_preview_builder
from meho_backplane.settings import get_settings

if TYPE_CHECKING:
    import httpx

    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.freeipa.connector import FreeipaConnector
    from meho_backplane.connectors.freeipa.session import FreeipaTargetLike

__all__ = [
    "HOST_CREATE_OP_ID",
    "OTP_FIELD",
    "OTP_MOUNT",
    "PASSWORD_FIELDS",
    "PREVIEW_NOTE",
    "host_create_impl",
    "host_create_preview",
    "otp_vault_path",
    "trace_body_without_password",
]

_log = structlog.get_logger(__name__)

HOST_CREATE_OP_ID: Final[str] = "freeipa.host.create"

#: The Vault mount and the field of the secret that holds the one-time password.
OTP_MOUNT: Final[str] = "secret"
OTP_FIELD: Final[str] = "otp"

#: The fields of a ``host_add`` answer that can hold the new password:
#: ``randompassword`` holds it, ``userpassword`` is the LDAP attribute
#: FreeIPA stores it in.
PASSWORD_FIELDS: Final[frozenset[str]] = frozenset({"randompassword", "userpassword"})

PREVIEW_NOTE: Final[str] = "The password goes to Vault. The answer holds only its path."

_NOT_STORED_NEXT_STEP: Final[str] = (
    "The host exists, but nobody knows its one-time password. Delete the host with "
    "freeipa.host.delete, then run freeipa.host.create again."
)

_TRACE_MASK: Final[str] = "***REDACTED***"
_TRACE_BODY_WITHHELD: Final[str] = "<response body left out: MEHO could not mask it>"


def otp_vault_path(operator: Operator, target: FreeipaTargetLike, host: str) -> str:
    """``tenants/<tenant_id>/freeipa/<target id>/join/<host>``, on the ``secret`` mount.

    The layout of the server token of ``rke2.token.rotate``, with the IPA
    target named by its id: two targets never share a path, also when their
    names differ only in characters a path cannot hold. The host name is in
    lower case, as FreeIPA stores it; its parameter schema allows only a DNS
    name.
    """
    return f"tenants/{operator.tenant_id}/freeipa/{target.id}/join/{host.lower()}"


def _check_reference(operator: Operator, path: str) -> None:
    """Refuse *path* when ``secret_env`` would not read it from Vault on this install.

    A path without a store name is read from the install's default store, so
    that store must be Vault. Then the path gets the tenant check that
    ``secret_env`` runs. A refusal raises :class:`SecretRefScopeError`, which
    the dispatcher answers with ``vault_credentials_read_error``.
    """
    kind, _ = split_credential_ref(path, default_backend=get_settings().credential_backend)
    if kind != "vault":
        raise SecretRefScopeError(
            param="otp_ref",
            secret_ref=path,
            reason=f"this install reads a path without a store name from {kind!r}, not Vault",
        )
    check_param_secret_ref(operator, path, param="otp_ref", mount=OTP_MOUNT)


def _take_password(result: Any) -> str | None:
    """Remove the password fields from a ``host_add`` answer; return the one-time password.

    The fields are removed from the answer itself, so no later reader of the
    answer sees them.
    """
    entry = result_dict(result_dict(result).get("result"))
    password = entry.pop("randompassword", None)
    entry.pop("userpassword", None)
    if isinstance(password, list) and len(password) == 1:
        password = password[0]
    return password if isinstance(password, str) and password else None


async def _store_password(
    operator: Operator, path: str, password: str
) -> tuple[int | None, str | None]:
    """Write the password to Vault with the login of *operator*, who runs the approved call.

    The write checks that the login is not blocked
    (:func:`~meho_backplane.auth.send_check.to_thread_checked`). Returns
    ``(version, None)``, or ``(None, <class name of the error>)``. The error's
    text is dropped, never shown.
    """
    try:
        async with vault_client_for_operator(operator) as client:
            written = await to_thread_checked(
                client.secrets.kv.v2.create_or_update_secret,
                path=path,
                secret={OTP_FIELD: password},
                mount_point=OTP_MOUNT,
            )
        version = written["data"]["version"]
    except Exception as exc:  # any failure: name its kind, never its text
        return None, type(exc).__name__
    return (version if isinstance(version, int) else None), None


async def host_create_impl(
    connector: FreeipaConnector,
    operator: Operator,
    target: FreeipaTargetLike,
    params: dict[str, Any],
) -> dict[str, Any]:
    """``freeipa.host.create``: ``host_add`` with ``random``; the password goes to Vault."""
    host = str(params["host"]).lower()
    path = otp_vault_path(operator, target, host)
    _check_reference(operator, path)
    options = {
        "random": True,
        "force": bool(params.get("force", False)),
        **description_option(params),
    }
    answer = await connector.call(target, operator, HOST_ADD_COMMAND, [host], options)
    password = _take_password(answer.result)
    if password is None:
        raise FreeipaCommandError(
            HOST_ADD_COMMAND,
            name="NoPassword",
            code=None,
            message=f"FreeIPA added host {host} but sent no one-time password. "
            + _NOT_STORED_NEXT_STEP,
        )
    version, vault_error = await _store_password(operator, path, password)
    if vault_error is not None:
        _log.warning(
            "freeipa_join_password_not_stored",
            target=target.name,
            host=host,
            vault_error=vault_error,
        )
        return {
            "host": host,
            "created": True,
            "otp_ref": None,
            "vault_version": None,
            "vault_error": vault_error,
            "next_step": _NOT_STORED_NEXT_STEP,
        }
    return {
        "host": host,
        "created": True,
        "otp_ref": f"{path}#{OTP_FIELD}",
        "vault_version": version,
    }


async def host_create_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """The approval preview of ``freeipa.host.create``: host, ``force``, Vault path, note.

    It reads only the parameters, the target's id and the requester's tenant
    (an approved call runs in the same tenant), so it needs no live
    connector. It declines without a target.
    """
    host = ctx.params.get("host")
    if ctx.target is None or not isinstance(host, str):
        return None
    preview: dict[str, Any] = {
        "host": host.lower(),
        "force": bool(ctx.params.get("force", False)),
        "vault_mount": OTP_MOUNT,
        "vault_path": otp_vault_path(ctx.operator, ctx.target, host),
        "note": PREVIEW_NOTE,
    }
    description = ctx.params.get("description")
    if isinstance(description, str) and description:
        preview["description"] = description
    return preview


def _mask_password_fields(value: Any) -> tuple[Any, bool]:
    """A copy of *value* with each password field masked, and whether there was one."""
    if isinstance(value, dict):
        masked: dict[Any, Any] = {}
        found = False
        for key, item in value.items():
            if isinstance(key, str) and key.lower() in PASSWORD_FIELDS:
                masked[key], found = _TRACE_MASK, True
                continue
            masked[key], inner = _mask_password_fields(item)
            found = found or inner
        return masked, found
    if isinstance(value, list):
        pairs = [_mask_password_fields(item) for item in value]
        return [item for item, _ in pairs], any(found for _, found in pairs)
    return value, False


def trace_body_without_password(response: httpx.Response) -> Any:
    """The FreeIPA answer for the trace, with the password fields masked.

    The shared trace scrub hides a field by its name, and it does not count
    ``randompassword`` or ``userpassword`` as secret names. So an answer
    that holds one of them is recorded with ``***REDACTED***`` there. Every
    other answer, and a body that is not JSON, is recorded as before
    (``None``). Never raises.
    """
    try:
        masked, found = _mask_password_fields(response.json())
    except ValueError:  # not JSON: no field to mask, so the answer is recorded as before
        return None
    except Exception:  # a trace must never break the call, and never hold a secret
        return _TRACE_BODY_WITHHELD
    return masked if found else None


register_preview_builder(HOST_CREATE_OP_ID, host_create_preview)
