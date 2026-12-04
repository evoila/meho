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
* The answer of Vault must have the KV v2 shape. An answer of another shape
  is an error, never a key list and never an empty read
  (:func:`hidden_answer`).
* A call with ``reveal_secret`` is refused with ``invalid_params``
  (:func:`~meho_backplane.operations._secret_values.register_reveal_refused`).
* The op id is on ``broadcast.events._CREDENTIAL_READ_OPS``, so the flight
  recorder never stores the vendor body (it holds the values), and on
  ``credential_read._VAULT_NO_SECRET_VALUE_OPS``, so the answer counts as one
  without a secret value.
"""

from __future__ import annotations

from typing import Any, Final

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

#: The metadata fields the answer keeps, each with the one type it may have.
#: Nothing else of Vault's answer is copied into the answer.
_METADATA_TYPES: Final[dict[str, type]] = {
    "version": int,
    "created_time": str,
    "deletion_time": str,
    "destroyed": bool,
}
_METADATA_FIELDS: Final[tuple[str, ...]] = tuple(_METADATA_TYPES)
_TYPE_WORDS: Final[dict[type, str]] = {int: "whole number", str: "text", bool: "true or false"}

READ_HIDDEN_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "keys": {
            "type": "array",
            "items": {"type": "string"},
            "description": "The key names of the secret, sorted. Never a value.",
        },
        "version": {"type": ["integer", "null"]},
        "created_time": {"type": ["string", "null"]},
        "deletion_time": {"type": ["string", "null"]},
        "destroyed": {"type": ["boolean", "null"]},
    },
    "required": ["keys"],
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
        "{'keys': [<key name>, ...], 'version': <int|null>, 'created_time': <str|null>, "
        "'deletion_time': <str|null>, 'destroyed': <bool|null>}. A deleted latest "
        "version gives keys: []."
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


def _metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """The four metadata fields, each checked for its one type."""
    checked: dict[str, Any] = {}
    for field, kind in _METADATA_TYPES.items():
        value = metadata.get(field)
        # ``bool`` is an ``int`` in Python; a version is a whole number only.
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise VaultKvAnswerShapeError(
                f"the Vault answer has no {_TYPE_WORDS[kind]} at 'data.metadata.{field}'"
            )
        checked[field] = value
    return checked


def _key_names(secret_data: Any, metadata: dict[str, Any]) -> list[str]:
    """The sorted key names of *secret_data*; none for a deleted or destroyed version."""
    if secret_data is None and (metadata["deletion_time"] or metadata["destroyed"]):
        return []
    secret = _map(secret_data, "data.data")
    if not all(isinstance(key, str) for key in secret):
        raise VaultKvAnswerShapeError("the Vault answer has a key at 'data.data' that is no text")
    return sorted(secret)


def hidden_answer(payload: Any) -> dict[str, Any]:
    """The key names and metadata of a ``read_secret_version`` *payload*, without a value.

    The answer is built only from an allow-list, each part checked for its
    type: the key names of ``data.data`` (a map with text keys), and the
    ``version`` (a whole number), ``created_time`` and ``deletion_time``
    (text) and ``destroyed`` (true or false) of ``data.metadata``. Only a
    version that the metadata marks as deleted or destroyed may have no
    ``data.data`` (``null``); it gives ``keys: []``. Anything else raises
    :class:`VaultKvAnswerShapeError` for the whole call; the error names the
    part, never a value.
    """
    data = _map(payload.get("data") if isinstance(payload, dict) else None, "data")
    metadata = _metadata(_map(data.get("metadata"), "data.metadata"))
    return {"keys": _key_names(data.get("data"), metadata), **metadata}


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
        payload = await to_thread_checked(
            client.secrets.kv.v2.read_secret_version,
            path=path,
            mount_point=mount,
            raise_on_deleted_version=False,
        )
        record_caller_kv_read(operator, payload)
        return hidden_answer(payload)


async def register_vault_kv_read_hidden_operation(
    *,
    when_to_use: str,
    embedding_service: EmbeddingService | None = None,
) -> None:
    """Upsert ``vault.kv.read_hidden`` into the ``kv`` group.

    It also marks the op as one that refuses ``reveal_secret``.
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
