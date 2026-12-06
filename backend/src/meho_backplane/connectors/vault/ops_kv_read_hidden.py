# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``vault.kv.read_hidden``: the key names and metadata of one KV v2 secret, never a value.

``vault.kv.read`` can return the values of a secret when a person asks for
them. Most callers only need to know which keys a secret has and which
version is current. This op answers that and never returns a value, not even
when asked.

* It reads the entry with the caller's own Vault login and the same tenant
  guard as ``vault.kv.read``.
* The answer holds the key names (sorted) and the version metadata:
  ``version``, ``created_time``, ``deletion_time`` and ``destroyed``. The
  values are dropped inside MEHO. ``custom_metadata`` is left out: it is
  free text that a person may have filled with anything.
* Each part of Vault's answer is checked for its type and its format, and
  the answer holds the parsed values: times are written again in UTC, never
  copied. Only a destroyed version, or one whose deletion time has passed,
  may have no data; it gives no key names. Anything else is an error for
  the whole call that names the part, never a value (:func:`hidden_answer`).
* A call with ``reveal_secret`` is refused with ``invalid_params``
  (:func:`~meho_backplane.operations._secret_values.register_reveal_refused`,
  called when this module is loaded).
* The op id is on ``broadcast.events._CREDENTIAL_READ_OPS``, so the flight
  recorder never stores the vendor body (it holds the values), and on
  ``credential_read._VAULT_NO_SECRET_VALUE_OPS``, so the answer counts as one
  without a secret value.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Final

import hvac.exceptions

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.secret_read_as import record_caller_kv_read
from meho_backplane.auth.send_check import to_thread_checked
from meho_backplane.connectors.vault.ops import (
    VAULT_KV_READ_PARAMETER_SCHEMA,
    _extract_mount_and_path,
)
from meho_backplane.connectors.vault.target_auth import vault_client_for_target
from meho_backplane.connectors.vault.tenant_scope import enforce_tenant_scope
from meho_backplane.operations._secret_values import register_reveal_refused
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = [
    "READ_HIDDEN_OP_ID",
    "READ_HIDDEN_PARAMETER_SCHEMA",
    "READ_HIDDEN_RESPONSE_SCHEMA",
    "VaultKvAnswerShapeError",
    "register_vault_kv_read_hidden_operation",
    "vault_kv_read_hidden",
]

READ_HIDDEN_OP_ID: Final[str] = "vault.kv.read_hidden"

# Marked when this module is loaded, so the refusal of ``reveal_secret`` does
# not depend on the order in which a process starts.
register_reveal_refused(READ_HIDDEN_OP_ID)

#: The metadata fields the answer keeps. Nothing else of Vault's answer is
#: copied into the answer.
_METADATA_FIELDS: Final[tuple[str, ...]] = (
    "version",
    "created_time",
    "deletion_time",
    "destroyed",
)

#: The RFC 3339 form Vault writes its times in, for example
#: ``2026-12-01T10:00:00.123456789Z``: a date, a time, and ``Z`` or an
#: offset with hours 00 to 23 and minutes 00 to 59. ``datetime.fromisoformat``
#: alone also takes a date without a time, a time without a zone, an offset
#: with 60 minutes and other forms.
_TIMESTAMP: Final[re.Pattern[str]] = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
    re.ASCII,
)

READ_HIDDEN_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "keys": {
            "type": "array",
            "items": {"type": "string"},
            "description": "The key names of the secret, sorted. Never a value.",
        },
        "version": {"type": "integer", "minimum": 1},
        "created_time": {"type": "string", "format": "date-time"},
        "deletion_time": {
            "type": ["string", "null"],
            "format": "date-time",
            "description": "When the version was or will be deleted; null when it is not.",
        },
        "destroyed": {"type": "boolean"},
    },
    "required": ["keys", *_METADATA_FIELDS],
    "additionalProperties": False,
}

#: The parameters of ``vault.kv.read``, with examples of a call.
READ_HIDDEN_PARAMETER_SCHEMA: dict[str, Any] = {
    **VAULT_KV_READ_PARAMETER_SCHEMA,
    "examples": [
        {"path": "labs/<name>/login"},
        {"mount": "secret", "path": "apps/<name>/db"},
    ],
}

_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_call": (
        "You need to know which keys a secret has, or whether it exists, and not its values."
    ),
    "next_step": (
        "Pass the path and a key name as a reference to the operation that uses the secret."
    ),
    "when_to_use": (
        "Find out which keys one KV v2 secret has, and which version is current. "
        "Never returns a value. Use this instead of vault.kv.read when you do not "
        "need the values."
    ),
    "parameter_hints": {
        "mount": "Optional. The KV v2 mount; defaults to 'secret'.",
        "path": "Required. The path under the mount (no leading slash, no mount).",
    },
    "output_shape": (
        "{'keys': [<key name>, ...], 'version': <int>, 'created_time': <UTC time>, "
        "'deletion_time': <UTC time|null>, 'destroyed': <bool>}. A deleted or "
        "destroyed latest version gives keys: []."
    ),
    "result_scalars": {"keys": list(_METADATA_FIELDS)},
}


class VaultKvAnswerShapeError(Exception):
    """Vault's answer to a KV v2 read does not have the KV v2 shape.

    MEHO then answers with an error and builds no key list from it: an
    answer of another shape could carry a value where a key name belongs.
    """


def _map(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise VaultKvAnswerShapeError(f"the Vault answer has no {name!r} map")
    return value


def _shape_error(part: str, kind: str) -> VaultKvAnswerShapeError:
    return VaultKvAnswerShapeError(f"the Vault answer has no {kind} at {part!r}")


def _timestamp(value: Any, part: str) -> datetime:
    """The time in *value*, an RFC 3339 text with a time zone."""
    if isinstance(value, str) and _TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(value).astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise _shape_error(part, "valid timestamp")


def _utc_text(moment: datetime) -> str:
    """*moment* written again in UTC, so the answer holds no text of Vault."""
    return moment.isoformat().replace("+00:00", "Z")


def _version(value: Any) -> int:
    # ``bool`` is an ``int`` in Python; a version is a whole number only.
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    raise _shape_error("data.metadata.version", "whole number of 1 or more")


def _destroyed(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise _shape_error("data.metadata.destroyed", "true or false")


def _deletion_time(value: Any) -> datetime | None:
    """``None`` for Vault's empty text (the version is not deleted), else the time."""
    if value == "":
        return None
    return _timestamp(value, "data.metadata.deletion_time")


def _key_names(secret_data: Any, *, gone: bool) -> list[str]:
    """The sorted key names of *secret_data*.

    The data may be missing only for a version that is *gone* (destroyed, or
    deleted at a time that has passed). A gone version has no key names,
    also when the data is there; its shape is still checked.
    """
    if secret_data is None and gone:
        return []
    secret = _map(secret_data, "data.data")
    if not all(isinstance(key, str) for key in secret):
        raise VaultKvAnswerShapeError("the Vault answer has a key at 'data.data' that is no text")
    return [] if gone else sorted(secret)


def hidden_answer(payload: Any) -> dict[str, Any]:
    """The key names and metadata of a ``read_secret_version`` *payload*, without a value.

    The answer is built only from an allow-list, each part checked for its
    type and format: the key names of ``data.data`` (a map with text keys),
    and of ``data.metadata`` the ``version`` (a whole number of 1 or more),
    ``created_time`` (a timestamp), ``deletion_time`` (empty or a timestamp)
    and ``destroyed`` (true or false). Times are written again in UTC from
    the parsed value; an empty ``deletion_time`` becomes ``None``.

    ``data.data`` may be missing only when the version is destroyed, or its
    ``deletion_time`` has passed. Such a version has no key names, also when
    ``data.data`` is there (its shape is still checked). Anything
    else raises :class:`VaultKvAnswerShapeError` for the whole call; the
    error names the part, never a value.
    """
    data = _map(payload.get("data") if isinstance(payload, dict) else None, "data")
    metadata = _map(data.get("metadata"), "data.metadata")
    version = _version(metadata.get("version"))
    created = _timestamp(metadata.get("created_time"), "data.metadata.created_time")
    deleted = _deletion_time(metadata.get("deletion_time"))
    destroyed = _destroyed(metadata.get("destroyed"))
    gone = destroyed or (deleted is not None and deleted <= datetime.now(UTC))
    return {
        "keys": _key_names(data.get("data"), gone=gone),
        "version": version,
        "created_time": _utc_text(created),
        "deletion_time": None if deleted is None else _utc_text(deleted),
        "destroyed": destroyed,
    }


def _is_gone_version(body: Any) -> bool:
    """Whether the body of a Vault 404 proves that the version is gone.

    It does only when ``data.data`` is missing or null, and the version is
    destroyed or its ``deletion_time`` is a valid timestamp that has passed.
    """
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or data.get("data") is not None:
        return False
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        return False
    if metadata.get("destroyed") is True:
        return True
    try:
        deleted = _deletion_time(metadata.get("deletion_time"))
    except VaultKvAnswerShapeError:
        return False
    return deleted is not None and deleted <= datetime.now(UTC)


def _read_version(client: Any, *, path: str, mount: str) -> Any:
    """The answer of Vault to a read of the latest version, also when it is gone.

    Vault answers a deleted or a destroyed version with a 404 that still
    holds the metadata. hvac raises every 404 here, and the read keeps the
    body only when it proves that the version is gone
    (:func:`_is_gone_version`). Any other 404 stays an error, but not the
    one hvac raised: its text and JSON hold the body, and the body can hold
    the key names and values. The read raises a new ``InvalidPath`` with
    the method and address only, as hvac does for a 404 with an empty body,
    and with no link to the first error. So the body reaches no log, no
    caller's error, no audit row and no traceback.
    """
    try:
        return client.secrets.kv.v2.read_secret_version(
            path=path, mount_point=mount, raise_on_deleted_version=True
        )
    except hvac.exceptions.InvalidPath as error:
        if _is_gone_version(error.json):
            return error.json
        refused = hvac.exceptions.InvalidPath("", method=error.method, url=error.url)
    # Raised outside the ``except`` block, so the new error has no
    # ``__context__`` that leads back to the body either.
    raise refused from None


async def vault_kv_read_hidden(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    """Read one KV v2 secret and return its key names and metadata only.

    Op-id: ``vault.kv.read_hidden``. *params* are already checked against
    :data:`READ_HIDDEN_PARAMETER_SCHEMA`.
    Errors raise like :func:`~meho_backplane.connectors.vault.ops.vault_kv_read`.
    """
    mount, path = _extract_mount_and_path(READ_HIDDEN_OP_ID, params)
    enforce_tenant_scope(operator, mount=mount, path=path, read_only=True)
    async with vault_client_for_target(operator, target) as client:
        payload = await to_thread_checked(_read_version, client, path=path, mount=mount)
        record_caller_kv_read(operator, payload)
        return hidden_answer(payload)


async def register_vault_kv_read_hidden_operation(
    *,
    when_to_use: str,
    embedding_service: EmbeddingService | None = None,
) -> None:
    """Upsert ``vault.kv.read_hidden`` into the ``kv`` group.

    It also marks the op as one that refuses ``reveal_secret`` (safe to run
    twice: the module marks it when it is loaded).
    """
    register_reveal_refused(READ_HIDDEN_OP_ID)
    await register_typed_operation(
        product="vault",
        version="1.x",
        impl_id="vault",
        group_key="kv",
        when_to_use=when_to_use,
        embedding_service=embedding_service,
        op_id=READ_HIDDEN_OP_ID,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        handler=vault_kv_read_hidden,
        summary="List the key names and version of one KV v2 secret, never a value.",
        description=(
            "Reads the secret at a KV v2 path with the caller's Vault login and "
            "returns only its key names and version metadata. Never returns a "
            "value, and refuses reveal_secret. Read-only."
        ),
        parameter_schema=READ_HIDDEN_PARAMETER_SCHEMA,
        response_schema=READ_HIDDEN_RESPONSE_SCHEMA,
        tags=["read-only", "metadata"],
        safety_level="safe",
        requires_approval=False,
        llm_instructions=_LLM_INSTRUCTIONS,
    )
