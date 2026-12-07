# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Param validation + canonical hashing + policy gate for the G0.6 dispatcher.

Three small responsibilities the dispatcher (T5, #396) consults per
call:

* :func:`compute_audit_params_hash` / :func:`compute_params_hash` --
  keyed hashes (HMAC-SHA256 with a server key) over canonicalised
  params. The audit hash goes on audit records; it leaves secret-named
  values out, so two calls with the same other values get the same
  hash. The approval hash covers every value; an approval request
  stores it and checks it again before the approved call runs.
  :func:`params_hash_matches` does that check.
* :func:`validate_params` -- jsonschema 2020-12 (OpenAPI 3.1
  compatible) validation. Returns a list of structured error dicts;
  empty list = valid.
* :func:`policy_gate` -- G11.2-T3 per-(principal, op, target) verdict
  resolution: effective = user-role-allows ∩ agent-permission ∩
  op-requirement. Returns the three-state
  :class:`~meho_backplane.db.models.PermissionVerdict` so the
  dispatcher can handle ``auto-execute``, ``needs-approval``, and
  ``deny`` paths distinctly. G7 / G10 will extend the gate further
  without re-touching every dispatch call site.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Callable
from typing import Any, Final

import structlog
from jsonschema import Draft202012Validator
from referencing.exceptions import Unresolvable
from sqlalchemy import select

from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import Operator, PrincipalKind, is_human_principal
from meho_backplane.auth.permissions import _more_restrictive, resolve_verdict
from meho_backplane.broadcast.events import scrub_secret_named_values
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict
from meho_backplane.op_classes import is_root_shell
from meho_backplane.operations._errors import _sanitize_free_text
from meho_backplane.operations._param_errors import describe_violation
from meho_backplane.operations.caller_address import has_caller_address
from meho_backplane.operations.rights_change_console import (
    CONSOLE_RUN_REASON,
    console_check,
    keep_console_run_sign_in,
    runs_at_once_in_console,
)
from meho_backplane.operations.role_floors import (
    reader_change_denial,
    requester_change_denial,
    requester_check_denial,
    role_floor_denial,
)
from meho_backplane.policy.fixed_rules import (
    POLICY_CHANGE_WAITS,
    RIGHTS_CHANGE_WAITS,
    TARGET_RIGHTS_WAITS,
    fixed_rule_for,
)
from meho_backplane.policy.stamp import forget_rule
from meho_backplane.policy.switches import custom_policy_on
from meho_backplane.sandbox_mode import sandbox_mode_active
from meho_backplane.settings import get_settings

# Read-class HTTP verbs.
_READ_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD"})

_log = structlog.get_logger(__name__)

__all__ = [
    "CREDENTIAL_WAIT_NOTE",
    "TOKEN_CALL_WAIT",
    "InstallKeyMissingError",
    "InvalidOpSchemaError",
    "ParamsCheck",
    "compute_address_mark",
    "compute_audit_digest_hash",
    "compute_audit_params_hash",
    "compute_params_hash",
    "compute_value_fingerprint",
    "derive_install_key",
    "ingested_schema_for_validation",
    "params_check_errors",
    "params_errors",
    "params_hash_candidates",
    "params_hash_matches",
    "params_problem",
    "policy_gate",
    "register_params_check",
    "validate_params",
    "waits_only_for_token_call",
    "warn_if_params_hash_key_missing",
]

#: A check of one op's params that its JSON schema cannot express. It gets
#: the params and returns the entry of :func:`params_problem` for the first
#: problem, or ``None`` when the params pass. It must not do I/O.
ParamsCheck = Callable[[dict[str, Any]], dict[str, Any] | None]

_PARAMS_CHECKS: dict[str, ParamsCheck] = {}

#: Label for the key derivation in :func:`_params_hash_key`. It keeps this
#: key different from any other key made from the same secret.
_PARAMS_HASH_KEY_LABEL: Final[bytes] = b"meho-params-hash-key-v1"

#: Prefix for :func:`compute_audit_digest_hash`, so its output never equals a
#: params hash of the same text.
_DIGEST_HASH_PREFIX: Final[bytes] = b"meho-audit-digest-v1\x00"

#: Prefix for :func:`compute_value_fingerprint`, so a value's fingerprint never
#: equals a params hash or a digest hash of the same bytes.
_VALUE_FINGERPRINT_PREFIX: Final[bytes] = b"meho-secret-value-v1\x00"

#: The value of ``proposed_effect["waits_because"]`` on a request that waits
#: only because a person sent a ``caution`` call with a token (#3980). The
#: same person may approve such a request with a click in the web interface
#: (:func:`~meho_backplane.operations.approval_queue._check_self_approval`).
TOKEN_CALL_WAIT: Final[str] = "token_call"


class InstallKeyMissingError(RuntimeError):
    """``PARAMS_HASH_KEY`` is not set, so :func:`derive_install_key` has no key."""

    def __init__(self) -> None:
        super().__init__("PARAMS_HASH_KEY is not set")


class InvalidOpSchemaError(Exception):
    """The stored ``parameter_schema`` itself is broken — not the params.

    Raised by :func:`validate_params` when jsonschema's reference
    machinery cannot resolve a ``$ref`` inside the descriptor's stored
    schema (``referencing.exceptions.Unresolvable`` —
    ``PointerToNowhere`` / ``NoSuchAnchor``). The classic producer is a
    descriptor ingested before #3095's component bundling: its body
    schema carries ``$ref: "#/components/schemas/X"`` but ``X`` was
    never materialized into the stored document, so *no* input could
    ever validate. Callers map this to a structured
    ``invalid_op_schema`` error (the descriptor is at fault; the
    caller's params were never judged) instead of letting the
    referencing error escape as an HTTP 500.

    ``missing_ref`` carries the offending ``$ref`` in the spelling a
    spec author would recognise (``#/...``).
    """

    def __init__(self, missing_ref: str) -> None:
        self.missing_ref = missing_ref
        super().__init__(f"stored parameter_schema contains an unresolvable $ref: {missing_ref}")


def _canonical_params(params: Any) -> bytes:
    """Return the canonical JSON bytes of *params* that every params hash covers.

    ``json.dumps(..., sort_keys=True, default=str, separators=(",", ":"))``.
    ``default=str`` covers non-JSON natives (e.g. :class:`datetime` or
    :class:`uuid.UUID`) the caller may slip in without forcing every call
    site to pre-stringify them.
    """
    return json.dumps(params, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")


def _derive_key(source: str) -> bytes:
    return hmac.new(_PARAMS_HASH_KEY_LABEL, source.encode("utf-8"), hashlib.sha256).digest()


def _params_hash_key() -> bytes:
    """Return the server key for the params hashes and value fingerprints.

    The key is HMAC-SHA256 of ``PARAMS_HASH_KEY`` under
    :data:`_PARAMS_HASH_KEY_LABEL`. ``PARAMS_HASH_KEY`` is a secret of its
    own (the Helm chart makes it once, in ``<release>-core-params-hash``), so
    a new database password leaves the key, and every hash and fingerprint,
    as it is. Every pod of an install gets the same key, so hashes stay
    comparable inside the install. The key is never stored or sent anywhere.

    Without ``PARAMS_HASH_KEY`` the key comes from ``DATABASE_URL`` instead
    (:func:`_database_url_key`), and it changes when ``DATABASE_URL`` changes.
    """
    own_key = get_settings().params_hash_key
    if own_key:
        return _derive_key(own_key)
    return _database_url_key()


def _database_url_key() -> bytes:
    """The key made from ``DATABASE_URL``: the key without ``PARAMS_HASH_KEY``."""
    return _derive_key(get_settings().database_url)


def derive_install_key(label: bytes) -> bytes:
    """Return a key of this install for one purpose, named by *label*.

    The key is HMAC-SHA256 of *label* under the key made from
    ``PARAMS_HASH_KEY``, so every pod of an install gets the same key and
    no two labels share one. The first-start destination check uses it
    (:mod:`meho_backplane.first_start`).

    It needs ``PARAMS_HASH_KEY``: it never uses the key made from
    ``DATABASE_URL``. Without ``PARAMS_HASH_KEY`` it raises
    :class:`InstallKeyMissingError`.
    """
    own_key = get_settings().params_hash_key
    if not own_key:
        raise InstallKeyMissingError
    return hmac.new(_derive_key(own_key), label, hashlib.sha256).digest()


def warn_if_params_hash_key_missing(params_hash_key: str) -> bool:
    """Log one warning when *params_hash_key* is empty; return whether it is set.

    Called at start with ``settings.params_hash_key``. MEHO still starts:
    the params hashes then use the key made from ``DATABASE_URL``, and the
    first-start destination check does not run.
    """
    if params_hash_key:
        return True
    _log.warning(
        "params_hash_key_missing",
        reason=(
            "PARAMS_HASH_KEY is not set; params hashes use a key made from "
            "DATABASE_URL, and the first-start destination check does not run"
        ),
    )
    return False


def _keyed_params_hash(params: Any) -> str:
    """HMAC-SHA256 hex digest of the canonical *params* under the server key."""
    return hmac.new(_params_hash_key(), _canonical_params(params), hashlib.sha256).hexdigest()


def compute_params_hash(params: dict[str, Any]) -> str:
    """Return the keyed hash that ties an approval request to the exact call.

    HMAC-SHA256 under the server key (:func:`_params_hash_key`) over the
    canonical JSON of *params*, with every value included. The approval
    queue stores it on the request and checks it again before the approved
    call runs (:func:`params_hash_matches`), so a call that differs in any
    value, a secret value too, does not match. Without the server key the
    hash cannot be computed again from the params.

    For a hash that is only written to an audit record, use
    :func:`compute_audit_params_hash`.
    """
    return _keyed_params_hash(params)


def compute_audit_params_hash(params: Any) -> str:
    """Return the keyed hash written to audit records as ``params_hash``.

    Like :func:`compute_params_hash`, but every secret-named value is
    replaced with a fixed marker first. The name check and the value rule
    are the ones the broadcast params scrub and the approval preview use
    (:func:`~meho_backplane.broadcast.events.scrub_secret_named_values`):
    ``password``, ``client_secret``, ``api_key`` and similar names. So the
    hash covers the parameter names and the other values only: two calls
    with the same other values get the same hash, whatever their secret
    values are. For params without secret-named values it equals
    :func:`compute_params_hash`.

    Two dispatches with the same params land the same hash, which
    correlates retries, composite sub-calls and reruns without storing the
    params on the audit row.
    """
    masked, _secret_found = scrub_secret_named_values(params)
    return _keyed_params_hash(masked)


def compute_audit_digest_hash(value: str) -> str:
    """Return the keyed hash an audit record stores in place of *value*.

    For values that are computed from a call's params elsewhere, where the
    params themselves are not at hand: the satellite runner's params digest,
    its effect chain ``record_hash`` and the work item's signature. The audit
    row stores HMAC-SHA256 under the server key (with its own prefix)
    instead, so the stored value cannot be computed again from the params
    without the server key. Equal values still give equal hashes inside one
    install.
    """
    message = _DIGEST_HASH_PREFIX + value.encode("utf-8")
    return hmac.new(_params_hash_key(), message, hashlib.sha256).hexdigest()


def compute_value_fingerprint(value: bytes) -> str:
    """Return the keyed fingerprint an answer carries in place of a secret value.

    For an operation that moves or stages a secret value and must say which
    value it was without showing it: the secret broker and the Kubernetes
    kubeconfig read. HMAC-SHA256 under the server key, with its own prefix,
    over the exact bytes. Equal values give equal fingerprints inside one
    install, so an auditor can match two rows that carried the same value.
    Without the server key the fingerprint cannot be computed again from a
    value, so a stored fingerprint tells nothing about a short or common
    value.
    """
    message = _VALUE_FINGERPRINT_PREFIX + value
    return hmac.new(_params_hash_key(), message, hashlib.sha256).hexdigest()


#: Prefix for :func:`compute_address_mark`, so a mark never equals another
#: keyed hash of the same text.
_ADDRESS_MARK_PREFIX: Final[bytes] = b"meho-spec-address-v1\x00"


#: The work factor of :func:`compute_address_mark` (scrypt: 16 MiB of memory,
#: a few tens of milliseconds per mark), so a guess at a left-out password
#: costs as much to test as one mark.
_ADDRESS_MARK_SCRYPT_N: Final[int] = 2**14


def compute_address_mark(left_out: str) -> str:
    """Return the mark that stands for the left-out parts of an import address.

    The left-out parts can hold a password, so the mark comes from scrypt, a
    slow function made for passwords, with the server key
    (:func:`_params_hash_key`) and its own prefix as the salt. It is 16 hex
    characters long. Every pod of an install gets the same mark for the same
    text, and another key gives another mark. Without the server key the
    left-out text cannot be checked against a mark.

    The key is the one :func:`_params_hash_key` gives, read from the same two
    variables (``PARAMS_HASH_KEY``, else ``DATABASE_URL``) without the other
    settings, so a database upgrade with only those variables can make marks.
    """
    own_key = os.environ.get("PARAMS_HASH_KEY", "").strip()
    key = _derive_key(own_key or os.environ["DATABASE_URL"])
    return hashlib.scrypt(
        left_out.encode("utf-8"),
        salt=_ADDRESS_MARK_PREFIX + key,
        n=_ADDRESS_MARK_SCRYPT_N,
        r=8,
        p=1,
        dklen=8,
    ).hex()


def _unkeyed_params_hash(params: dict[str, Any]) -> str:
    """The plain SHA-256 that approval requests stored before the keyed hash.

    Only compared, never stored again: see :func:`params_hash_candidates`.
    """
    return hashlib.sha256(_canonical_params(params)).hexdigest()


def params_hash_candidates(params: dict[str, Any]) -> tuple[str, ...]:
    """Return the hashes an approval request for *params* can carry.

    The keyed :func:`compute_params_hash` first. With ``PARAMS_HASH_KEY`` set,
    then the keyed hash under the key made from ``DATABASE_URL``: a request
    made before ``PARAMS_HASH_KEY`` was set carries that one. Last the plain
    SHA-256 that earlier versions stored. Accepting these keeps such a
    request usable. All of them cover every value, so the check is as strict
    as with the first one alone.
    """
    candidates = [compute_params_hash(params)]
    if get_settings().params_hash_key:
        older = hmac.new(_database_url_key(), _canonical_params(params), hashlib.sha256)
        candidates.append(older.hexdigest())
    candidates.append(_unkeyed_params_hash(params))
    return tuple(candidates)


def params_hash_matches(params: dict[str, Any], stored: str) -> bool:
    """True when *stored* (an approval request's ``params_hash``) is a hash of *params*.

    Accepts any value from :func:`params_hash_candidates`.
    """
    stored_bytes = stored.encode("utf-8")
    return any(
        hmac.compare_digest(stored_bytes, candidate.encode("utf-8"))
        for candidate in params_hash_candidates(params)
    )


def validate_params(
    parameter_schema: dict[str, Any],
    params: dict[str, Any],
    *,
    stored: bool = False,
) -> list[dict[str, Any]]:
    """Validate *params* against *parameter_schema* via JSON Schema 2020-12.

    Returns a list of validation-error dicts (``[]`` on success), one
    per violation. Each entry carries ``path`` (JSON path of the bad
    spot), ``validator`` (the failed schema keyword), ``expected`` (what
    the schema wants there) and ``remediation`` (a short fixed hint),
    built by :func:`~meho_backplane.operations._param_errors.describe_violation`
    (#3669). No entry carries the rejected value: jsonschema's own
    ``message`` quotes it, so it is not used. The list is not capped
    here; :func:`~meho_backplane.operations._errors.result_invalid_params`
    caps what reaches the envelope.

    With *stored* (the entries are stored, as for a call that runs after an
    approval), each map key the caller sent is named by its place
    (``<key 2>``), except a top-level name the schema declares.

    Empty / missing schemas validate everything as ok -- typed ops
    registered without a parameter_schema (or with ``{}``) accept any
    params; the dispatcher is permissive at the schema layer when the
    descriptor itself is.

    Raises:
        InvalidOpSchemaError: The stored schema carries a ``$ref`` the
            validator cannot resolve within the schema document
            (#3095). The fault is the descriptor's, not the caller's,
            so it is a distinct typed exception rather than an entry in
            the returned (caller-attributed) error list. Surfaces
            lazily — jsonschema resolves refs while validating — which
            is why the ``iter_errors`` loop sits inside the guard.
    """
    if not parameter_schema:
        return []
    out: list[dict[str, Any]] = []
    try:
        validator = Draft202012Validator(parameter_schema)
        if stored:
            declared = parameter_schema.get("properties")
            fields = frozenset(declared) if isinstance(declared, dict) else frozenset()
            out.extend(
                describe_violation(err, sent=params, fields=fields)
                for err in validator.iter_errors(params)
            )
        else:
            out.extend(describe_violation(err) for err in validator.iter_errors(params))
    except Unresolvable as exc:
        pointer = str(exc.ref)
        missing_ref = f"#{pointer}" if pointer.startswith("/") else pointer
        raise InvalidOpSchemaError(missing_ref) from exc
    return out


def register_params_check(op_id: str, check: ParamsCheck) -> None:
    """Register *check* for *op_id*.

    The dispatcher runs it right after the schema check, on every call of the
    op: before the policy gate, so before the call can wait for approval. A
    problem is refused as ``invalid_params`` and nothing is stored.
    ``preview_operation`` runs the same check. A connector registers its check
    at import time, next to its preview builder.
    """
    _PARAMS_CHECKS[op_id] = check


def params_problem(path: str, expected: str, remediation: str) -> dict[str, Any]:
    """One ``validation_errors`` entry for a problem a params check found.

    Same keys as :func:`~meho_backplane.operations._param_errors.describe_violation`;
    the ``validator`` is ``params_check``. No field carries the rejected value.
    """
    return {
        "path": _sanitize_free_text(path),
        "validator": "params_check",
        "expected": _sanitize_free_text(expected),
        "remediation": _sanitize_free_text(remediation),
    }


def params_check_errors(op_id: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries of the registered check of *op_id* for *params*; ``[]`` without one."""
    check = _PARAMS_CHECKS.get(op_id)
    if check is None:
        return []
    problem = check(params)
    return [] if problem is None else [problem]


def params_errors(
    op_id: str, params: dict[str, Any], schema_errors: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The ``validation_errors`` of one call: the schema's, then the op's own check.

    The check runs when the schema passes. It also runs when every schema
    error is a ``maxLength`` error: then each value has the right type, and
    the check may say the same limit in plainer words (``linux.script.run``
    counts bytes, the schema counts characters). A check problem replaces the
    schema error on the same field; other schema errors stay.
    """
    if not schema_errors:
        return params_check_errors(op_id, params)
    if any(err["validator"] != "maxLength" for err in schema_errors):
        return schema_errors
    problems = params_check_errors(op_id, params)
    covered = {f"$.{problem['path']}" for problem in problems}
    return problems + [err for err in schema_errors if err["path"] not in covered]


def ingested_schema_for_validation(parameter_schema: dict[str, Any]) -> dict[str, Any]:
    """Return *parameter_schema* strengthened to reject undeclared params.

    Fail-closed dispatch backstop (#293 / security review S05) for
    ``source_kind='ingested'`` descriptors. The OpenAPI ingester now emits
    ``additionalProperties: false`` on every built schema
    (:func:`~meho_backplane.operations.ingest.openapi._build_parameter_schema`),
    but a descriptor persisted before that fix carries no such clause, so
    :func:`validate_params` -- JSON Schema 2020-12, which defaults
    ``additionalProperties`` to ``true`` -- would accept a param the op
    never declared and let the dispatcher forward it verbatim onto the
    vendor query string. Applying the clause at the dispatch seam closes
    that window for already-ingested connectors without a re-ingest, and
    produces the *same* ``invalid_params`` error shape (``validator ==
    "additionalProperties"``) a freshly-ingested strict descriptor does.

    A no-op when the schema already declares ``additionalProperties`` (a
    post-fix descriptor, or one an operator deliberately widened) or is
    not an object schema with declared ``properties`` (an empty ``{}``
    descriptor stays permissive, matching :func:`validate_params`). The
    returned mapping is a shallow copy -- the stored descriptor's JSON
    column is never mutated, and the nested ``properties`` /
    ``components`` are shared by reference (``additionalProperties: false``
    constrains only the top-level instance keys, so nested body/object
    fields stay unconstrained).
    """
    if not isinstance(parameter_schema, dict):
        return parameter_schema
    if "properties" not in parameter_schema:
        return parameter_schema
    if "additionalProperties" in parameter_schema:
        return parameter_schema
    return {**parameter_schema, "additionalProperties": False}


def _is_mutating(descriptor: EndpointDescriptor) -> bool:
    """Whether *descriptor* names a mutating (non-read) operation.

    Grounded in the fields the repo already carries — no invented column:

    * an ingested op declares an HTTP ``method``; it is read-class iff the
      verb is in :data:`_READ_METHODS` (``GET`` / ``HEAD``), mutating
      otherwise (``POST`` / ``PUT`` / ``PATCH`` / ``DELETE``);
    * a typed / composite op carries no ``method``, so its curated
      ``safety_level`` stands in — a ``safe`` typed op is a read, a
      ``caution`` / ``dangerous`` one is a write by convention.
    """
    method = descriptor.method
    if method:
        return method.upper() not in _READ_METHODS
    return descriptor.safety_level != "safe"


def _sandbox_delete_grant_note(*, decide_only: bool = False) -> str:
    """The sentence a park reason adds in sandbox mode (#4622).

    The preview (``decide_only``, #5492) has already looked for a delete
    grant when it shows this reason, so it says that none covers the call.
    """
    if decide_only:
        return (
            "; this instance is in sandbox mode, but no live delete grant covers "
            "this call, so it waits for approval"
        )
    return (
        "; this instance is in sandbox mode, so a delete grant made in the web console may cover it"
    )


def _service_safety_gate_reason(descriptor: EndpointDescriptor) -> str | None:
    """Extra gating a **service** principal gets from ``safety_level`` (#3152).

    Resolution of #3152 as its option 1: the non-agent gate now consults
    ``safety_level`` for a service principal on a ``requires_approval=False``
    op. A ``destructive`` op parks always and is never grant-satisfiable
    (#3183); a ``dangerous`` op parks always; a mutating ``caution`` op
    parks; ``safe`` (and any non-mutating) op is unchanged (auto-executes).
    A standing grant is the sanctioned path to run a ``dangerous`` /
    ``caution`` op unattended — but never a ``destructive`` one (the grant
    lookup in :func:`~meho_backplane.operations.service_grants.consult_and_record_grant`
    refuses the tier before matching a row).
    An op a connector marked with
    :func:`~meho_backplane.op_classes.declare_root_shell` parks at every
    level, also ``safe``: a standing grant can still cover it, a run
    approval never does.
    A call that reads, writes or makes a credential
    (:func:`~meho_backplane.operations.service_grants.descriptor_credential_waits`)
    parks at every level, also ``safe``: no standing grant and no run
    approval covers it.

    Returns the park reason, or ``None`` when the op stays auto-execute.
    """
    from meho_backplane.operations.service_grants import descriptor_credential_waits

    if descriptor.safety_level == "destructive":
        if sandbox_mode_active():
            return (
                "safety_level=destructive; service-principal deletes park "
                "(routed to the approval queue) unless a delete grant made in the "
                "web console covers them — this instance is in sandbox mode (#4622)"
            )
        return (
            "safety_level=destructive; service-principal deletes park always "
            "(routed to the approval queue) and are never satisfiable by a "
            "standing grant — mandatory human approval (#3183)"
        )
    if descriptor.safety_level == "dangerous":
        return (
            "safety_level=dangerous; service-principal mutations park "
            "(routed to the approval queue) unless a standing grant covers them (#3152)"
        )
    if descriptor.safety_level == "caution" and _is_mutating(descriptor):
        return (
            "safety_level=caution mutating op; service-principal mutations park "
            "unless a standing grant covers them (#3152)"
        )
    if is_root_shell(descriptor.op_id):
        # A marked op waits at every level, so a run approval never clears it.
        return (
            f"safety_level={descriptor.safety_level}; the operation runs a command as "
            "root on the host, so it waits for approval unless a standing grant "
            "covers it"
        )
    if descriptor_credential_waits(descriptor):
        return f"safety_level={descriptor.safety_level}; {CREDENTIAL_WAIT_NOTE}"
    return None


async def _warn_if_grant_holding_non_service(operator: Operator) -> None:
    """Emit a WARN when a **non-service** principal that is about to park
    holds a live standing grant (#3178).

    That combination is almost certainly the #3178 misclassification bug: a
    service account whose client-credentials token missed the
    service-account marker classified as ``user`` (or, rarely, a genuine
    human who was mistakenly issued a grant). Either way the grant is
    silently inert and the op is parking — exactly the pattern #3151/#3152
    exists to eliminate — so it warrants an operator-visible signal.

    Scoped to the **park** path only (already the slow path): the extra
    count query never touches the auto-execute hot path. Fail-open — a
    diagnostic must never block a dispatch, so any lookup error is
    swallowed after logging.
    """
    from meho_backplane.operations.service_grants import count_live_grants_for_principal

    try:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            live_grants = await count_live_grants_for_principal(
                session,
                tenant_id=operator.tenant_id,
                principal_sub=operator.sub,
            )
        if live_grants > 0:
            _log.warning(
                "policy_gate_grant_holder_classified_non_service",
                operator_sub=operator.sub,
                principal_kind=operator.principal_kind.value,
                tenant_id=str(operator.tenant_id),
                live_grant_count=live_grants,
                hint=(
                    "principal holds >=1 active standing grant but is not "
                    "classified 'service'; the grants gate cannot evaluate it "
                    "(likely a client-credentials token missing the "
                    "service-account marker -- see #3178)"
                ),
            )
    except Exception:
        _log.exception(
            "policy_gate_grant_holder_check_failed",
            operator_sub=operator.sub,
        )


async def _null_target_park_hint(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str,
) -> str | None:
    """Return the #3349 null-target loud-hint for a parking dispatch, or None.

    Fail-open — a diagnostic must never block a dispatch, so any lookup
    error is swallowed after logging (mirrors
    :func:`_warn_if_grant_holding_non_service`).
    """
    from meho_backplane.operations.service_grants import null_target_only_park_hint

    try:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            return await null_target_only_park_hint(
                session,
                tenant_id=operator.tenant_id,
                principal_sub=operator.sub,
                op_id=descriptor.op_id,
                connector_id=connector_id,
                target_id=getattr(target, "id", None),
            )
    except Exception:
        _log.exception("policy_gate_null_target_hint_failed", operator_sub=operator.sub)
        return None


#: The end of the wait reason of a call that reads, writes or makes a credential.
CREDENTIAL_WAIT_NOTE = (
    "the operation reads, writes or makes a credential, so no standing grant, no agent "
    "grant and no run approval covers it; a person approves each call"
)


async def _service_grant_verdict(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str,
    gate_reason: str | None,
    target_id_str: str | None,
    preview_hash: str | None = None,
    params: dict[str, Any] | None = None,
    decide_only: bool = False,
) -> tuple[PermissionVerdict | None, str | None]:
    """Consult a standing grant for a parking service-principal op (#3151 / #3349).

    Returns ``(AUTO_EXECUTE, reason)`` when a live grant (concrete-target or
    selector, #3349) clears the gate, else ``(None, gate_reason)``. For an
    op with a parameter marked ``x-meho-caller-address: true`` the grant
    lookup refuses every row, and *gate_reason* says that a person approves
    each call. For an op that reads, writes or makes a credential,
    *gate_reason* ends with :data:`CREDENTIAL_WAIT_NOTE`. Otherwise *gate_reason* gets the
    #3349 null-target hint appended when the dispatch is
    target-scoped and the only live candidate for this
    ``(principal, op, connector)`` is a null-target grant (the operator
    likely created it believing null = "any target").

    When a fixed rule holds (:mod:`meho_backplane.policy.fixed_rules`), no
    grant and no run approval is looked up (:func:`_fixed_rule_blocks_grants`).
    With ``CUSTOM_POLICY`` on, *gate_reason* then names the rule
    (``floor:<rule>``).
    """
    from meho_backplane.operations.grant_cover_check import grant_cover_refusal
    from meho_backplane.operations.service_grants import descriptor_credential_reason

    refused = await grant_cover_refusal(operator, descriptor, target, connector_id, params)
    if refused is not None:
        if CREDENTIAL_WAIT_NOTE not in (gate_reason or "") and descriptor_credential_reason(
            descriptor
        ):
            refused = f"{refused}; {CREDENTIAL_WAIT_NOTE}"
        return None, f"{gate_reason}; {refused}" if gate_reason else refused

    held_rule = _fixed_rule_blocks_grants(operator, descriptor)
    if held_rule is None:
        cleared = await _grant_or_run_approval(
            operator=operator,
            descriptor=descriptor,
            target=target,
            connector_id=connector_id,
            target_id_str=target_id_str,
            preview_hash=preview_hash,
            params=params,
            decide_only=decide_only,
        )
        if cleared is not None:
            return cleared
    elif custom_policy_on(get_settings()):
        floor = f"floor:{held_rule}"
        gate_reason = f"{gate_reason}; {floor}" if gate_reason else floor

    notes: list[str] = []
    if has_caller_address(descriptor.parameter_schema):
        notes.append(
            "the operation connects to an address the caller gives, so no "
            "standing grant covers it; a person approves each call"
        )
    if CREDENTIAL_WAIT_NOTE not in (gate_reason or "") and descriptor_credential_reason(descriptor):
        notes.append(CREDENTIAL_WAIT_NOTE)
    if notes:
        note = "; ".join(notes)
        return None, f"{gate_reason}; {note}" if gate_reason else note

    hint = await _null_target_park_hint(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
    )
    if hint is not None:
        gate_reason = f"{gate_reason}; {hint}" if gate_reason else hint
    return None, gate_reason


def _fixed_rule_blocks_grants(operator: Operator, descriptor: EndpointDescriptor) -> str | None:
    """The fixed rule that holds, so no standing grant and no run approval is looked up.

    ``None`` when no fixed rule holds here. With ``CUSTOM_POLICY`` on, the
    reason the gate records then names the rule (``floor:<rule>``), as for
    a run step.

    The gate asks :func:`~meho_backplane.policy.fixed_rules.fixed_rule_for`
    before it reads a grant. In sandbox mode the grant lookup decides the
    other rules, so a delete grant may still cover a delete
    (``docs/decisions/sandbox-mode.md``); a change of rights or of the
    policy is held here in sandbox mode too. ``targets.remove`` is the
    one exception (:func:`_held_in_sandbox`).
    """
    rule = fixed_rule_for(descriptor, operator)
    if rule is None or (sandbox_mode_active() and not _held_in_sandbox(rule, descriptor)):
        return None
    _log.info(
        "policy_gate_fixed_rule_no_grant",
        operator_sub=operator.sub,
        tenant_id=str(operator.tenant_id),
        op_id=descriptor.op_id,
        fixed_rule=rule,
    )
    return rule


#: The fixed rules that the gate holds also in sandbox mode: no standing
#: grant and no run approval covers a change of rights or of the policy.
_HELD_IN_SANDBOX: Final[frozenset[str]] = frozenset(
    {RIGHTS_CHANGE_WAITS, POLICY_CHANGE_WAITS, TARGET_RIGHTS_WAITS}
)


#: The one operation that the rule ``target_rights_waits`` does not hold in
#: sandbox mode, as (connector id, op id): there a delete grant may cover it,
#: as for every other delete in sandbox mode. The literals avoid an import
#: cycle with ``connectors/targets/ops.py``, which imports this module.
_FREED_IN_SANDBOX: Final[tuple[str, str]] = ("targets-registry-1.x", "targets.remove")


def _held_in_sandbox(rule: str, descriptor: EndpointDescriptor) -> bool:
    """True when the gate holds *rule* for *descriptor* also in sandbox mode.

    ``targets.remove`` is the one exception: there a delete grant may cover
    it, as for every other delete in sandbox mode. Only a delete grant does;
    no other grant and no run approval covers a delete. Every other
    operation that a fixed rule of :data:`_HELD_IN_SANDBOX` holds stays held,
    whatever it declares.
    """
    if rule != TARGET_RIGHTS_WAITS:
        return rule in _HELD_IN_SANDBOX
    connector_id = f"{descriptor.impl_id}-{descriptor.version}"
    return (connector_id, descriptor.op_id) != _FREED_IN_SANDBOX


async def _grant_or_run_approval(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str,
    target_id_str: str | None,
    preview_hash: str | None,
    params: dict[str, Any] | None,
    decide_only: bool,
) -> tuple[PermissionVerdict, str] | None:
    """A live standing grant (#3151) or run approval (#4126) that clears the call, or ``None``."""
    from meho_backplane.operations.run_approval_gate import consult_and_record_run_approval
    from meho_backplane.operations.service_grants import consult_and_record_grant

    grant_id = await consult_and_record_grant(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
        preview_hash=preview_hash,
        params=params,
        record=not decide_only,
    )
    if grant_id is not None and not decide_only:
        _log.info(
            "policy_gate_standing_grant_auto_approved",
            operator_sub=operator.sub,
            principal_kind=operator.principal_kind.value,
            tenant_id=str(operator.tenant_id),
            op_id=descriptor.op_id,
            safety_level=descriptor.safety_level,
            target_id=target_id_str,
            grant_id=str(grant_id),
        )
    if grant_id is not None and decide_only and descriptor.safety_level == "destructive":
        # #5492: only a delete grant can cover a destructive call, and the
        # real call uses it only with the hash of this preview.
        return PermissionVerdict.AUTO_EXECUTE, (
            f"auto-granted by delete grant {grant_id}, when the call sends the "
            "preview_hash of this preview"
        )
    if grant_id is not None:
        return PermissionVerdict.AUTO_EXECUTE, f"auto-granted by standing grant {grant_id}"

    # #4126: a person approved the operation list of this run once.
    run_approval_id = await consult_and_record_run_approval(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
        record=not decide_only,
    )
    if run_approval_id is not None:
        return PermissionVerdict.AUTO_EXECUTE, f"auto-approved by run approval {run_approval_id}"
    return None


def waits_only_for_token_call(operator: Operator, descriptor: EndpointDescriptor) -> bool:
    """True when a person's call waits only because it came with a token (#3980).

    That is a ``caution`` operation not marked ``requires_approval``, sent by
    a person (not an agent, not a service) outside the web interface, and not
    as part of a hosted agent run. In the web interface the same call would
    run at once. The park stamps :data:`TOKEN_CALL_WAIT` on such a request.
    """
    return (
        is_human_principal(operator)
        and not operator.web_session
        and resolve_actor_sub() is None
        and descriptor.safety_level == "caution"
        and not descriptor.requires_approval
    )


def _person_park_reason(operator: Operator, descriptor: EndpointDescriptor) -> str | None:
    """Why a person's call waits for approval, by how it arrived (#3980).

    * In the web interface (:attr:`Operator.web_session`): ``safe`` and
      ``caution`` run at once; every other level waits for an approval click.
    * With a token (MCP, the command line, REST, also a person's own token,
      and every in-process caller without a web session): only ``safe`` runs
      at once. MEHO does not try to tell who is behind a token, because an AI
      tool can use a person's login.

    An unknown level waits on both paths (fail closed).
    """
    level = descriptor.safety_level
    if level == "safe":
        return None
    if operator.web_session and is_human_principal(operator):
        if level == "caution":
            return None
        return (
            f"safety_level={level}; in the web interface only safe and caution "
            "operations run at once, so this waits for an approval click (#3980)"
        )
    return (
        f"safety_level={level}; a call made with a token runs only safe operations "
        "at once, so this waits for an approval click (#3980)"
    )


#: Why a call to an operation set to always wait for approval waits. It
#: names no approver: who may approve is the approve rule's answer.
REQUIRES_APPROVAL_REASON = "the operation is set to always wait for approval"


def _non_agent_park_reason(
    operator: Operator,
    descriptor: EndpointDescriptor,
    *,
    is_service: bool,
    decide_only: bool = False,
) -> str | None:
    """Why a non-agent call parks, or ``None`` when it runs at once.

    * ``destructive`` (#3198): mandatory human approval for EVERY non-agent
      principal — it parks regardless of ``requires_approval`` and of
      principal kind. Without this branch a USER dispatching a destructive
      op declared ``requires_approval=False`` would auto-execute (the
      safety_level→park mapping lived only on the service branch),
      bypassing the preview-hash + blast-radius gate entirely. No standing
      grant can pre-clear it either: ``consult_and_record_grant`` refuses
      the destructive tier (decision ``governed-delete-operations.md``
      requirement 1).
    * ``requires_approval`` (G11.7-T1): the approval queue. This is the
      effective flag. With ``CUSTOM_POLICY`` on it no longer holds the
      code's plain mark: such an operation is ``dangerous`` instead
      (:func:`~meho_backplane.operations.op_policy.plain_mark_counts_as_level`),
      and its level makes the call wait.
    * Service principals: :func:`_service_safety_gate_reason` (#3152). They
      keep their standing-grant rule and are not under the token rule.
    * Everyone else: :func:`_person_park_reason` (#3980).
    """
    if descriptor.safety_level == "destructive":
        reason = (
            "safety_level=destructive; mandatory human approval — every "
            "non-agent principal parks (routed to the approval queue), never "
            "auto-executes, and no standing grant can pre-clear it (#3183)"
        )
        if is_service and sandbox_mode_active():
            reason += _sandbox_delete_grant_note(decide_only=decide_only)
        return reason
    if descriptor.requires_approval:
        return REQUIRES_APPROVAL_REASON
    if is_service:
        return _service_safety_gate_reason(descriptor)
    return _person_park_reason(operator, descriptor)


async def _service_read_scope_denial(*, operator: Operator, target: Any) -> str | None:
    """The #4992 read-scope refusal for a service principal, or ``None``.

    Runs only for a call that would otherwise run at once. A person can
    limit a service principal's reads to named targets; a call on a
    target outside that list (or without a target, when the scope has no
    "no target" entry) is denied. A principal without a scope is not
    limited. Reads one row, writes nothing.
    """
    from meho_backplane.operations.service_read_scopes import read_scope_denial

    return await read_scope_denial(operator=operator, target=target)


def _person_role_floor_denial(
    operator: Operator, descriptor: EndpointDescriptor, target_id_str: str | None
) -> str | None:
    """Why a person may not run this op, or ``None`` (also for a machine login).

    The op's role floor (:mod:`meho_backplane.operations.role_floors`) is
    the same role its dedicated REST route and MCP tool ask for at the
    door; here it holds for ``call_operation``, the REST dispatch route
    and the CLI too. Agents and service logins are not checked: they park
    or run under a grant, and the person who approves is checked by the
    approval queue at the decision.
    """
    if not is_human_principal(operator):
        return None
    denial = role_floor_denial(descriptor.op_id, operator.tenant_role)
    if denial is not None:
        _log.info(
            "policy_gate_role_floor_denied",
            operator_sub=operator.sub,
            tenant_id=str(operator.tenant_id),
            op_id=descriptor.op_id,
            actual_role=operator.tenant_role.value,
            target_id=target_id_str,
        )
    return denial


async def _non_agent_verdict(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str | None,
    preview_hash: str | None = None,
    params: dict[str, Any] | None = None,
    decide_only: bool = False,
) -> tuple[PermissionVerdict, str | None]:
    """Resolve the verdict for a human / service (non-agent) principal.

    For a person it depends on how the call arrived (:func:`_person_park_reason`).

    For a **service** principal (client-credentials, ``principal_kind =
    service``) the gate additionally consults ``safety_level`` (#3152) so a
    mutating ``caution`` / ``dangerous`` op parks even without
    ``requires_approval``, and — for any parked service-principal op — a
    live matching **standing grant** (#3151) auto-approves it: the grant
    use is recorded on the approvals audit ledger and the gate clears to
    ``AUTO_EXECUTE``. Absent a grant the op parks for a human decision.

    A call that would run at once for a service principal (a ``safe`` op,
    or a read-only ``caution`` op) is first checked against the
    principal's **read scope** (#4992): when a person has set one and it
    does not cover the call's target, the verdict is ``DENY`` with a
    ``read_scope_denied`` reason. Calls that park keep today's rules
    (grants or approval).

    A person below the op's role floor is ``DENY`` before any other rule.
    """
    target_id_str = str(getattr(target, "id", None)) if target is not None else None
    is_service = operator.principal_kind is PrincipalKind.SERVICE
    if (role_denial := _person_role_floor_denial(operator, descriptor, target_id_str)) is not None:
        return PermissionVerdict.DENY, role_denial
    gate_reason = _non_agent_park_reason(
        operator, descriptor, is_service=is_service, decide_only=decide_only
    )
    console = await _console_rights_verdict(
        operator, descriptor, target, connector_id, params, gate_reason
    )
    if console is not None:
        return console
    if gate_reason is None and is_service:
        denial = await _service_read_scope_denial(operator=operator, target=target)
        if denial is not None:
            _log.info(
                "policy_gate_read_scope_denied",
                operator_sub=operator.sub,
                tenant_id=str(operator.tenant_id),
                op_id=descriptor.op_id,
                safety_level=descriptor.safety_level,
                target_id=target_id_str,
            )
            return PermissionVerdict.DENY, denial

    if gate_reason is None:
        _log.info(
            "policy_gate_default_allow",
            operator_sub=operator.sub,
            principal_kind=operator.principal_kind.value,
            tenant_id=str(operator.tenant_id),
            op_id=descriptor.op_id,
            safety_level=descriptor.safety_level,
            target_id=target_id_str,
        )
        return PermissionVerdict.AUTO_EXECUTE, None

    # The op would park. A service principal can clear the gate with a live
    # standing grant (recorded as an auto-approval on the audit ledger).
    if is_service and connector_id is not None:
        cleared, gate_reason = await _service_grant_verdict(
            operator=operator,
            descriptor=descriptor,
            target=target,
            connector_id=connector_id,
            gate_reason=gate_reason,
            target_id_str=target_id_str,
            preview_hash=preview_hash,
            params=params,
            decide_only=decide_only,
        )
        if cleared is not None:
            return cleared, gate_reason

    if not is_service:
        # The op is parking for a non-service principal. If that principal
        # holds a live standing grant, surface the #3178 misclassification.
        await _warn_if_grant_holding_non_service(operator)

    _log.info(
        "policy_gate_needs_approval",
        operator_sub=operator.sub,
        principal_kind=operator.principal_kind.value,
        tenant_id=str(operator.tenant_id),
        op_id=descriptor.op_id,
        safety_level=descriptor.safety_level,
        target_id=target_id_str,
    )
    return PermissionVerdict.NEEDS_APPROVAL, gate_reason


async def _console_rights_verdict(
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str | None,
    params: dict[str, Any] | None,
    gate_reason: str | None,
) -> tuple[PermissionVerdict, str | None] | None:
    """An admin's change of rights in the web console: run at once, deny, or ``None``.

    ``None`` when the call would not wait (*gate_reason* is ``None``), is no
    such change, or waits all the same.
    See :mod:`~meho_backplane.operations.rights_change_console`.
    """
    if gate_reason is None or not runs_at_once_in_console(operator, descriptor, params=params):
        return None
    check = await console_check(
        operator, connector_id=connector_id, descriptor=descriptor, target=target, params=params
    )
    if check.refusal is not None:
        return PermissionVerdict.DENY, check.refusal
    if check.waits:
        return None
    keep_console_run_sign_in(check.sign_in)
    _log.info(
        "policy_gate_rights_change_console_run",
        operator_sub=operator.sub,
        tenant_id=str(operator.tenant_id),
        op_id=descriptor.op_id,
    )
    return PermissionVerdict.AUTO_EXECUTE, CONSOLE_RUN_REASON


def _reader_change_denial(
    operator: Operator, descriptor: EndpointDescriptor, params: dict[str, Any] | None
) -> str | None:
    """Why a caller with the Reader role may not ask for this call, or ``None``.

    See :func:`~meho_backplane.operations.role_floors.reader_change_denial`.
    It holds for every kind of login, so the call is ``DENY`` before an
    approval request or its preview is built. In a run after an approval,
    a step that asks for a change is also refused when the Reader's agent
    asked for the run
    (:func:`~meho_backplane.operations.role_floors.requester_change_denial`).
    """
    denial = reader_change_denial(operator, descriptor, params) or requester_change_denial(
        descriptor, params
    )
    if denial is not None:
        _log.info(
            "policy_gate_reader_change_denied",
            operator_sub=operator.sub,
            principal_kind=operator.principal_kind.value,
            tenant_id=str(operator.tenant_id),
            op_id=descriptor.op_id,
            safety_level=descriptor.safety_level,
        )
    return denial


def _requester_denial(
    operator: Operator, descriptor: EndpointDescriptor, params: dict[str, Any] | None
) -> str | None:
    """Why *operator* may not ask for this call at all, or ``None``.

    The op's requester check
    (:func:`~meho_backplane.operations.role_floors.register_requester_check`)
    holds for every kind of login, so a refused call is ``DENY`` before any
    approval request or preview is built.
    """
    denial = requester_check_denial(descriptor.op_id, operator, params or {})
    if denial is not None:
        _log.info(
            "policy_gate_requester_denied",
            operator_sub=operator.sub,
            principal_kind=operator.principal_kind.value,
            tenant_id=str(operator.tenant_id),
            op_id=descriptor.op_id,
        )
    return denial


def _asker_denial(
    operator: Operator, descriptor: EndpointDescriptor, params: dict[str, Any] | None
) -> str | None:
    """Why *operator* may not ask for this call at all, or ``None``.

    A Reader who asks for a change is denied first
    (:func:`_reader_change_denial`), then the op's requester check runs
    (:func:`_requester_denial`).
    """
    return _reader_change_denial(operator, descriptor, params) or _requester_denial(
        operator, descriptor, params
    )


async def policy_gate(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str | None = None,
    preview_hash: str | None = None,
    params: dict[str, Any] | None = None,
    decide_only: bool = False,
) -> tuple[PermissionVerdict, str | None]:
    """G11.2-T3 per-(principal, op, target) policy gate.

    Returns ``(verdict, reason_or_None)`` where *verdict* is one of
    :attr:`~meho_backplane.db.models.PermissionVerdict.AUTO_EXECUTE`,
    :attr:`~meho_backplane.db.models.PermissionVerdict.NEEDS_APPROVAL`,
    or :attr:`~meho_backplane.db.models.PermissionVerdict.DENY`.

    The dispatcher branches on *verdict*:

    * ``auto-execute`` — proceed to connector resolution + execution.
    * ``needs-approval`` — write a durable
      :class:`~meho_backplane.db.models.ApprovalRequest` row and return an
      ``awaiting_approval`` result, via
      :func:`~meho_backplane.operations.approval_queue.create_pending_request`
      (G11.2-T4, #817). Reached by agent principals, by people and service
      principals on a ``requires_approval`` or ``destructive`` op, and by a
      person on any op that is not ``safe`` (only ``caution`` runs at once,
      and only in the web interface, #3980).
    * ``deny`` — write an audit row in ``denied`` status, return
      :func:`~meho_backplane.operations._errors.result_denied` with the
      *reason* string so the agent can reason about the refusal.

    Effective verdict = user-role-allows ∩ agent-permission ∩
    op-requirement, resolved by
    :func:`~meho_backplane.auth.permissions.resolve_verdict`. See that
    module for the full resolution algorithm.

    Principal-kind branch
    ---------------------

    The per-(principal, op, target) agent-permission model gates **agent
    principals** (``principal_kind == agent``) through
    :func:`~meho_backplane.auth.permissions.resolve_verdict`: only ``safe``
    runs at once, every other level waits for a person's approval.

    **People** (#3980): only the web interface (``Operator.web_session``)
    runs ``caution`` at once; a token call runs only ``safe`` at once.

    **Direct hosted-agent runs** (#4237): when an actor is bound, the call
    gets the stricter of the caller's and the hosted agent's verdict
    (:func:`_direct_run_verdict`). This applies to every caller kind: an
    agent-kind caller keeps its own grants and the hosted agent's grants
    limit the run on top of them.

    **Service principals** (client-credentials, ``principal_kind ==
    service``) additionally consult ``safety_level`` (#3152): a mutating
    ``caution`` / ``dangerous`` op parks even without ``requires_approval``.
    Any parked service-principal op is auto-approved when a live matching
    **standing grant** exists (#3151), which requires *connector_id* to be
    supplied so the grant's connector scope can be matched; the grant use
    is recorded on the approvals audit ledger. See :func:`_non_agent_verdict`.

    G11.7-T1 (#1401) routes ``USER`` operators to ``needs-approval`` on a
    ``requires_approval`` op (reusing the queue/approve/resume substrate)
    rather than hard-denying. The agent path additionally folds ``requires_approval`` into the
    verdict as a ``needs-approval`` floor, so an op the connector author
    marked as requiring approval is never auto-executed by an agent
    regardless of its ``safety_level``.

    ``preview_hash`` and ``params`` (#4622) matter only to the
    service-principal grant consult in sandbox mode (a ``destructive``
    delete must present its own preview hash and a valid blast radius
    first). ``decide_only`` (#4923, #5492) returns the verdict and writes
    nothing: a grant that would clear the call is reported but not used.
    The op's requester check (:func:`_requester_denial`) reads *params* too.

    With ``POLICY_ENGINE_SHADOW`` on, :mod:`meho_backplane.policy.shadow`
    compares the policy evaluator with this answer; this answer counts. It
    keeps the rule the evaluator matched for
    :func:`~meho_backplane.policy.stamp.take_rule` (#6044). An MCP profile
    with a connector list may deny first (:func:`_profile_denial`, #6099)."""
    forget_rule()
    revoked = await _revoked_agent_denial(operator)
    if revoked is not None:
        return PermissionVerdict.DENY, revoked
    asker_denial = _asker_denial(operator, descriptor, params)
    if asker_denial is not None:
        return PermissionVerdict.DENY, asker_denial
    profile_denial = await _profile_denial(operator, descriptor, connector_id, target)
    if profile_denial is not None:
        return PermissionVerdict.DENY, profile_denial
    return await _verdict_with_shadow(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
        preview_hash=preview_hash,
        params=params,
        decide_only=decide_only,
    )


async def _revoked_agent_denial(operator: Operator) -> str | None:
    """Why an agent login that MEHO revoked may not call, or ``None``.

    Read from the agent's row (``DELETE /api/v1/agent-principals/{name}/revoke``),
    so a token that has not ended yet is refused too. Both logins are
    checked: the caller, when it is an agent login, and the acting agent of
    a hosted agent run (:func:`resolve_actor_sub`). A login with no row is
    left to the other checks.
    """
    from meho_backplane.db.models import AgentPrincipal

    client_ids = []
    if operator.principal_kind is PrincipalKind.AGENT and operator.client_id:
        client_ids.append(operator.client_id)
    actor_sub = resolve_actor_sub()
    if actor_sub is not None:
        client_ids.append(actor_sub)
    if not client_ids:
        return None
    async with get_sessionmaker()() as session:
        revoked = (
            (
                await session.execute(
                    select(AgentPrincipal.keycloak_client_id).where(
                        AgentPrincipal.tenant_id == operator.tenant_id,
                        AgentPrincipal.keycloak_client_id.in_(client_ids),
                        AgentPrincipal.revoked.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )
    if revoked is None:
        return None
    return f"policy_denied: the agent login {revoked!r} is revoked in MEHO"


async def _profile_denial(
    operator: Operator, descriptor: EndpointDescriptor, connector_id: str | None, target: Any
) -> str | None:
    """Why the session's MCP profile refuses this call, or ``None`` (#6099).

    The connector that runs comes from the target, so the target's
    connector is checked too, not only the ``connector_id`` argument.
    """
    if operator.mcp_tool_profile is None:
        return None
    # Imported here: the ``mcp`` package imports this module.
    from meho_backplane.mcp.profiles import profile_denial, profile_target_denial

    denial = profile_denial(
        operator.mcp_tool_profile, connector_id, mutating=_is_mutating(descriptor)
    )
    if denial is not None:
        return denial
    return await profile_target_denial(operator.mcp_tool_profile, target)


async def _verdict_with_shadow(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str | None,
    preview_hash: str | None,
    params: dict[str, Any] | None,
    decide_only: bool,
) -> tuple[PermissionVerdict, str | None]:
    """Today's verdict; then the shadow compares the policy evaluator with it."""
    from meho_backplane.policy.shadow import shadow_call

    today = await _today_verdict(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
        preview_hash=preview_hash,
        params=params,
        decide_only=decide_only,
    )
    await shadow_call(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
        today=today,
        preview_hash=preview_hash,
        decide_only=decide_only,
        params=params,
    )
    return today


async def _today_verdict(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str | None,
    preview_hash: str | None,
    params: dict[str, Any] | None,
    decide_only: bool,
) -> tuple[PermissionVerdict, str | None]:
    """Today's verdict: a hosted agent run (#4237) or the caller alone."""
    actor_sub = resolve_actor_sub()
    if actor_sub is not None:
        return await _direct_run_verdict(
            operator=operator,
            actor_sub=actor_sub,
            descriptor=descriptor,
            target=target,
            connector_id=connector_id,
            preview_hash=preview_hash,
            params=params,
            decide_only=decide_only,
        )
    return await _caller_verdict(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
        preview_hash=preview_hash,
        params=params,
        decide_only=decide_only,
    )


async def _caller_verdict(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str | None,
    preview_hash: str | None = None,
    params: dict[str, Any] | None = None,
    decide_only: bool = False,
) -> tuple[PermissionVerdict, str | None]:
    """Verdict for the caller alone, by its principal kind."""
    if operator.principal_kind is PrincipalKind.AGENT:
        return await _agent_verdict(operator=operator, descriptor=descriptor, target=target)
    return await _non_agent_verdict(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
        preview_hash=preview_hash,
        params=params,
        decide_only=decide_only,
    )


async def _direct_run_verdict(
    *,
    operator: Operator,
    actor_sub: str,
    descriptor: EndpointDescriptor,
    target: Any,
    connector_id: str | None,
    preview_hash: str | None = None,
    params: dict[str, Any] | None = None,
    decide_only: bool = False,
) -> tuple[PermissionVerdict, str | None]:
    """Verdict for a call made by a direct hosted-agent run (#4237).

    The caller who started the run is the subject; the run's agent is the
    actor. The hosted agent's verdict uses its ``agent:<name>`` grants, the
    agent safety defaults and the caller's role ceiling. The caller's own
    verdict uses the caller's principal kind (:func:`_caller_verdict`), so
    an agent-kind caller keeps its own grants. The stricter of the two
    verdicts wins.

    The caller's verdict is skipped when it cannot change the outcome. A
    hosted-agent deny is already the strictest verdict. When the hosted
    agent needs approval, only an agent-kind caller can still make it
    stricter (a deny grant); a human or service caller never gets deny
    for a call that parks (:func:`_non_agent_verdict` denies only a read
    that would run at once, #4992), and working out its verdict could
    record a standing grant as used for a call that then waits for
    approval.
    """
    agent = operator.model_copy(
        update={"sub": actor_sub, "principal_kind": PrincipalKind.AGENT, "client_id": actor_sub}
    )
    agent_verdict, agent_reason = await _agent_verdict(
        operator=agent, descriptor=descriptor, target=target
    )
    agent_result = (agent_verdict, f"agent {actor_sub} acting for {operator.sub}: {agent_reason}")
    if agent_verdict is PermissionVerdict.DENY:
        return agent_result
    if (
        agent_verdict is PermissionVerdict.NEEDS_APPROVAL
        and operator.principal_kind is not PrincipalKind.AGENT
    ):
        return agent_result
    verdict, reason = await _caller_verdict(
        operator=operator,
        descriptor=descriptor,
        target=target,
        connector_id=connector_id,
        preview_hash=preview_hash,
        params=params,
        decide_only=decide_only,
    )
    if _more_restrictive(verdict, agent_verdict) is verdict:
        return verdict, reason
    return agent_result


async def _agent_verdict(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    target: Any,
) -> tuple[PermissionVerdict, str | None]:
    """Resolve the per-(principal, op, target) verdict for an agent principal.

    A call that reads, writes or makes a credential
    (:func:`~meho_backplane.operations.service_grants.descriptor_credential_waits`)
    is at least ``needs-approval``, also at level ``safe``, whatever the
    agent's grant rows say. The check sits here and not in
    :func:`~meho_backplane.auth.permissions.resolve_verdict`, because only
    the row here carries the class a connector's floor stored on an
    ingested operation.

    ``descriptor.requires_approval`` is the effective flag. With
    ``CUSTOM_POLICY`` on it no longer holds the code's plain mark; the
    level ``dangerous`` that replaces it waits through the risk-level
    ceiling of :func:`~meho_backplane.auth.permissions.resolve_verdict`.
    """
    from meho_backplane.operations.service_grants import descriptor_credential_waits

    target_id = getattr(target, "id", target) if target is not None else None
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        verdict, reason = await resolve_verdict(
            session=session,
            operator=operator,
            op_id=descriptor.op_id,
            safety_level=descriptor.safety_level,
            target_id=target_id,
        )
    if descriptor.requires_approval:
        floored = _more_restrictive(verdict, PermissionVerdict.NEEDS_APPROVAL)
        if floored is not verdict:
            reason = f"{reason}; floored to needs-approval (descriptor.requires_approval)"
            verdict = floored
    if descriptor_credential_waits(descriptor):
        floored = _more_restrictive(verdict, PermissionVerdict.NEEDS_APPROVAL)
        if floored is not verdict:
            reason = f"{reason}; floored to needs-approval ({CREDENTIAL_WAIT_NOTE})"
            verdict = floored
    return verdict, reason
