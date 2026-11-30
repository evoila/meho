# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Secret scrubbing for keycloak read-op output (G3.13-T2 #1394).

The curated read ops return the Admin REST representations an operator
would otherwise read with ``kcadm.sh get``. Those representations carry
**secret material** that has no place in an op result, an audit row, or
the broadcast feed:

* ``ClientRepresentation.secret`` — the confidential client's secret.
  Present on ``GET /admin/realms/{realm}/clients`` and
  ``GET /admin/realms/{realm}/clients/{id}`` for ``confidential`` clients.
* ``UserRepresentation.credentials`` — the list of credential records
  (password hashes, OTP seeds, etc.). The Admin API does not return these
  on the default ``GET /users`` listing, but it *can* on a single-user
  fetch or a future param change, so the read ops scrub it
  unconditionally rather than relying on Keycloak's default projection.
* ``secret`` on any nested representation (e.g. an OIDC identity-provider
  config carried inside a client) — caught by the recursive walk.

Why scrub at the connector boundary
====================================

MEHO's general posture is to redact secret material at the
classification / broadcast layer (the ``credential_mint`` /
``credential_write`` classifiers). That posture fits ops where the
secret *is* the payload the operator asked for (``vault.token.create``
returns the token; the broadcast redacts it but the caller still gets
it). The keycloak read ops are the opposite case: the secret is
**incidental** to a config read the operator never needs the secret for.
Returning the secret in the op ``result`` — even with downstream
broadcast redaction — would still place it in the synchronous response
the caller receives. So these ops scrub at the source: the secret never
enters the :class:`~meho_backplane.connectors.schemas.OperationResult` in
the first place.

The scrub is non-destructive to the operator's intent: every other field
of the representation (flows, redirect URIs, protocol mappers, scope
assignments, role mappings) passes through untouched.
"""

from __future__ import annotations

from typing import Any

from meho_backplane.broadcast.events import (
    has_snmp_word,
    is_secret_param_name,
    is_snmp_community_key,
    number_name_is_secret,
)

__all__ = [
    "PASSWORD_POLICY_FIELD",
    "REDACTED",
    "redact_preview_fields",
    "redact_secret_fields",
    "redact_trace_fields",
]

#: Sentinel written in place of a scrubbed secret value. A non-empty
#: marker (rather than dropping the key) keeps the shape stable so a
#: caller can see that a secret *existed* without learning its value.
REDACTED = "***REDACTED***"

#: Field names whose value (scalar **or** subtree) is secret material and
#: is replaced wholesale with :data:`REDACTED` wherever it appears in a
#: representation. Matched **case-insensitively** (lowercased here): a
#: representation is ``additionalProperties: true``, so a credential field
#: can arrive under any casing and the scrub must not depend on Keycloak's
#: camelCase convention to catch it. Replacing the whole value rather than
#: descending keeps a ``credentials`` *list* of hash records from leaking
#: any element, and a scalar ``secret`` from leaking its value.
#:
#: Two families of key are covered:
#:
#: * **Keycloak representation secret fields** — the camelCase keys the
#:   Admin REST representations use for credential material.
#: * **Generic credential param spellings** — well-known credential key
#:   names that the generic params-echo default also scrubs (it matches
#:   them, and more, via
#:   :func:`~meho_backplane.broadcast.events.is_secret_param_name`).
#:   Notably ``password``: a ``RealmRepresentation.smtpServer`` is a
#:   ``Map<String,String>`` that stores the SMTP relay password under the
#:   ``password`` key, and a representation is ``additionalProperties: true``
#:   so a ``password`` can appear anywhere. Including these here makes the
#:   bespoke keycloak preview builders (#1857) at least as strict as the
#:   generic echo they bypass, so no ``password``-keyed secret lands in the
#:   durable ``ApprovalRequest.proposed_effect`` row.
_SECRET_FIELDS: frozenset[str] = frozenset(
    {
        # Keycloak representation secret fields (camelCase, as Keycloak emits).
        "secret",  # ClientRepresentation.secret (confidential client secret)
        # ClientRepresentation.attributes: the old client secret, kept while
        # a secret rotation is in progress.
        "client.secret.rotated",
        "credentials",  # UserRepresentation.credentials (list of credential records)
        "value",  # CredentialRepresentation.value (raw credential value)
        "secretdata",  # CredentialRepresentation.secretData (hash + salt blob)
        "credentialdata",  # CredentialRepresentation.credentialData (algo metadata)
        # Generic credential param spellings the generic echo also masks,
        # so the bespoke path scrubs at least these.
        # `password` closes the RealmRepresentation.smtpServer.password leak.
        "password",
        "passwd",
        "pwd",
        "client_secret",
        "secret_id",
        "secretid",
        "token",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "session_token",
        "private_key",
    }
)


def redact_secret_fields(value: Any) -> Any:
    """Return *value* with Keycloak secret material scrubbed, recursively.

    Walks dicts and lists. For every dict, a key matching
    :data:`_SECRET_FIELDS` (case-insensitively) has its whole value
    replaced with :data:`REDACTED`; every other value is walked
    recursively so a secret nested inside a protocol mapper, an
    identity-provider config, or a ``smtpServer`` map is still caught.

    Scalars (``str`` / ``int`` / ``bool`` / ``None``) pass through
    unchanged. The input is not mutated — a new structure is returned so
    the handler's scrub can never accidentally leave a half-redacted
    object aliased somewhere else.

    Used for the result of a read operation. It does not use the shared
    name rule: the dispatcher hides those fields in the normal answer and
    keeps their values, so a person who asks with ``reveal_secret: true``
    still gets them. A value replaced here is gone for good.
    """
    return _redact(value, _SECRET_FIELDS, shared=False)


#: The one field a realm card shows on purpose: the text of the realm's
#: password rules (for example ``length(8) and digits(1)``), at the top
#: level of the realm. It holds no password, but the shared name rule
#: hides it because it has "password" in its name. The realm cards put
#: it back after the scrub (``show_password_policy`` in
#: ``ops_write_realm_smtp``), so the approver can read the rules the
#: realm will get. The same name deeper in the realm stays hidden.
PASSWORD_POLICY_FIELD = "passwordPolicy"


def redact_preview_fields(value: Any) -> Any:
    """Return *value* with secrets masked for an approval preview.

    The same walk as :func:`redact_secret_fields`, and every key the
    shared name rule marks as secret is masked too
    (:func:`_is_shared_secret`). A preview has no reveal, so it hides
    everything at the source.
    """
    return _redact(value, _SECRET_FIELDS, shared=True)


#: Field names masked only in the flight recorder trace, on top of
#: :data:`_SECRET_FIELDS`. They are personal data, not secrets: the
#: operation that reads them leaves them out of its result, but the trace
#: stores the whole vendor answer, so the mask must hide them there too.
#: ``lastIPFailure`` is the IP address of a user's last failed sign-in
#: (``GET /attack-detection/brute-force/users/{id}``). ``representation`` is
#: the JSON text of what an admin event changed; it can hold a password
#: (``GET /admin-events``).
_TRACE_ONLY_FIELDS: frozenset[str] = frozenset({"lastipfailure", "representation"})


def redact_trace_fields(value: Any) -> Any:
    """Return *value* with secrets and trace-only personal fields masked.

    The same walk as :func:`redact_preview_fields`, with
    :data:`_TRACE_ONLY_FIELDS` masked too. Used for the vendor answer the
    flight recorder stores.
    """
    return _redact(value, _SECRET_FIELDS | _TRACE_ONLY_FIELDS, shared=True)


def _redact(value: Any, fields: frozenset[str], *, shared: bool, in_snmp: bool = False) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                REDACTED
                if isinstance(key, str)
                and (
                    key.lower() in fields
                    or (shared and _is_shared_secret(value, key, item, in_snmp=in_snmp))
                )
                else _redact(item, fields, shared=shared, in_snmp=in_snmp or has_snmp_word(key))
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item, fields, shared=shared, in_snmp=in_snmp) for item in value]
    return value


def _is_shared_secret(node: dict[Any, Any], key: str, item: Any, *, in_snmp: bool) -> bool:
    """True when the shared name rule hides *item* under *key* in *node*.

    The rule every other place uses
    (:func:`~meho_backplane.broadcast.events.is_secret_param_name`), and a
    bare ``community`` in an SNMP place
    (:func:`~meho_backplane.broadcast.events.is_snmp_community_key`: next
    to an SNMP field, or under a key with an SNMP word, *in_snmp*). A
    string, an object or a list there is hidden. A number is hidden when
    the name names the secret
    (:func:`~meho_backplane.broadcast.events.number_name_is_secret`).
    ``true`` and ``false`` stay readable, as does a number of a setting.
    """
    if isinstance(item, bool) or not (
        is_secret_param_name(key) or is_snmp_community_key(node, key, in_snmp=in_snmp)
    ):
        return False
    if isinstance(item, (int, float)):
        return number_name_is_secret(key)
    return isinstance(item, (str, dict, list))
