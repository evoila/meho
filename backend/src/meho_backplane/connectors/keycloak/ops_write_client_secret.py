# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The client secret of ``keycloak.client.create`` / ``.update`` as a reference.

A confidential client has a secret. The caller names where it is stored,
and the value never passes through the caller:

* ``client_secret_ref`` is ``<path>#<field>`` or ``<kind>:<path>#<field>``,
  for example ``vault:<path>#<field>``. Without ``#<field>`` MEHO reads the
  field :data:`DEFAULT_CLIENT_SECRET_FIELD`. ``client_secret_mount`` is the
  Vault KV-v2 mount.
* The handler reads the value under the operator's identity, only in the
  call a person approved, and puts it into ``secret`` of the body MEHO
  sends to Keycloak. The request, the approval card and the audit row hold
  the reference or a hash of it.

A call that sets both ``client_secret_ref`` and ``representation.secret``,
a reference with no path or no field name, or one with a second ``#``, is
refused before it waits for approval (:func:`client_secret_ref_problem`).
The handlers refuse it too. No refusal text repeats a value.

Both ops have the class ``credential_write`` (:mod:`.op_classes`), so a
waiting request keeps its params only in the encrypted one-time store, also
a plain ``representation.secret``. They carry the tag
:data:`CLIENT_SECRET_TAG`: the flight recorder keeps no body of their calls,
and an error answer of Keycloak comes back without Keycloak's text, which
could repeat the secret MEHO sent. The errors MEHO writes itself
(:exc:`KeycloakClientCallError`) keep their text.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from meho_backplane.connectors._shared.vault_creds import (
    DEFAULT_KV_MOUNT,
    load_param_secret_data,
    strip_credential_value,
)
from meho_backplane.operations._park_check import register_park_check
from meho_backplane.own_message import ConnectorOwnMessage

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.keycloak.session import KeycloakTargetLike
    from meho_backplane.operations._preview import PreviewContext

__all__ = [
    "CLIENT_SECRET_MOUNT_PARAM",
    "CLIENT_SECRET_PROPS",
    "CLIENT_SECRET_REF_PARAM",
    "CLIENT_SECRET_TAG",
    "DEFAULT_CLIENT_SECRET_FIELD",
    "KeycloakClientCallError",
    "client_secret_card_fields",
    "client_secret_ref_problem",
    "requested_with_secret_mark",
    "with_client_secret",
]

CLIENT_SECRET_REF_PARAM: Final = "client_secret_ref"
CLIENT_SECRET_MOUNT_PARAM: Final = "client_secret_mount"

#: The field MEHO reads when the reference names none.
DEFAULT_CLIENT_SECRET_FIELD: Final = "client_secret"

#: Marks an op that sends a secret (``SECRET_FAMILY_TAGS`` of the flight recorder).
CLIENT_SECRET_TAG: Final = "credential-write"

#: Stands for the secret in a check that runs before MEHO reads it. An
#: object of its own, so it is never equal to a stored secret.
_SECRET_MARK: Final = object()

CLIENT_SECRET_PROPS: dict[str, Any] = {
    CLIENT_SECRET_REF_PARAM: {
        # The caller names the secret MEHO reads, so a call that sets
        # it waits for a person (meho_backplane.operations.secret_ref).
        "x-meho-secret-ref": True,
        "type": "string",
        "minLength": 1,
        "description": (
            "Reference to the stored client secret: '<path>#<field>' or "
            "'<kind>:<path>#<field>', for example 'vault:<path>#<field>'. MEHO "
            "reads it under your identity and sets it as the client's secret, so "
            "the value never passes through you. Default field: "
            f"'{DEFAULT_CLIENT_SECRET_FIELD}'. Do not send representation.secret with it."
        ),
    },
    CLIENT_SECRET_MOUNT_PARAM: {
        "type": "string",
        "description": (
            f"Vault KV-v2 mount point of the client secret (default '{DEFAULT_KV_MOUNT}')."
        ),
    },
}


class KeycloakClientCallError(ConnectorOwnMessage, ValueError):
    """A client write cannot run as it was called.

    MEHO wrote the text, and it repeats no value of the call.
    """


@dataclass(slots=True)
class _ClientSecretTarget:
    """Carries the reference of one call to the credential read, with the target's name."""

    name: str
    host: str
    secret_ref: str | None


def _split_ref(raw: Any) -> tuple[str, str]:
    """The store reference and the field name of ``<ref>[#<field>]``; ``""`` for a missing part."""
    text = raw.strip() if isinstance(raw, str) else ""
    ref, sep, field = text.rpartition("#")
    if not sep:
        return text, DEFAULT_CLIENT_SECRET_FIELD
    return ref.strip(), field.strip()


def client_secret_ref_problem(params: dict[str, Any]) -> str | None:
    """Why a call with ``client_secret_ref`` cannot run, or ``None``. Reads no store."""
    if params.get(CLIENT_SECRET_REF_PARAM) is None:
        return None
    ref, field = _split_ref(params[CLIENT_SECRET_REF_PARAM])
    if not ref or not field or ref.endswith(":") or "#" in ref:
        return (
            f"{CLIENT_SECRET_REF_PARAM} must name a stored secret as '<path>#<field>', "
            "for example 'vault:<path>#<field>'"
        )
    representation = params.get("representation")
    if isinstance(representation, dict) and any(
        isinstance(key, str) and key.lower() == "secret" for key in representation
    ):
        return (
            f"send the client secret once: as {CLIENT_SECRET_REF_PARAM}, "
            "without representation.secret"
        )
    return None


def requested_with_secret_mark(params: dict[str, Any]) -> dict[str, Any]:
    """The representation the call sends, with a mark as ``secret`` when a reference sets it.

    The check of MEHO's own sign-in clients judges the keys a call changes.
    With the mark it counts the reference as a change of the secret, before
    MEHO reads the stored value.
    """
    representation = params.get("representation")
    requested = dict(representation) if isinstance(representation, dict) else {}
    if params.get(CLIENT_SECRET_REF_PARAM) is not None:
        requested["secret"] = _SECRET_MARK
    return requested


async def with_client_secret(
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
    representation: dict[str, Any],
) -> dict[str, Any]:
    """*representation* with the stored secret set, when the call names one.

    Raises :exc:`KeycloakClientCallError` when the field is missing, empty
    or no text, and
    :exc:`~meho_backplane.connectors._shared.vault_creds.SecretRefReadError`
    when the caller may not name the secret or the store does not answer.
    """
    if params.get(CLIENT_SECRET_REF_PARAM) is None:
        return representation
    problem = client_secret_ref_problem(params)
    if problem is not None:
        raise KeycloakClientCallError(problem)
    # The field is split off here: a Vault path cannot carry a '#'.
    ref, field = _split_ref(params[CLIENT_SECRET_REF_PARAM])
    stored = await load_param_secret_data(
        _ClientSecretTarget(name=target.name, host=target.host, secret_ref=ref),
        operator,
        param=CLIENT_SECRET_REF_PARAM,
        mount=(params.get(CLIENT_SECRET_MOUNT_PARAM) or "").strip() or DEFAULT_KV_MOUNT,
    )
    value = stored.get(field) if isinstance(stored, dict) else None
    secret = strip_credential_value(value) if isinstance(value, str) else ""
    if not secret:
        raise KeycloakClientCallError(
            f"the secret that {CLIENT_SECRET_REF_PARAM} names has no usable text in the field "
            f"after '#' (without one, MEHO reads '{DEFAULT_CLIENT_SECRET_FIELD}'). "
            "Nothing was changed."
        )
    return {**representation, "secret": secret}


def client_secret_card_fields(params: dict[str, Any]) -> dict[str, str]:
    """What the approval card shows about the secret: where it is stored, never the value."""
    return {
        name: value.strip()
        for name in (CLIENT_SECRET_REF_PARAM, CLIENT_SECRET_MOUNT_PARAM)
        if isinstance(value := params.get(name), str) and value.strip()
    }


async def _create_park_check(ctx: PreviewContext) -> str | None:
    return client_secret_ref_problem(ctx.params)


# ``keycloak.client.update`` runs the same check from its own check before
# approval (:mod:`.ops_meho_own_login_guard`).
register_park_check("keycloak.client.create", _create_park_check)
