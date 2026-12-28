# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""JSON Schema documents for the synthetic ``targets.*`` typed ops.

``targets.remove`` (the opposite of ``targets.register``) has its own small
parameter and response schemas at the end of this module.

Single source for both the ``endpoint_descriptor.parameter_schema`` (the
dispatcher's validation layer) and the ``meho_targets_register`` MCP
tool's ``inputSchema`` — sharing one object means the two validation
layers cannot drift (the mold the topology graph ops use).

The parameter schema mirrors
:class:`~meho_backplane.targets.schemas.TargetCreate` field-for-field so
an MCP client schema-validating ahead of the call sees the same
constraints the service enforces: required ``name`` / ``product`` /
``host``; the documented optional set; ``additionalProperties: false`` so
the two server-managed inputs the create body forbids —
``fingerprint`` (probe-written) and ``tenant_id`` (JWT-derived) — are
rejected at the schema layer before the handler runs. An omitted optional
takes the ``TargetCreate`` default.
"""

from __future__ import annotations

from typing import Any, Final

from meho_backplane.connectors.schemas import AuthModel
from meho_backplane.targets.schemas import SECRET_FIELD_MAP_MAX_ENTRIES

__all__ = [
    "TARGETS_REGISTER_PARAMETER_SCHEMA",
    "TARGETS_REGISTER_RESPONSE_SCHEMA",
    "TARGETS_REMOVE_PARAMETER_SCHEMA",
    "TARGETS_REMOVE_RESPONSE_SCHEMA",
]

#: ``auth_model`` accepted values, materialised from the enum so the
#: schema tracks :class:`~meho_backplane.connectors.schemas.AuthModel`
#: automatically rather than hard-coding a list that could drift.
_AUTH_MODEL_VALUES: Final[list[str]] = [m.value for m in AuthModel]


TARGETS_REGISTER_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": (
                "Unique target name within the tenant. Immutable after "
                "creation (rename = delete + re-create). This is the "
                "handle every dispatch resolves against (`--target <name>`)."
            ),
        },
        "product": {
            "type": "string",
            "minLength": 1,
            "maxLength": 100,
            "description": (
                "Product token the target speaks, validated against the "
                "registered connector products (e.g. `vmware`, `vault`, "
                "`rke2`, `bind9`). An unknown product is rejected with the "
                "valid set named. Copy it straight out of "
                "`search_connectors` / `list_connectors`."
            ),
        },
        "host": {
            "type": "string",
            "minLength": 1,
            "maxLength": 512,
            "description": (
                "Dialable host or IP. Screened by the SSRF guard: a "
                "non-public destination (private / loopback / link-local / "
                "metadata / CGNAT) is rejected unless the operator "
                "allowlist exempts it. An address MEHO connects to, so every "
                "call waits for a person's approval."
            ),
            "x-meho-caller-address": True,
        },
        "aliases": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Alternate names the target also resolves under.",
        },
        "version": {
            "type": ["string", "null"],
            "maxLength": 100,
            "description": (
                "Optional operator-asserted product version (e.g. `9.0`). "
                "Lets the first probe dispatch against the versioned "
                "connector without a PATCH round-trip; omitted resolves "
                "via the connector's wildcard registration."
            ),
        },
        "port": {
            "type": ["integer", "null"],
            "minimum": 1,
            "maximum": 65535,
            "description": "Optional TCP port; omitted uses the connector default.",
        },
        "fqdn": {
            "type": ["string", "null"],
            "description": (
                "Optional fully-qualified domain name. Screened by the same SSRF guard as `host`."
            ),
            "x-meho-caller-address": True,
        },
        "secret_ref": {
            "type": ["string", "null"],
            "description": (
                "Optional Vault path to the target's credential. Must lie "
                "within the tenant's secret subtree — an out-of-scope ref "
                "is rejected. Omitting it derives the per-tenant default. "
                "An agent or service login whose call runs without a "
                "person's approval may give only that default path."
            ),
        },
        "auth_model": {
            "type": "string",
            "enum": _AUTH_MODEL_VALUES,
            "description": ("Per-target identity model. Defaults to `shared_service_account`."),
        },
        "verify_tls": {
            "type": "boolean",
            "description": (
                "Whether dispatch verifies the target's TLS certificate "
                "chain. Default-secure `true`; setting `false` is a "
                "security-relevant choice that is audited. Mutually "
                "exclusive with `tls_ca_pin`."
            ),
        },
        "tls_ca_pin": {
            "type": ["string", "null"],
            "description": (
                "Optional PEM CA bundle to trust for this target (the "
                "secure way to reach a self-signed / internal-CA "
                "appliance — verification stays on against the pin). "
                "Mutually exclusive with `verify_tls=false`."
            ),
        },
        "tls_server_name": {
            "type": ["string", "null"],
            "maxLength": 512,
            "description": (
                "Optional TLS SNI / cert-verification hostname, decoupled "
                "from `host` (for an appliance whose cert pins an FQDN-CN "
                "while it only accepts `Host: <IP>`). Omitted derives it "
                "from `host`."
            ),
        },
        "vpn_required": {
            "type": "boolean",
            "description": (
                "Whether a VPN must be up to reach the target. Default "
                "`false`. A record for the people and agents that read the "
                "target; dispatch does not act on it."
            ),
        },
        "extras": {
            "type": "object",
            "description": (
                "Optional free-form connector-specific metadata. A connector can "
                "read rules from it, so the approval card shows every key and value."
            ),
        },
        "notes": {
            "type": ["string", "null"],
            "description": "Optional free-text operator notes.",
        },
        "preferred_impl_id": {
            "type": ["string", "null"],
            "maxLength": 200,
            "description": (
                "Optional connector-implementation override, validated "
                "against the impls registered for `product`."
            ),
        },
        "secret_field_map": {
            "type": "object",
            "maxProperties": SECRET_FIELD_MAP_MAX_ENTRIES,
            "additionalProperties": {"type": "string", "minLength": 1, "maxLength": 200},
            "description": (
                "Optional `{connector_field: secret_field}` map, for a secret "
                "whose field names differ from the ones the connector reads. "
                "Field names only, never values."
            ),
        },
        "background_secret_ref": {
            "type": ["string", "null"],
            "description": (
                "Optional Vault path of a second, read-only login that only the "
                "hourly topology refresh uses. Must lie within the tenant's "
                "secret path and must not be the secret of `secret_ref`. The account "
                "must be read-only in the vendor system; MEHO cannot check that. "
                "An agent or service login may give it only when a person "
                "approves the call."
            ),
        },
        "flight_recorder_capture": {
            "type": ["boolean", "null"],
            "description": (
                "Optional capture setting for this target: `true` on, `false` "
                "off, `null` or omitted follows the instance setting."
            ),
        },
    },
    "required": ["name", "product", "host"],
    "additionalProperties": False,
}


TARGETS_REGISTER_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target_id": {
            "type": "string",
            "description": "UUID of the newly-registered target row.",
        },
        "name": {"type": "string"},
        "product": {"type": "string"},
        "host": {"type": "string"},
        "tenant_id": {
            "type": "string",
            "description": (
                "Owning tenant — taken from the caller's identity, never "
                "from params (cross-tenant registration is structurally "
                "impossible)."
            ),
        },
        "secret_ref": {
            "type": ["string", "null"],
            "description": (
                "The secret_ref MEHO stored: the Vault path it reads the "
                "target's credential from. `null` when the target has no "
                "credential."
            ),
        },
        "secret_ref_derived": {
            "type": "boolean",
            "description": (
                "True when MEHO built secret_ref from the target name "
                "(`tenants/<tenant_id>/<name>`), because no secret_ref was "
                "given. Store the credential at that path, or set the path "
                "where it is."
            ),
        },
        "next_step": {
            "type": "string",
            "description": (
                "What to do next. A new target is not probed yet: run "
                "`targets.probe` with its name to detect the product and "
                "version."
            ),
        },
        "warnings": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Only present when a setting is allowed but risky, for example a "
                "Keycloak target that manages the realm MEHO itself signs in with. "
                "Tell the person about each line."
            ),
        },
    },
    "required": [
        "target_id",
        "name",
        "product",
        "host",
        "tenant_id",
        "secret_ref",
        "secret_ref_derived",
        "next_step",
    ],
}


TARGETS_REMOVE_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target_id": {
            "type": "string",
            "format": "uuid",
            "description": (
                "UUID of the target to remove, as `list_targets` returns it in "
                "`id` with `include_id: true`. Never the name: a name or alias "
                "could point at another target. Only targets of your own tenant are found."
            ),
        },
        "force": {
            "type": "boolean",
            "default": False,
            "description": (
                "Remove the target even when topology records (`graph_node` "
                "rows) point at it. Default `false`: the call fails and names "
                "the count. The topology records stay as they are."
            ),
        },
    },
    "required": ["target_id"],
    "additionalProperties": False,
    "examples": [{"target_id": "<target-uuid>"}],
}


TARGETS_REMOVE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["removed", "unchanged"],
            "description": (
                "`removed` when the target was removed now; `unchanged` when "
                "no live target with this id exists in your tenant."
            ),
        },
        "target_id": {
            "type": "string",
            "description": "The `target_id` from the call.",
        },
        "name": {
            "type": ["string", "null"],
            "description": "Name of the removed target; `null` when `unchanged`.",
        },
    },
    "required": ["status", "target_id", "name"],
}
