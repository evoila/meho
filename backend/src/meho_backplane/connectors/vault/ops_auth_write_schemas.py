# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""JSON Schema + ``llm_instructions`` for the Vault auth *write* ops.

Split out of :mod:`meho_backplane.connectors.vault.ops_auth_write` so the
handler/registration module stays focused on behaviour and both modules
stay under the file-size budget. The blobs here are pure data --
JSON Schema 2020-12 ``parameter_schema`` / ``response_schema`` documents
and the structured ``llm_instructions`` payload the meta-tools (G0.6-T8)
inline verbatim when an LLM is choosing an op.

Mirrors the schema/``llm_instructions`` shape of the read-side
:mod:`meho_backplane.connectors.vault.ops_auth_schemas` -- ``minLength=1``
/ ``pattern="\\S"`` / ``additionalProperties=False`` input discipline,
a shared optional ``mount`` property, and a when-to-use + parameter-hint
+ output-shape ``llm_instructions`` block per op.

Secret-material discipline (G3.15-T3, #1411): the userpass password
properties carry secret material. The redaction is enforced at the
classification layer (:func:`meho_backplane.broadcast.events.classify_op`
maps ``vault.auth.userpass.write`` / ``.update_password`` to
``credential_write``), not in these schemas -- the schemas only describe
the wire shape. ``generate_secret_id`` writes the new SecretID to the
Vault KV place in ``store.vault_kv``; its answer holds the place, a
fingerprint and the length, never the SecretID. Its ``llm_instructions``
say that each call makes a new SecretID, so an agent does not re-issue it
expecting a stable value.
"""

from __future__ import annotations

from typing import Any

from meho_backplane.connectors.vault.path_params import MOUNT_PATTERN, NAME_PATTERN

__all__ = [
    "VAULT_AUTH_APPROLE_DELETE_LLM_INSTRUCTIONS",
    "VAULT_AUTH_APPROLE_DELETE_PARAMETER_SCHEMA",
    "VAULT_AUTH_APPROLE_DELETE_RESPONSE_SCHEMA",
    "VAULT_AUTH_APPROLE_GENERATE_SECRET_ID_LLM_INSTRUCTIONS",
    "VAULT_AUTH_APPROLE_GENERATE_SECRET_ID_PARAMETER_SCHEMA",
    "VAULT_AUTH_APPROLE_GENERATE_SECRET_ID_RESPONSE_SCHEMA",
    "VAULT_AUTH_APPROLE_WRITE_LLM_INSTRUCTIONS",
    "VAULT_AUTH_APPROLE_WRITE_PARAMETER_SCHEMA",
    "VAULT_AUTH_APPROLE_WRITE_RESPONSE_SCHEMA",
    "VAULT_AUTH_USERPASS_DELETE_LLM_INSTRUCTIONS",
    "VAULT_AUTH_USERPASS_DELETE_PARAMETER_SCHEMA",
    "VAULT_AUTH_USERPASS_DELETE_RESPONSE_SCHEMA",
    "VAULT_AUTH_USERPASS_UPDATE_PASSWORD_LLM_INSTRUCTIONS",
    "VAULT_AUTH_USERPASS_UPDATE_PASSWORD_PARAMETER_SCHEMA",
    "VAULT_AUTH_USERPASS_UPDATE_PASSWORD_RESPONSE_SCHEMA",
]


def _mount_property(default: str) -> dict[str, Any]:
    """Build the shared optional ``mount`` schema property.

    ``mount`` is optional with a per-op default so non-default mounts
    (``auth/userpass-prod``) work without a code change. The pattern
    (:data:`~meho_backplane.connectors.vault.path_params.MOUNT_PATTERN`)
    keeps it one plain mount path; the enclosing schema's
    ``additionalProperties=False`` turns a typo (``{"moutn": "x"}``)
    into a clear validation error instead of a silent default-mount
    dispatch. Identical to the read-side helper -- kept local rather
    than imported to keep the two schema modules independently
    reviewable.
    """
    return {
        "type": "string",
        "minLength": 1,
        "pattern": MOUNT_PATTERN,
        "default": default,
        "description": (
            f"Auth-method mount path (no leading slash, no 'auth/' prefix), "
            f"default {default!r}. Override only when the backend was "
            f"enabled at a non-default path (vault auth enable -path=...). "
            f"Parts split by '/'; no empty, '.' or '..' part, and no '?', '#', "
            f"'%' or backslash."
        ),
    }


def _mount_hint(default: str) -> str:
    return f"Optional. Defaults to {default!r}. Supply only for a non-default mount path."


_USERNAME_PROPERTY: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "pattern": NAME_PATTERN,
    "description": (
        "userpass username (no mount prefix). Forwarded verbatim to hvac's username= argument."
    ),
}

_PASSWORD_PROPERTY: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "pattern": "\\S",
    "description": (
        "The user's password. SECRET MATERIAL: redacted from the audit "
        "row (only a params hash is stored) and from the broadcast feed "
        "(this op classifies credential_write -> aggregate-only). Reaches "
        "Vault verbatim; never echoed in the op response."
    ),
}

_ROLE_NAME_PROPERTY: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "pattern": NAME_PATTERN,
    "description": (
        "AppRole role name (no mount prefix). Forwarded verbatim to hvac's role_name= argument."
    ),
}


# --- userpass.write --------------------------------------------------------

# --- userpass.update_password ----------------------------------------------

VAULT_AUTH_USERPASS_UPDATE_PASSWORD_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "username": _USERNAME_PROPERTY,
        "password": _PASSWORD_PROPERTY,
        "mount": _mount_property("userpass"),
    },
    "required": ["username", "password"],
    "additionalProperties": False,
}

VAULT_AUTH_USERPASS_UPDATE_PASSWORD_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "username": {"type": "string", "description": "The user whose password changed."},
        "mount": {"type": "string", "description": "The mount the user lives on."},
        "password_updated": {"type": "boolean", "description": "Always true on success."},
    },
    "required": ["username", "password_updated"],
    "description": ("Confirms the password rotation. NEVER carries the new password."),
}

VAULT_AUTH_USERPASS_UPDATE_PASSWORD_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_use": (
        "Rotate an existing userpass user's password without touching "
        "their token policies. Use for a password-only change (the user "
        "must already exist). Requires approval. The password is SECRET "
        "-- redacted from the audit row and the broadcast feed "
        "(credential_write), reaches Vault verbatim, never echoed back."
    ),
    "parameter_hints": {
        "username": "Required. The existing userpass username, no mount prefix.",
        "password": "Required. The new password (secret; redacted from audit/broadcast).",
        "mount": _mount_hint("userpass"),
    },
    "output_shape": (
        "On success: {'username': ..., 'mount': ..., 'password_updated': "
        "true} -- never the password. On failure: a connector_error "
        "OperationResult; extras.exception_class is "
        "'VaultAuthBackendNotMountedError' when userpass is not enabled, "
        "'InvalidPath' when the user does not exist under a mounted "
        "backend."
    ),
}


# --- userpass.delete -------------------------------------------------------

VAULT_AUTH_USERPASS_DELETE_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "username": _USERNAME_PROPERTY,
        "mount": _mount_property("userpass"),
    },
    "required": ["username"],
    "additionalProperties": False,
}

VAULT_AUTH_USERPASS_DELETE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "username": {"type": "string", "description": "The user deleted."},
        "mount": {"type": "string", "description": "The mount the user lived on."},
        "deleted": {"type": "boolean", "description": "Always true on success."},
    },
    "required": ["username", "deleted"],
    "description": "Confirms the user removal.",
}

VAULT_AUTH_USERPASS_DELETE_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_use": (
        "Delete a userpass user, revoking their ability to log in. "
        "DANGEROUS, requires approval -- irreversible removal of a login "
        "identity. Vault's delete is idempotent: deleting a "
        "non-existent user is a no-op success."
    ),
    "parameter_hints": {
        "username": "Required. The userpass username to remove, no mount prefix.",
        "mount": _mount_hint("userpass"),
    },
    "output_shape": (
        "On success: {'username': ..., 'mount': ..., 'deleted': true}. On "
        "failure: a connector_error OperationResult; extras.exception_class "
        "is 'VaultAuthBackendNotMountedError' when userpass is not enabled."
    ),
}


# --- approle.write ---------------------------------------------------------

VAULT_AUTH_APPROLE_WRITE_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role_name": _ROLE_NAME_PROPERTY,
        "token_policies": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "description": "Policies bound to tokens this role issues.",
        },
        "token_ttl": {
            "type": "integer",
            "minimum": 0,
            "description": "Default token TTL in seconds (0 = system default).",
        },
        "token_max_ttl": {
            "type": "integer",
            "minimum": 0,
            "description": "Maximum token TTL in seconds (0 = system default).",
        },
        "secret_id_ttl": {
            "type": "integer",
            "minimum": 0,
            "description": "TTL of SecretIDs issued for this role, seconds (0 = unlimited).",
        },
        "secret_id_num_uses": {
            "type": "integer",
            "minimum": 0,
            "description": "Number of times a SecretID can be used (0 = unlimited).",
        },
        "bind_secret_id": {
            "type": "boolean",
            "description": "Whether a SecretID is required at login (default true).",
        },
        "mount": _mount_property("approle"),
    },
    "required": ["role_name"],
    "additionalProperties": False,
}

VAULT_AUTH_APPROLE_WRITE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role_name": {"type": "string", "description": "The role created or updated."},
        "mount": {"type": "string", "description": "The mount the role lives on."},
        "written": {"type": "boolean", "description": "Always true on success."},
    },
    "required": ["role_name", "written"],
    "description": (
        "Confirms the create/update. No SecretID is minted by this op -- "
        "use vault.auth.approle.generate_secret_id for that."
    ),
}

VAULT_AUTH_APPROLE_WRITE_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_use": (
        "Create a new AppRole or update an existing one's token / "
        "SecretID policy and TTL configuration. DANGEROUS, requires "
        "approval -- binding token_policies is a privilege assignment. "
        "Does NOT mint a SecretID (that is generate_secret_id, a separate "
        "op)."
    ),
    "parameter_hints": {
        "role_name": "Required. The AppRole role name, no mount prefix.",
        "token_policies": "Optional. Policy names bound to tokens this role issues.",
        "token_ttl": "Optional. Default token TTL in seconds.",
        "token_max_ttl": "Optional. Maximum token TTL in seconds.",
        "secret_id_ttl": "Optional. TTL of SecretIDs issued for this role, seconds.",
        "secret_id_num_uses": "Optional. How many times a SecretID can be used.",
        "bind_secret_id": "Optional. Whether a SecretID is required at login.",
        "mount": _mount_hint("approle"),
    },
    "output_shape": (
        "On success: {'role_name': ..., 'mount': ..., 'written': true}. On "
        "failure: a connector_error OperationResult; extras.exception_class "
        "is 'VaultAuthBackendNotMountedError' when approle is not enabled."
    ),
}


# --- approle.delete --------------------------------------------------------

VAULT_AUTH_APPROLE_DELETE_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role_name": _ROLE_NAME_PROPERTY,
        "mount": _mount_property("approle"),
    },
    "required": ["role_name"],
    "additionalProperties": False,
}

VAULT_AUTH_APPROLE_DELETE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role_name": {"type": "string", "description": "The role deleted."},
        "mount": {"type": "string", "description": "The mount the role lived on."},
        "deleted": {"type": "boolean", "description": "Always true on success."},
    },
    "required": ["role_name", "deleted"],
    "description": "Confirms the role removal.",
}

VAULT_AUTH_APPROLE_DELETE_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_use": (
        "Delete an AppRole, invalidating its role-id and all issued "
        "SecretIDs. DANGEROUS, requires approval -- irreversible removal "
        "of a machine-login identity. Vault's delete is idempotent: "
        "deleting a non-existent role is a no-op success."
    ),
    "parameter_hints": {
        "role_name": "Required. The AppRole role name to remove, no mount prefix.",
        "mount": _mount_hint("approle"),
    },
    "output_shape": (
        "On success: {'role_name': ..., 'mount': ..., 'deleted': true}. On "
        "failure: a connector_error OperationResult; extras.exception_class "
        "is 'VaultAuthBackendNotMountedError' when approle is not enabled."
    ),
}


# --- approle.generate_secret_id --------------------------------------------

_SECRET_ID_KV_STORE: dict[str, Any] = {
    "type": "object",
    "description": (
        "A KV v2 path on this same Vault target. Other fields at the path "
        "stay; the path is created when it does not exist."
    ),
    "properties": {
        "path": {
            "type": "string",
            "minLength": 1,
            "pattern": "\\S",
            "description": (
                "KV v2 path relative to the mount, inside your tenant's path, for "
                "example 'tenants/<tenant_id>/ci/approle'. No leading slash."
            ),
        },
        "field": {
            "type": "string",
            "minLength": 1,
            "pattern": "\\S",
            "description": "Field the SecretID is written under. Default 'secret_id'.",
        },
        "mount": {
            "type": "string",
            "minLength": 1,
            "pattern": "^(?=.*\\S)[^/]+$",
            "description": "KV v2 mount (one path segment). Default 'secret'.",
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}

VAULT_AUTH_APPROLE_GENERATE_SECRET_ID_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role_name": _ROLE_NAME_PROPERTY,
        "metadata": {
            "type": "object",
            "description": (
                "Optional metadata tied to the SecretID (visible in token "
                "metadata after login). Plain key/value strings."
            ),
            "additionalProperties": {"type": "string"},
        },
        "cidr_list": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "description": "Optional CIDR blocks the SecretID may log in from.",
        },
        "token_bound_cidrs": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "description": "Optional CIDR blocks tokens issued via this SecretID are bound to.",
        },
        "mount": _mount_property("approle"),
        "store": {
            "type": "object",
            "description": (
                "Required. Where MEHO writes the new SecretID. A call without "
                "store.vault_kv is refused before Vault is asked."
            ),
            "properties": {"vault_kv": _SECRET_ID_KV_STORE},
            "required": ["vault_kv"],
            "additionalProperties": False,
        },
    },
    "required": ["role_name"],
    "additionalProperties": False,
    "examples": [
        {
            "role_name": "ci",
            "store": {"vault_kv": {"path": "tenants/<tenant_id>/ci/approle"}},
        }
    ],
}

VAULT_AUTH_APPROLE_GENERATE_SECRET_ID_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "const": "stored",
            "description": "The SecretID was written to Vault.",
        },
        "stored_to": {
            "type": "object",
            "description": (
                "The Vault KV item that holds the SecretID: kind, mount, path, field, version."
            ),
        },
        "value_fingerprint": {
            "type": "string",
            "description": "Keyed fingerprint of the SecretID (HMAC-SHA256), never the SecretID.",
        },
        "length": {"type": "integer", "description": "Length of the SecretID in bytes."},
        "secret_id_accessor": {
            "type": "string",
            "description": (
                "Non-secret accessor for the SecretID (use to revoke without the value)."
            ),
        },
        "secret_id_ttl": {
            "type": "integer",
            "description": "TTL of the issued SecretID in seconds.",
        },
        "role_name": {"type": "string", "description": "The role the SecretID was minted for."},
        "mount": {"type": "string", "description": "The mount the role lives on."},
    },
    "required": ["status", "stored_to", "value_fingerprint", "length", "role_name"],
    "description": (
        "Where the new SecretID is stored, its fingerprint and length, its "
        "accessor and TTL. Never the SecretID."
    ),
}

VAULT_AUTH_APPROLE_GENERATE_SECRET_ID_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_use": (
        "Make a new SecretID for an AppRole so a machine identity can log "
        "in, and store it in Vault KV. DANGEROUS, requires approval. "
        "NON-IDEMPOTENT: each call makes a brand-new SecretID -- calling "
        "twice yields two distinct credentials, so never retry it expecting "
        "a stable value, and never call it to 'read' an existing SecretID "
        "(there is no such read). store.vault_kv is required: MEHO writes "
        "the SecretID there and answers with the place, a fingerprint and "
        "the length. Nobody sees the SecretID: not you, not the approver, "
        "not the audit row. The machine reads it from that Vault place."
    ),
    "parameter_hints": {
        "role_name": "Required. The AppRole to mint a SecretID for, no mount prefix.",
        "metadata": "Optional. String key/value metadata tied to the SecretID.",
        "cidr_list": "Optional. CIDR blocks the SecretID may log in from.",
        "token_bound_cidrs": "Optional. CIDR blocks issued tokens are bound to.",
        "mount": _mount_hint("approle"),
        "store": (
            "Required. {'vault_kv': {'path': ..., 'field': ..., 'mount': ...}}. The "
            "path must be inside your tenant's Vault path. The field (default "
            "'secret_id') is replaced; the other fields of the item stay."
        ),
    },
    "output_shape": (
        "On success: {'status': 'stored', 'stored_to': {'kind': 'vault_kv', "
        "'mount', 'path', 'field', 'version'}, 'value_fingerprint', 'length', "
        "'secret_id_accessor', 'secret_id_ttl', 'role_name', 'mount'}. Never "
        "the SecretID. When the Vault write fails, MEHO destroys the new "
        "SecretID and the error says whether that worked. On failure: a "
        "connector_error OperationResult; extras.exception_class is "
        "'VaultAuthBackendNotMountedError' when approle is not enabled, "
        "'InvalidPath' when the role does not exist under a mounted backend."
    ),
}
