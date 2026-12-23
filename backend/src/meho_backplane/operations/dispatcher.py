# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
# code-quality-allow: file-size — pre-existing dispatcher debt (>1200 lines);
# a split into per-phase modules is its own refactor task, out of scope here.

"""``dispatch()`` -- the single entry point every operation flows through.

G0.6-T5 (#396) of Initiative #388. Every ``call_operation`` meta-tool,
every CLI alias verb, and every composite-handler-internal sub-call
routes through :func:`dispatch`. The function orchestrates the eight
phases the parent Initiative names:

1. Parse ``connector_id`` -> ``(product, version, impl_id)``
   (:func:`~meho_backplane.operations._lookup.parse_connector_id`).
2. Look up :class:`EndpointDescriptor` by the natural key
   (:func:`~meho_backplane.operations._lookup.lookup_descriptor`).
   Unknown -> structured ``unknown_op`` (or ``unknown_connector``) error.
3. For an ingested op whose catalog opts into a target check, the
   catalog must accept the target, or a sibling catalog of the same
   implementation that does must have the same op enabled; the dispatch
   then runs on that sibling
   (:mod:`meho_backplane.operations._catalog_guard`, #3600). Otherwise ->
   structured ``unqualified_target_version`` error. A composite op gets
   the same error when its connector states a target version range for
   composites and the target is outside it
   (:mod:`meho_backplane.operations._composite_version_guard`). Then validate
   ``params`` against the chosen ``descriptor.parameter_schema`` via
   :class:`Draft202012Validator` (JSON Schema 2020-12, OpenAPI 3.1
   compatible) -- :func:`~meho_backplane.operations._validate.validate_params`.
   Invalid -> structured ``invalid_params`` error. So for a guarded op a
   target the catalogs cannot serve is reported before bad params.
   Then check that the audit row of the call can be stored
   (:func:`~meho_backplane.operations.audit_row_precheck.audit_row_problem`,
   values only, no database statement). A row that can never be stored ->
   structured ``audit_row_invalid`` error naming the field; nothing is sent
   to the target and no approval request is made.
4. Policy gate (G11.2-T3 + T4;
   :func:`~meho_backplane.operations._validate.policy_gate`). **Agent**
   principals resolve a three-state
   :class:`~meho_backplane.db.models.PermissionVerdict` via the
   per-(principal, op, target) permission model. A **person** follows the
   rule for how the call arrived (#3980): in the web interface ``safe``
   and ``caution`` run at once; with a token only ``safe`` does. A
   **service** principal keeps its standing-grant rule. Branches:
   ``auto-execute`` proceeds; ``needs-approval`` ->
   :func:`~meho_backplane.operations.approval_queue.create_pending_request`
   writes a durable :class:`~meho_backplane.db.models.ApprovalRequest`
   row and returns an ``awaiting_approval`` result (G11.2-T4 #817);
   ``deny`` -> ``denied`` result. Any other verdict fails closed.
5. Resolve the connector class via
   :func:`~meho_backplane.connectors.resolver.resolve_connector` and
   instantiate it (cached at module level). Resolver miss ->
   structured ``no_connector`` error.
6. Branch on ``descriptor.source_kind`` -- ``ingested`` / ``typed`` /
   ``composite``. See :mod:`meho_backplane.operations._branches`.
7. **Connector-boundary redaction** (G11.4-T2 #1071) -- the raw
   response is captured, the
   :func:`~meho_backplane.redaction.middleware.apply_connector_boundary_redaction`
   helper resolves a per-(connector_id, tenant, op)
   :class:`~meho_backplane.redaction.policy.RedactionPolicy` (falling
   through to the conservative default-safe policy when no override
   is registered) and runs the
   :mod:`~meho_backplane.redaction.engine`. The caller / LLM only ever
   sees the redacted view; the raw payload + the engine's manifest
   land on the audit row (migration ``0030``).
8. JSONFlux-wrap the **redacted** response via the :class:`Reducer`
   (production default is
   :class:`~meho_backplane.operations.jsonflux_reducer.JsonFluxReducer`,
   installed at startup; the import-time default is the
   :class:`~meho_backplane.operations.reducer.PassThroughReducer` shim).
9. Write the audit row synchronously (no Broadcast event, #3758)
   (:func:`~meho_backplane.operations._audit.audit_safe`).
   The audit row carries the raw payload, the redaction manifest, and
   the resolved policy id.
10. Return the :class:`OperationResult`.

The dispatch function is async; safe to call from FastAPI routes, MCP
tool handlers, and from composite handlers (recursive).

Error contract
==============

The dispatcher never raises; it always returns an :class:`OperationResult`.
The error-shaped exit points carry structured ``error`` strings of the
form ``"<code>: <human-readable>"`` so callers can both string-match
(``error.startswith("unknown_op:")``) and parse the suffix for display.
Detail payloads land in ``extras``. Codes:

* ``unknown_op`` -- the natural key didn't resolve a descriptor.
  ``extras["connectors_with_op"]`` lists other caller-visible connectors
  that have the op (#4031); the message names them, or points at
  ``search_operations`` when the list is empty.
* ``unknown_connector`` -- the ``connector_id`` matches no connector the
  caller can see (#4031), the same test the discovery meta-tools use.
* ``invalid_params`` -- params failed JSON Schema validation.
* ``audit_row_invalid`` -- the audit row of the call can never be stored
  (for example a NUL character in the ticket id). Refused before the call;
  ``extras["field"]`` names the value, never its content.
* ``invalid_op_schema`` -- the **stored** ``parameter_schema`` itself is
  broken: it carries a ``$ref`` the validator cannot resolve within the
  stored schema document (a descriptor ingested before #3095's
  component bundling, or a hand-registered op with a dangling ref). The
  caller's params were never judged; ``extras`` carries ``missing_ref``
  and a ``remediation`` naming re-ingest as the durable fix. Before
  #3095 this escaped as an unhandled ``PointerToNowhere`` -> HTTP 500.
* ``no_connector`` -- resolver couldn't pick a connector for the target.
  ``extras["exception_message"]`` carries the
  :exc:`~meho_backplane.connectors.NoMatchingConnector` text when the
  resolver was the source (G0.14-T1 #1142); pre-#1142 ingested-branch
  misses pass through the bare ``(product, version)`` form.
* ``ambiguous_connector`` -- the resolver matched two or more
  connectors and the tie-break ladder couldn't pick. The
  :exc:`~meho_backplane.connectors.AmbiguousConnectorResolution`
  message naming the candidate set + the remediation step lands in
  ``extras["exception_message"]``. G0.14-T1 (#1142) added this branch
  to both the ``ingested`` and ``typed``/``composite`` source-kind
  paths; pre-#1142 the exception bubbled past the dispatcher as a
  bare 500.
* ``target_required`` -- a typed/composite op whose handler is a
  connector-bound (self-first) method was invoked with ``target=None``.
  The instance the method binds to is reached *through* the target, so a
  ``None`` target is an omitted-argument usage error. Caught at
  connector-resolution time (G0.20-T6 #1142 follow-up, #1506) before the
  handler proceeds unbound and trips ``dispatch_typed``'s self-guard
  :exc:`RuntimeError`. A module-level handler (no ``self``) needs no
  target and dispatches unchanged. Since #4139 every op that needs a
  target (:func:`descriptor_requires_target`, which includes every
  ``ingested`` op) is checked right after the descriptor lookup, before
  the policy gate, so it never surfaces as ``no_connector``.
* ``target_connector_mismatch`` -- a typed/composite op whose handler is
  a connector method, called on a target whose connector does not have
  that method (a linux op on an rke2 target). Refused right after the
  connector list check, before the policy gate and any wait for approval,
  with one audit row (:mod:`~meho_backplane.operations._target_connector_match`).
* ``connector_not_allowed`` -- a hosted agent with a connector list called
  an op on a target whose connector is not in the list, or that resolves
  no single connector. Refused right after the target check and before the
  mismatch check, so the answer names only connectors in the list. One
  audit row, no approval request
  (:mod:`~meho_backplane.operations._target_connector_limit`).
* ``handler_unreachable`` -- ``importlib`` couldn't resolve
  ``handler_ref``, or the resolved symbol is not callable.
* ``denied`` -- the policy gate issued an outright ``deny`` verdict.
* ``awaiting_approval`` -- the policy gate issued a ``needs_approval``
  verdict; a durable :class:`~meho_backplane.db.models.ApprovalRequest`
  row was created. ``extras["approval_request_id"]`` carries the UUID.
* ``write_capability_denied`` (status ``denied``) -- the op needed
  approval, but its park-time permission preflight said the write will
  be denied, so no approval row was created (#3542).
* ``connector_unsupported`` -- the connector / handler raised
  :exc:`NotImplementedError`: it *deliberately* does not implement
  what the dispatch requires (an unsupported ``target.auth_model``;
  an unreplaced ingest auto-shim). G0.23-T1 (#1627). The exception
  message is promoted verbatim into the ``error`` string and
  ``extras["detail"]``; ``extras["cause"]`` distinguishes
  ``unsupported_feature`` (fix the target config) from
  ``unreplaced_auto_shim`` (register the per-product subclass).
* ``connector_http_403`` -- the connector raised
  :exc:`httpx.HTTPStatusError` with a ``403`` status: the upstream
  refused the call (e.g. a GitHub App with ``issues: read`` but not
  ``issues: write``, or a vendor that answers a wrong password or a
  locked account with 403). G0.24-T4 (#1649), extending #1627's pattern
  to the transport-error sibling. The ``error`` names both causes
  (connector-agnostically -- any upstream 403); ``extras`` carries ``http_status=403``, the upstream
  ``upstream_message``, and any standard GitHub permission headers
  (``permission_headers``) that were present. The sibling
  ``connector_http_422`` (#1649) covers a ``422`` invalid-payload
  rejection in the same arm.
* ``connector_auth_failed`` -- the connector raised
  :exc:`httpx.HTTPStatusError` with an auth-class status (typed connectors:
  ``401`` plus vRLI's ``440``; a profiled connector: its profile-declared
  ``expiry_statuses``, the single source #1973 shares with the session
  harness): the credential reached the host but was rejected on
  authentication. T5 (#1804), the auth sibling of ``connector_http_403``
  in the same arm. The session connectors already retry once on a 401
  internally, so a 401 here means re-login *also* failed -- the
  credential is missing/invalid/expired in Vault, or the ``auth_model``
  is wrong. The ``error`` names the ``host``, the status, the likely
  session/credential-expiry or misconfigured-``auth_model`` cause, and
  the verify-the-Vault-credential/``auth_model`` remediation; ``extras``
  carries ``http_status`` (the actual auth-class status), ``host``, and
  the upstream ``upstream_message``. Only the auth-class set is siphoned
  here; every other ``HTTPStatusError`` status (404, 429, 5xx) falls
  through to ``connector_error`` (429 rate-limit is a deliberate
  follow-up, not this surface).
* ``connector_tls_verify_failed`` -- the connector raised
  :exc:`httpx.ConnectError` whose ``__cause__`` is an
  :exc:`ssl.SSLCertVerificationError` (with a ``CERTIFICATE_VERIFY_FAILED``
  substring fallback): the socket opened but the host's certificate chain
  is not trusted (a self-signed / internal-CA appliance). Initiative
  #1774 T3 (#1782), extending the #1627/#1649 dispatch structured-cause
  pattern to the connect-error sibling. The ``error`` names the ``host``
  + three remediations (the global ``SSL_CERT_FILE`` / trust-bundle path,
  the per-target ``tls_ca_pin`` CA-pin secure supersession (T5 #1784), and
  the ``verify_tls=false`` audited last resort); ``extras`` carries
  ``host``, the raw SSL string in ``exception_message``, and the three
  ``remediation_*`` clauses. Only TLS-verify failures are siphoned here;
  every other ``ConnectError`` (DNS, connection-refused, timeout) falls
  through to ``connector_error``.
* ``connector_vault_forbidden`` -- the handler raised
  :exc:`hvac.exceptions.Forbidden`: Vault answered ``permission denied``
  under the operator's identity. #2091 (Initiative #2150), extending the
  #1627/#1649 structured-cause pattern to the Vault-authorization
  sibling. Three answers, by what Vault refused:

  * the target's own ``secret_ref`` (the shared loader in
    ``connectors/_shared/vault_creds.py`` raises
    :exc:`~meho_backplane.connectors._shared.vault_creds.TargetSecretForbiddenError`):
    the ``error`` names the target and its ``secret_ref``, says whether
    MEHO built the ref from the target name (``secret_ref_derived``), and
    advises a path MEHO may read plus ``meho targets update``. It holds no
    Vault text and no Vault address;
  * another path on a target (a plain ``Forbidden``): the ``error`` names
    that path (``refused_path``, never the Vault address) and says "read"
    or "write" by the request method hvac keeps on the error;
  * no target (a typed ``vault.*`` op denied by the Vault ACL itself): the
    target-less generic shape. It names only the requested path. The Vault text
    and address are in no field; the server log has the text, with the
    address and secrets cut.

  The advice never says to widen the deploy-owned Vault policy.
  ``extras`` carries ``secret_ref`` / ``secret_ref_derived`` /
  ``expected_secret_ref`` / ``exception_class``. Login-phase denials are
  wrapped into the ``VaultClientError`` family before the handler sees
  them and still fall through to ``connector_error``.
* ``connector_probe_refused`` -- a ``net.*`` handler raised
  :exc:`~meho_backplane.connectors.net.allowlist.ProbeNotAllowedError`:
  ``MEHO_NETDIAG_PROBE_ALLOWLIST`` does not cover the destination it was
  asked to dial, so no socket was opened. #2784, extending the
  #1627/#2091 structured-cause pattern to the probe-policy sibling.
  Until #2784 the handlers converted this into a reading-shaped
  ``status="ok"`` result (``connected=false``,
  ``reason="not_in_probe_allowlist"``), so a Sensor asserting on the
  reading read a refused probe as a **down host** and flipped
  ``critical``; failing the dispatch instead lands it in the truthful
  ``unknown`` alongside the credential-denied case. The ``error`` names
  the env var, states that no probe ran, and carries the
  add-the-range-or-hostname remediation; ``extras`` carries
  ``allowlist_env`` / ``host`` (the caller's own destination string, never
  a resolved address) / ``detail`` / ``exception_class``. The one refusal
  that is *not* classified here is ``net.http_probe``'s mid-chain redirect
  re-gate -- the prior hop answered, so that stays a ``status="ok"``
  ``blocked_redirect`` observation and never reaches the dispatcher.
* ``probe_pool_busy`` -- a ``net.*`` handler raised
  :exc:`~meho_backplane.connectors.net.probe_pool.ProbePoolBusyError`: the
  caller's tenant already had its share of the probe pool in use, or the
  probe waited in the pool's queue longer than its own timeout. No socket
  was opened. ``extras`` carries ``tenant_share`` / ``detail`` /
  ``exception_class``. Narrowed out of the generic arm the same way as
  ``connector_probe_refused``.
* ``connector_error`` -- the connector / handler raised any other
  exception (any :exc:`httpx.HTTPStatusError` whose status is none of
  403 / 422 / the auth-class set, any non-TLS :exc:`httpx.ConnectError`
  included, and the reducer / redaction middleware raised *any*
  exception -- the ``connector_unsupported`` / ``connector_http_403`` /
  ``connector_http_422`` / ``connector_auth_failed`` /
  ``connector_tls_verify_failed`` / ``connector_vault_forbidden``
  classifications apply only to the
  source-kind branch where connector code runs). The raised exception's
  class name lands in
  ``extras["exception_class"]``; the (length-capped) message in
  ``extras["exception_message"]``.

Why "always return, never raise"
================================

Two distinct dispatch surfaces consume this function:

* HTTP routes via FastAPI -- a raised exception turns into a 500 via
  the chassis exception handler. Useful for genuine programming bugs
  (the dispatcher tries to import a handler from a deleted module),
  not for user-input errors (bad params, unknown op-id).
* MCP tool handlers, CLI verbs, and recursive composite calls -- the
  caller wants a structured result it can render to the operator; a
  raised exception across the MCP JSON-RPC boundary turns into a
  generic 500 with no diagnostic surface.

Returning a structured :class:`OperationResult` for every operator-
visible failure mode keeps the contract uniform across the three call
sites; genuine programming bugs (DB connection drops, audit insert
failures) are caught + logged via
:func:`~meho_backplane.operations._audit.audit_safe`'s
exception swallow, never crashing the dispatcher.

References
==========

* Parent Initiative -- #388 G0.6 (work item 5, "the heart of the substrate").
* Prerequisites -- #392 (tables + ORM), #393 (resolver), #394 (ABC
  metadata), #395 (typed-op registration helper).
* Audit row schema -- :class:`~meho_backplane.db.models.AuditLog`
  (extended in #351 with ``target_id``).
* Broadcast event schema -- :class:`~meho_backplane.broadcast.events.BroadcastEvent`.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import structlog

from meho_backplane.auth.agent_admission import is_agent_caller
from meho_backplane.auth.caller_record import apply_caller_block, caller_columns
from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.auth.principal_block import PrincipalBlockUnavailableError
from meho_backplane.auth.principal_block_run import mark_step_refused
from meho_backplane.auth.secret_read_as import track_secret_read_as
from meho_backplane.broadcast.announce_gate import announce_gate_blocks
from meho_backplane.connectors import OperationResult, ResolutionLabel, resolve_target_version
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.resolver import stale_openbao_probe_hint
from meho_backplane.db.models import AuditEventClass, PermissionVerdict
from meho_backplane.operations._after_gate import AfterGateCheck, checks_after_gate
from meho_backplane.operations._audit import (
    audit_safe,
    parent_audit_id_var,
    policy_decision_var,
    policy_rule_var,
    restore_audit_extras,
    reveal_secret_var,
    snapshot_audit_extras,
    with_audit_receipt,
)
from meho_backplane.operations._catalog_guard import select_catalog_for_target
from meho_backplane.operations._dispatch.approval_card import _build_proposed_effect  # noqa: F401
from meho_backplane.operations._dispatch.audit_rows import (
    _audit_denied_and_return,
    _audit_error_and_return,
    _elapsed_ms,
    _error_extras_for_audit,
    _refuse_reveal,
)
from meho_backplane.operations._dispatch.call_checks import (
    _audited_stop,
    new_call_refusal,
    stop_before_gate,
)
from meho_backplane.operations._dispatch.connector_step import (
    _ingested_refusal_of,
    _resolve_connector_instance,
)
from meho_backplane.operations._dispatch.descriptor_hints import (  # noqa: F401
    _pagination_hint_from_descriptor,
    _result_digest_from_descriptor,
    _result_document_from_descriptor,
    _result_handle_from_descriptor,
    _result_objects_from_descriptor,
    _result_ordering_from_descriptor,
    _result_scalars_from_descriptor,
)
from meho_backplane.operations._dispatch.find_operation import descriptor_requires_target
from meho_backplane.operations._dispatch.park_call import (
    HANDOFF_KEY_MISSING_REASON,
    _handle_needs_approval,
)
from meho_backplane.operations._dispatch.policy_step import (
    _agent_step_refusal,
    _requester_runs_approved_call,
)
from meho_backplane.operations._dispatch.redact_answer import _secret_view
from meho_backplane.operations._dispatch.run_operation import _execute_and_audit
from meho_backplane.operations._dispatch.terminal_error import (  # noqa: F401
    _composite_error_guidance,
    _composite_error_summary,
    _composite_terminal_error_code,
    _terminal_error_inline_fields,
)
from meho_backplane.operations._errors import (
    result_ambiguous_connector,
    result_announce_required,
    result_denied,
    result_license_read_off,
    result_no_connector,
    result_target_required,
    result_unknown_connector,
    result_unknown_op,
)
from meho_backplane.operations._handler_resolve import (
    forget_target_if_changed,
    get_or_create_connector_instance,
    import_handler,
    reset_connector_instance_cache,
    reset_handler_cache,
)
from meho_backplane.operations._ingested_owner import INGESTED_REFUSALS, result_ingested_refusal
from meho_backplane.operations._license_refusal import (
    LICENSE_READ_OFF,
    audit_license_read_off,
    license_read_stand_in,
)
from meho_backplane.operations._lookup import lookup_descriptor, parse_connector_id
from meho_backplane.operations._op_miss import op_miss_result
from meho_backplane.operations._pre_policy_audit import (
    audit_pre_policy_refusal,
    bound_refusal_text,
    is_db_safe_identifier,
)
from meho_backplane.operations._principal_block_gate import (
    refusal_for_blocked_step,
    refuse_step_if_blocked,
)
from meho_backplane.operations._secret_values import (
    has_caller_only_fields,
    hides_secret_values,
    split_reveal_secret,
)
from meho_backplane.operations._session_expired_hook import drop_login_before_approved_change
from meho_backplane.operations._target_connector_limit import refuse_target_connector_not_allowed
from meho_backplane.operations._target_connector_match import refuse_target_connector_mismatch
from meho_backplane.operations._target_freshness import (
    TARGET_CHANGED_CODE,
    TARGET_CHANGED_MESSAGE,
    check_target_unchanged_before_handler,
)
from meho_backplane.operations._target_version_range import refuse_version_outside_range
from meho_backplane.operations._validate import (
    compute_audit_params_hash,
    compute_params_hash,
    policy_gate,
)
from meho_backplane.operations.approved_run_rights import (
    REQUESTER_RECORD_MISSING,
    approved_run_refusal,
)
from meho_backplane.operations.approved_step_check import approved_step_refusal
from meho_backplane.operations.composite import (
    COMPOSITE_DEPTH_TOP_LEVEL,
    CompositeRecursionLimitExceeded,
    DispatchChild,
    approved_run_var,
    composite_depth_var,
    runs_after_approval,
)
from meho_backplane.operations.composite_steps import (
    child_read_sent_again,
    earlier_run_sent_a_request,
    mark_child_cleared_by_person,
    note_child_op_class,
)
from meho_backplane.operations.deny_reasons import (
    AGENT_HANDOFF_REFUSED,
    INGESTED_CREDENTIAL_MINT_REFUSED,
    INSUFFICIENT_ROLE,
    POLICY_DENIED,
    ROLE_INSUFFICIENT,
)
from meho_backplane.operations.dispatch_limits import release_dispatch_slot
from meho_backplane.operations.license_reads import is_license_read
from meho_backplane.operations.op_class_of import (
    descriptor_op_class,
    is_audit_query_op,
    note_ran_op_class,
    write_note_op_class,
)
from meho_backplane.operations.reducer import PassThroughReducer, Reducer
from meho_backplane.operations.reveal_console_only import may_return_secret_values
from meho_backplane.operations.role_floors import reader_change_denial, role_floor_denial
from meho_backplane.operations.run_step_rules import run_step_wait_reason
from meho_backplane.operations.secondary_target_policy import (
    act_binding,
    approved_agent_requester,
    run_step_caller,
)
from meho_backplane.operations.service_grants import credential_call_waits
from meho_backplane.operations.shutdown_drain import track_operation
from meho_backplane.operations.target_param import (
    declared_target,
    declared_target_param,
    gone_answer,
)
from meho_backplane.operations.wait_when_set import raise_descriptor_for_call
from meho_backplane.policy.stamp import row_rule, take_rule
from meho_backplane.targets.caller_view import binds_caller_view

_log = structlog.get_logger(__name__)

__all__ = [
    "HANDOFF_KEY_MISSING_REASON",
    "CompositeRecursionLimitExceeded",
    "DispatchChild",
    "Dispatcher",
    "compute_params_hash",
    "descriptor_requires_target",
    "dispatch",
    "import_handler",
    "parent_audit_id_var",
    "reset_dispatcher_caches",
    "set_default_reducer",
]

# Module-level default reducer instance. T6 (#397) will swap in the
# real reducer via :func:`set_default_reducer` (or replace the module
# outright); T5 wires a pass-through so the dispatcher's reducer
# invocation point is exercised end-to-end today.
_DEFAULT_REDUCER: Reducer = PassThroughReducer()


def set_default_reducer(reducer: Reducer) -> None:
    """Replace the module-level default reducer.

    T6 ships the per-op reducer selection logic; this hook lets the
    integration test in T6 install a real reducer without monkeypatching
    the dispatcher import. Production callers leave the default alone.
    """
    global _DEFAULT_REDUCER
    _DEFAULT_REDUCER = reducer


def reset_dispatcher_caches() -> None:
    """Empty the handler-ref + connector-instance caches.

    Test-only -- production code relies on the lifetime caching to
    amortise the importlib walk and the connector instantiation cost.
    Tests that re-register handlers or swap connector classes between
    test functions call this to start each test from a clean slate.
    """
    reset_handler_cache()
    reset_connector_instance_cache()


#: Type alias for the dispatcher callable a composite handler receives.
#: Composite handlers take ``(operator, target, params, dispatch)``; the
#: ``dispatch`` argument is annotated with this alias so static type
#: checkers see the same signature as :func:`dispatch` itself without
#: forcing handlers to import the function for typing alone.
type Dispatcher = Callable[..., Awaitable[OperationResult]]


@binds_caller_view
# code-quality-allow: 8-phase orchestrator -- phases stay linear so the
# 8-numbered-steps contract in the module docstring stays grep-visible;
# splitting would scatter structured-error returns + obscure never-raises.
async def dispatch(
    *,
    operator: Operator,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
    _approved: bool = False,
    preview_hash: str | None = None,
    idempotency_key: str | None = None,
    console_value_page: bool = False,
) -> OperationResult:
    """Single entry point for every MEHO operation.

    See the module docstring for the full algorithm + error contract.
    The function never raises; every operator-visible failure mode
    returns a structured :class:`OperationResult`.

    ``preview_hash`` is the caller-presented preview-result-hash binding
    for the ``destructive`` tier (#3197): the hash a prior
    ``preview_operation`` of the identical ``(connector_id, op_id, target,
    params)`` returned. It is consulted **only** when the op is
    ``safety_level='destructive'`` and the policy gate routes the call to
    ``needs-approval`` — the park is refused fail-closed unless it matches
    the server-recomputed preview hash (see :func:`_destructive_binding_refusal`).
    ``None`` (the default) for every non-destructive dispatch and on the
    ``_approved`` resume path (the binding was verified at park + approve).

    ``idempotency_key`` is an optional client-chosen retry key (#3486). It
    is consulted **only** when the call parks for approval: a retry of the
    identical call by the same principal returns the existing live
    approval request instead of a second one (see
    :func:`_handle_needs_approval`). Ignored on every other path.

    ``_approved`` is an **internal** flag set only by the approval-queue
    resume path (:mod:`meho_backplane.api.v1.approvals`) after a human
    operator has explicitly approved a parked ``needs-approval`` request.
    The policy gate (Step 4) does not ask for the approval again — running
    the full gate would re-queue the call (a
    human/service principal now routes ``requires_approval`` to
    ``needs-approval`` per G11.7-T1 #1401; an agent re-hits the same
    floor), so the approved op would loop back into the queue and never
    execute. The run still checks again what can change while the call
    waits (:mod:`.approved_run_rights`). It is not part of the public
    agent/MCP/CLI surface; the gate is the only authorization path for an
    ordinary dispatch.

    While the pod stops (#5024, :mod:`.shutdown_drain`), a new top-level
    call is refused with ``meho_shutting_down`` before anything is sent.
    A step of a running multi-step operation and an approved run whose
    claim was already taken are not new work and go on. Every top-level
    call is kept in the list of running calls, so the stopping pod can wait
    for it and record it when it does not finish.

    A call of a person an admin blocked is refused before anything is sent
    (:mod:`._principal_block_gate`). Each step of a multi-step operation
    checks the block list again, so a block made while the operation runs
    stops its next step.

    ``console_value_page`` is ``True`` only when one of the three value
    pages of the web console sends the call
    (:mod:`.reveal_console_only`). A step of a multi-step operation never
    carries it.
    """
    # #6044: no policy rule until this call's own policy gate runs. A step
    # of a multi-step operation that is refused before its gate (wrong
    # target, bad params, rate limit) must not write the parent's rule on
    # its audit row. The reset puts the parent's rule back.
    rule_token = policy_rule_var.set(None)
    try:
        # Each call notes only the secret reads it made itself, from its first
        # check on, so a refusal row of a step never takes the parent's value.
        with track_secret_read_as():
            if composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL:
                # A step of a multi-step operation: the person may be blocked
                # since the operation started, so each step checks again, with
                # the person who asked when an approver runs it.
                blocked_step = await refuse_step_if_blocked(op_id, operator)
                if blocked_step is not None:
                    _log.info(
                        "dispatch_step_refused_principal_blocked",
                        op_id=op_id,
                        operator_sub=operator.sub,
                    )
                    return await audit_pre_policy_refusal(
                        blocked_step,
                        operator=operator,
                        connector_id=connector_id,
                        op_id=op_id,
                        target=target,
                        approved=_approved,
                    )
                return await _dispatch_now(
                    operator=operator,
                    connector_id=connector_id,
                    op_id=op_id,
                    target=target,
                    params=params,
                    _approved=_approved,
                    preview_hash=preview_hash,
                    idempotency_key=idempotency_key,
                )
            not_started = await new_call_refusal(op_id, operator, approved=_approved)
            if not_started is not None:
                return await audit_pre_policy_refusal(
                    not_started,
                    operator=operator,
                    connector_id=connector_id,
                    op_id=op_id,
                    target=target,
                    approved=_approved,
                )
            caller_payload: dict[str, Any] = {}
            audit_query = is_audit_query_op(op_id)
            apply_caller_block(caller_payload, operator, audit_query=audit_query)
            async with track_operation(
                op_id=op_id,
                connector_id=connector_id,
                operator_sub=operator.sub,
                tenant_id=operator.tenant_id,
                approved_run=_approved,
                caller=caller_columns(operator),
                caller_payload=caller_payload,
                audit_query=audit_query,
            ):
                return await _dispatch_now(
                    operator=operator,
                    connector_id=connector_id,
                    op_id=op_id,
                    target=target,
                    params=params,
                    _approved=_approved,
                    preview_hash=preview_hash,
                    idempotency_key=idempotency_key,
                    console_value_page=console_value_page,
                )
    finally:
        policy_rule_var.reset(rule_token)


async def _dispatch_now(
    *,
    operator: Operator,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
    _approved: bool = False,
    preview_hash: str | None = None,
    idempotency_key: str | None = None,
    console_value_page: bool = False,
) -> OperationResult:
    """Run one operation call: the body of :func:`dispatch`."""
    started = time.monotonic()
    # ``reveal_secret`` is a MEHO dispatch control, not a connector op param.
    # Strip it before hashing / schema validation / handler forwarding: every
    # answer hides its secret-named fields by default, and a secret read (a
    # ``credential_read`` op, or an op of ``_secret_values._VALUE_HIDING_OPS``)
    # hides every value. Getting the values back needs this explicit opt-in
    # from a console value page (stamped on the audit row; every other such
    # call is refused: an agent's with ``agent_reveal_refused``, the rest with
    # ``reveal_console_only``). Stripping keeps the flag off the op's
    # ``additionalProperties: false`` schema, out of the handler's params,
    # and out of ``params_hash`` -- so a hidden answer and its reveal share
    # one hash (the reveal choice is recorded separately on the audit row,
    # and a call that waits for approval keeps it on the approval request).
    params, reveal_secret = split_reveal_secret(params, op_id)
    # The hash every audit row of this dispatch carries: keyed, with
    # secret-named values left out. A parked approval stores the full
    # approval hash instead (``_handle_needs_approval``).
    params_hash = compute_audit_params_hash(params)
    # Reject NUL-containing or non-UTF-8 identifiers before querying PostgreSQL
    # so malformed caller text never crashes descriptor lookup before refusal auditing.
    if not is_db_safe_identifier(connector_id) or not is_db_safe_identifier(op_id):
        safe_conn = bound_refusal_text(connector_id) or "unknown"
        safe_op = bound_refusal_text(op_id) or "unknown"
        if not is_db_safe_identifier(connector_id):
            miss = result_unknown_connector(safe_conn, safe_op, _elapsed_ms(started))
            code = "unknown_connector"
        else:
            miss = result_unknown_op(
                safe_op,
                0,
                _elapsed_ms(started),
                connector_id=safe_conn,
            )
            code = "unknown_op"
        return await audit_pre_policy_refusal(
            miss,
            operator=operator,
            connector_id=connector_id,
            op_id=op_id,
            target=target,
            params_hash=params_hash,
            approved=_approved,
            refusal_code=code,
        )
    product, version, impl_id = parse_connector_id(connector_id)

    # --- Step 2: descriptor lookup ----------------------------------------
    descriptor = await lookup_descriptor(
        tenant_id=operator.tenant_id,
        product=product,
        version=version,
        impl_id=impl_id,
        op_id=op_id,
    )
    if descriptor is None:
        miss = await op_miss_result(
            tenant_id=operator.tenant_id,
            connector_id=connector_id,
            op_id=op_id,
            triple=(product, version, impl_id),
            started=started,
            target=target,
        )
        if miss.extras.get("error_code") != LICENSE_READ_OFF:
            return await audit_pre_policy_refusal(
                miss,
                operator=operator,
                connector_id=connector_id,
                op_id=op_id,
                target=target,
                params_hash=params_hash,
                approved=_approved,
            )
        # #5791: the refused licence read gets its own audit row.
        return await audit_license_read_off(
            miss,
            operator=operator,
            descriptor=license_read_stand_in(
                product=product, version=version, impl_id=impl_id, op_id=op_id
            ),
            target=target,
            params_hash=params_hash,
        )
    # An ingested read of licence keys never runs: the ingest would give it
    # the safe level of its HTTP method, and its answer carries the keys in
    # full. Refused before the target check, the catalog guard, the policy
    # gate and any vendor call, whatever the row's enable flag says. The
    # refusal gets its own audit row (#5791).
    if descriptor.source_kind == "ingested" and is_license_read(descriptor.method, descriptor.path):
        return await audit_license_read_off(
            result_license_read_off(op_id, _elapsed_ms(started)),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params_hash=params_hash,
        )
    # #8039: an op that names its target in a param finds it below, before
    # the policy gate. The target checks of a connector-bound op here do not
    # apply to it; a target the call carries is only compared with that one.
    carried_target = target
    if declared_target_param(op_id) is not None:
        target = None
    # #4139: an op that needs a target (every ingested op, or a typed op
    # bound to a connector) and got none fails here with one clear line,
    # before the catalog guard, the policy gate or a wait for approval.
    if target is None and descriptor_requires_target(descriptor):
        return await audit_pre_policy_refusal(
            result_target_required(op_id, _elapsed_ms(started)),
            operator=operator,
            connector_id=connector_id,
            op_id=op_id,
            descriptor=descriptor,
            params_hash=params_hash,
            approved=_approved,
        )
    # A hosted agent with a connector list may use only targets whose
    # connector is in the list. Refused here, before the policy gate. This
    # check comes first, so its answer (which names only the listed
    # connectors) is the one a caller with a list gets.
    not_allowed = await refuse_target_connector_not_allowed(
        operator=operator,
        descriptor=descriptor,
        target=target,
        params_hash=params_hash,
        started=started,
    )
    if not_allowed is not None:
        return not_allowed
    # A connector-bound op whose handler the target's connector does not
    # have (a linux op on an rke2 target) cannot run. Refused here too,
    # before the policy gate and any wait for approval, with its own audit row.
    mismatch = await refuse_target_connector_mismatch(
        operator=operator,
        descriptor=descriptor,
        target=target,
        params_hash=params_hash,
        started=started,
    )
    if mismatch is not None:
        return mismatch
    # A target whose known version is outside the range of the connector
    # picked for it (through the fallback entry) is refused the same way.
    outside = await refuse_version_outside_range(
        operator=operator,
        descriptor=descriptor,
        target=target,
        params_hash=params_hash,
        started=started,
    )
    if outside is not None:
        return outside

    # --- Step 3: catalog target guard + parameter_schema validation -------
    # A connector may opt an ingested catalog into a target-compatibility
    # guard. When the named catalog cannot serve the target but a sibling
    # catalog of the same implementation can and has the same op enabled,
    # the dispatch moves to that sibling (#3600): its descriptor, its
    # connector_id (so policy, approval and audit name what really runs),
    # and its parameter schema. The params are checked once, after this
    # choice, against the descriptor that will run -- so for a guarded
    # ingested op, ``unqualified_target_version`` comes before
    # ``invalid_params``. An approval resume (``_approved``) never
    # switches: the approver saw and the gate checked the stored catalog,
    # and this path skips both. If the target's detected version moved
    # while the request waited, the resume is refused and the caller
    # must make a new request. A composite op is checked here against the
    # target version range its connector states for composites (one check
    # for the whole composite; its steps are not checked again).
    selection = await select_catalog_for_target(
        operator=operator,
        descriptor=descriptor,
        connector_id=connector_id,
        target=target,
        params_hash=params_hash,
        started=started,
        allow_sibling=not _approved,
    )
    if isinstance(selection, OperationResult):
        return selection
    pre_resolved_connector_class = selection.connector_class
    if selection.descriptor is not descriptor:
        descriptor = selection.descriptor
        connector_id = selection.connector_id
        product, version = descriptor.product, descriptor.version
    # The class comes from the row that runs, after any switch to a sibling
    # catalog, so the audit row, the policy and these flags all use the same
    # row. A stored class of an ingested op (a connector's safety floor set it
    # at ingest) counts like any other.
    op_class = descriptor_op_class(descriptor)
    # The outer MCP row of ``call_operation`` hides the detail by this class.
    note_ran_op_class(op_class)
    # A step of a multi-step operation keeps the class of this row on its
    # journal entry: it decides whether the entry may keep the result.
    note_child_op_class(op_id, op_class)
    secret_read = op_class == "credential_read" or hides_secret_values(op_id)
    if declared_target_param(op_id) is not None:
        target, no_target = await declared_target(operator, op_id, carried_target, params)
        if no_target is not None:
            return await audit_pre_policy_refusal(
                no_target.model_copy(update={"duration_ms": _elapsed_ms(started)}),
                operator=operator,
                connector_id=connector_id,
                op_id=op_id,
                descriptor=descriptor,
                target_raw=carried_target,
                params_hash=params_hash,
                approved=_approved,
            )
    # --- Steps 3, 3.4, 3.5 and the reveal refusal: the checks before the gate.
    # One function, shared with the preview of a ``reveal_secret`` call. The
    # refusal of a reveal gets its row below, with the reveal choice bound.
    stop, _dispatch_slot_key = await stop_before_gate(
        operator=operator,
        descriptor=descriptor,
        op_id=op_id,
        params=params,
        params_hash=params_hash,
        started=started,
        reveal_refused=reveal_secret
        and not may_return_secret_values(operator, console_value_page=console_value_page),
        approved=_approved,
    )
    if stop is not None and stop.kind != "reveal":
        return await _audited_stop(
            stop,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            approved=_approved,
        )

    # --- Step 4: policy gate ---------------------------------------------
    # On the approval-queue resume path (``_approved``) a person already
    # approved this exact call, so the gate does not ask for it again. The
    # rights of who asked are checked again in the ``else`` branch below.
    # #130: scope the policy-gate verdict to this dispatch so both audit
    # writers (the dispatch-row writer and the approval-queue writer) can
    # stamp ``audit_log.policy_decision`` off ``policy_decision_var`` without
    # threading it through every write call site. Bound to the decided
    # verdict below (or to ``needs-approval`` on the approval resume path,
    # where a person approved the call). The token reset in the
    # ``finally`` restores a composite parent dispatch's verdict after a
    # child ``dispatch`` rebinds the var, and clears it for the next dispatch
    # reusing this task.
    _verdict_token = policy_decision_var.set(None)
    # Stamp the reveal choice on the audit row: on every secret read
    # (True/False = values / names only), and on any other operation only
    # when the caller asked for the values (True). Every other dispatch binds
    # ``None`` so the key stays absent. Same token/finally reset discipline
    # as ``policy_decision_var`` so a composite parent's value is restored
    # after a child dispatch rebinds it.
    _reveal_token = reveal_secret_var.set(reveal_secret if (secret_read or reveal_secret) else None)
    # #3980: a person approved this run, so the internal steps of a
    # multi-step operation go ahead under that approval
    # (``composite.enforce_subop_policy``). A child dispatch inherits it and
    # reads it after its policy gate below.
    _approved_run_token = approved_run_var.set(True) if _approved else None
    # #5211: ``audit_*`` keys the handler binds belong to this dispatch's
    # row only; the ``finally`` puts the caller's keys back.
    _audit_extras = snapshot_audit_extras()
    try:
        if stop is not None:
            return await _refuse_reveal(
                stop.result,
                operator=operator,
                descriptor=descriptor,
                target=target,
                params_hash=params_hash,
            )
        if has_caller_only_fields(op_id) and (
            not is_human_principal(operator)
            or is_agent_caller(operator)
            or approved_agent_requester() is not None
        ):
            denied = result_denied(
                op_id,
                "Only a person can export a secret handoff token. Nothing was sent to the target.",
                _elapsed_ms(started),
                reason_code=AGENT_HANDOFF_REFUSED,
            )
            return await _refuse_reveal(
                denied,
                operator=operator,
                descriptor=descriptor,
                target=target,
                params_hash=params_hash,
            )
        # A credential read that shows the hidden values only on request
        # (vault.kv.read) waits for approval when the call asks for them, and
        # some params make a call wait for a person on every call.
        raise_descriptor_for_call(descriptor, params, reveal_secret=reveal_secret)
        if not _approved:
            # G11.2-T3: async, three-state verdict (auto-execute / needs-approval
            # / deny). The call site signature is unchanged; the function now
            # awaits a DB read to load the principal's AgentPermission rows.
            # In a run after a person's approval, a child call is judged as the
            # one who asked for the run, whoever pressed the button.
            child = composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL
            caller = run_step_caller(operator) if child else (operator, None)
            gate_code: str | None = None
            gate_reason: str | None
            judged: Operator = operator
            judged_act: str | None = None
            if isinstance(caller, str):
                verdict, gate_reason = PermissionVerdict.DENY, caller
                gate_code = REQUESTER_RECORD_MISSING
            else:
                judged, judged_act = caller
                with act_binding(judged_act):
                    verdict, gate_reason = await policy_gate(
                        operator=judged,
                        descriptor=descriptor,
                        target=target,
                        connector_id=connector_id,
                        preview_hash=preview_hash,
                        params=params,
                    )
            # The rule the gate kept for this call.
            kept_rule = take_rule()
            policy_rule_var.set(kept_rule)
            # The level in force the gate decided with; the approval card stores it.
            level_in_force = kept_rule.level if kept_rule is not None else None
            # #3980: in a run after a person's approval, a child call on the
            # approval card goes ahead under that approval, and any other child
            # call waits for its own approval (``run_step_wait_reason``). A
            # ``deny`` stays a deny. A credential read that a resume sends
            # again is refused whenever it would wait: an approval request
            # for it alone cannot finish the waiting run. A read that this
            # run sent at once before the wait is sent again with no new wait.
            if (
                verdict is not PermissionVerdict.DENY
                and composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL
                and runs_after_approval()
            ):
                if verdict is PermissionVerdict.NEEDS_APPROVAL and child_read_sent_again(op_id):
                    verdict = PermissionVerdict.DENY
                    gate_reason = (
                        f"composite_resume_read_not_sent: the step {op_id!r} reads a "
                        "credential; the run after an approval sends it again only when "
                        "its policy lets it go ahead with no person"
                    )
                elif child_read_sent_again(op_id):
                    # A read sent again waits only for its credential class.
                    if credential_call_waits(
                        descriptor.op_id, getattr(descriptor, "op_class", None)
                    ):
                        _log.info("composite_credential_child_waits_after_approval", op_id=op_id)
                        verdict = PermissionVerdict.NEEDS_APPROVAL
                else:
                    with act_binding(judged_act):
                        step_wait = await run_step_wait_reason(
                            verdict,
                            kept_rule,
                            [descriptor],
                            judged,
                            target=target,
                            connector_id=connector_id,
                            params=params,
                        )
                    if step_wait is None and verdict is PermissionVerdict.NEEDS_APPROVAL:
                        _log.info("composite_child_covered_by_approved_run", op_id=op_id)
                        mark_child_cleared_by_person(op_id)
                        verdict = PermissionVerdict.AUTO_EXECUTE
                    elif step_wait is not None:
                        _log.info("composite_child_keeps_own_approval", op_id=op_id)
                        verdict, gate_reason = PermissionVerdict.NEEDS_APPROVAL, step_wait
            if verdict is not PermissionVerdict.DENY:
                step_refusal = await _agent_step_refusal(
                    operator=operator,
                    descriptor=descriptor,
                    connector_id=connector_id,
                    target=target,
                )
                if step_refusal is not None:
                    verdict, gate_reason = PermissionVerdict.DENY, step_refusal
            # The audit table takes only the three known verdicts. An unknown
            # one is refused below, so its row says ``deny``.
            known_verdict = isinstance(verdict, PermissionVerdict)
            policy_decision_var.set(
                verdict.value if known_verdict else PermissionVerdict.DENY.value
            )
            # The rule that decided this verdict.
            policy_rule_var.set(row_rule(kept_rule, verdict))
            if verdict == PermissionVerdict.DENY:
                duration_ms = _elapsed_ms(started)
                # The row keeps the reason and its code (#5773), so the audit
                # log says which rule refused the call.
                denied = result_denied(
                    op_id, gate_reason or "policy denied", duration_ms, reason_code=gate_code
                )
                receipt = await audit_safe(
                    audit_id=uuid.uuid4(),
                    event_class=AuditEventClass.POLICY_DECISION,
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params_hash=params_hash,
                    result_status="denied",
                    duration_ms=duration_ms,
                    error_extras=_error_extras_for_audit(denied),
                )
                return with_audit_receipt(denied, receipt)
            if descriptor.source_kind == "ingested" and op_class == "credential_mint":
                denied = result_denied(
                    op_id,
                    (
                        "Imported operations that create credentials cannot run until a typed "
                        "connector or Vault sink stores the new credential. Nothing was sent to "
                        "the target."
                    ),
                    _elapsed_ms(started),
                    reason_code=INGESTED_CREDENTIAL_MINT_REFUSED,
                )
                return await _refuse_reveal(
                    denied,
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params_hash=params_hash,
                )
            if verdict == PermissionVerdict.NEEDS_APPROVAL:
                # G11.2-T4 (#817): write a durable ApprovalRequest row (+ its
                # synchronous "request" audit row) and return an
                # awaiting_approval result. Reached by an agent principal
                # whose verdict floors to needs-approval AND (G11.7-T1 #1401)
                # by a human/service principal hitting a requires_approval op
                # — both park the call durably for an operator to decide.
                duration_ms = _elapsed_ms(started)
                return await _handle_needs_approval(
                    op_id=op_id,
                    connector_id=connector_id,
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params=params,
                    params_hash=params_hash,
                    duration_ms=duration_ms,
                    preview_hash=preview_hash,
                    idempotency_key=idempotency_key,
                    reveal_secret=reveal_secret,
                    wait_reason=gate_reason,
                    level_in_force=level_in_force,
                )
            if verdict is not PermissionVerdict.AUTO_EXECUTE:
                # Defensive fail-closed: only an explicit AUTO_EXECUTE proceeds
                # to execution. Any unexpected verdict (a future enum member, a
                # bug in the resolver) denies rather than silently executing.
                duration_ms = _elapsed_ms(started)
                denied = result_denied(
                    op_id,
                    gate_reason or f"unexpected policy verdict {verdict!r}; denied",
                    duration_ms,
                    reason_code=POLICY_DENIED,
                )
                receipt = await audit_safe(
                    audit_id=uuid.uuid4(),
                    event_class=AuditEventClass.POLICY_DECISION,
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params_hash=params_hash,
                    result_status="denied",
                    duration_ms=duration_ms,
                    error_extras=_error_extras_for_audit(denied),
                )
                return with_audit_receipt(denied, receipt)

            # --- Opt-in announce gate (#3133) --------------------------
            # Verdict is AUTO_EXECUTE. In a tenant that has enabled the
            # announce gate, a caller's caution-or-higher write-class op is
            # rejected before execution unless the caller holds an active
            # announce claim covering it; a person is never asked (#3762).
            # Off by default and fail-open, so an ordinary dispatch
            # reaches this line and proceeds unchanged.
            # Not run on the ``_approved`` resume path -- an operator
            # already approved that exact call; re-gating it here would
            # strand an approved op behind an announce it can no longer add.
            # ``checks_after_gate`` is shared with ``meho policy explain``.
            announce_block = None
            if AfterGateCheck.ANNOUNCE_RULE in checks_after_gate(verdict):
                announce_block = await announce_gate_blocks(
                    operator,
                    op_class=write_note_op_class(descriptor),
                    safety_level=descriptor.safety_level,
                    target_name=getattr(target, "name", None),
                )
            if announce_block is not None:
                duration_ms = _elapsed_ms(started)
                receipt = await audit_safe(
                    audit_id=uuid.uuid4(),
                    event_class=AuditEventClass.POLICY_DECISION,
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params_hash=params_hash,
                    result_status="denied",
                    duration_ms=duration_ms,
                )
                return with_audit_receipt(
                    result_announce_required(op_id, announce_block, duration_ms), receipt
                )
        else:
            # Approval-queue resume path: the gate does not ask for the
            # approval again, because a person approved this exact call.
            # The rights checks of the approved run follow. Stamp the row with
            # the verdict that governed it — ``needs-approval`` — so the
            # executed row honestly records it was four-eyes-gated, not
            # auto-executed.
            policy_decision_var.set(PermissionVerdict.NEEDS_APPROVAL.value)
            # The approval queue refuses an approver below the op's role
            # floor at the decision, so an approved call was approved by a
            # person with the role. From an approvals surface the call runs
            # under that reviewer; check the role again here as a backstop.
            # The requester's own run (an agent's resume, a hosted agent
            # run, or a re-run of a failed call by the requester) gets the
            # checks of a new call of its own login in
            # ``approved_run_refusal`` below.
            # A requester whose role is now Reader may not ask for the
            # change again: its own run is refused with the Reader sentence.
            requester_runs = _requester_runs_approved_call(operator)
            role_denial, role_code = (
                (await reader_change_denial(operator, descriptor, params), INSUFFICIENT_ROLE)
                if requester_runs
                else (role_floor_denial(op_id, operator.effective_tenant_role), ROLE_INSUFFICIENT)
            )
            if role_denial is not None:
                if requester_runs:
                    policy_decision_var.set(PermissionVerdict.DENY.value)
                duration_ms = _elapsed_ms(started)
                denied = result_denied(op_id, role_denial, duration_ms, reason_code=role_code)
                receipt = await audit_safe(
                    audit_id=uuid.uuid4(),
                    event_class=AuditEventClass.POLICY_DECISION,
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params_hash=params_hash,
                    result_status="denied",
                    duration_ms=duration_ms,
                    error_extras=_error_extras_for_audit(denied),
                )
                return with_audit_receipt(denied, receipt)
            # The rights of who asked are checked again, as for a new call
            # of the same login made now (:mod:`.approved_run_rights`).
            rights_refusal = await approved_run_refusal(
                operator=operator,
                requester_runs=requester_runs,
                descriptor=descriptor,
                connector_id=connector_id,
                target=target,
                params=params,
                preview_hash=preview_hash,
            )
            if rights_refusal is not None:
                policy_decision_var.set(PermissionVerdict.DENY.value)
                duration_ms = _elapsed_ms(started)
                # A refusal of the saved step names the step; the parent's row must commit.
                step_op_id = rights_refusal.step_op_id
                return await _audit_denied_and_return(
                    result_denied(
                        step_op_id or op_id,
                        rights_refusal.text,
                        duration_ms,
                        reason_code=rights_refusal.code,
                    ),
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params=params,
                    params_hash=params_hash,
                    duration_ms=duration_ms,
                    require_audit=step_op_id is not None,
                )
            # #6298, #6314: an agent's grants may have changed while the
            # call waited. Check its steps again before the first one runs,
            # also when a person runs the call from an approvals surface,
            # so the resumed call does not stop half-way. The approval
            # request then ends as a failed run with this reason.
            step_refusal = await approved_step_refusal(
                operator=operator,
                descriptor=descriptor,
                connector_id=connector_id,
                target=target,
            )
            if step_refusal is not None:
                policy_decision_var.set(PermissionVerdict.DENY.value)
                duration_ms = _elapsed_ms(started)
                return await _audit_denied_and_return(
                    result_denied(op_id, step_refusal, duration_ms),
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params=params,
                    params_hash=params_hash,
                    duration_ms=duration_ms,
                )
            if descriptor.source_kind == "ingested" and op_class == "credential_mint":
                denied = result_denied(
                    op_id,
                    (
                        "Imported operations that create credentials cannot run until a typed "
                        "connector or Vault sink stores the new credential. Nothing was sent to "
                        "the target."
                    ),
                    _elapsed_ms(started),
                    reason_code=INGESTED_CREDENTIAL_MINT_REFUSED,
                )
                return await _refuse_reveal(
                    denied,
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params_hash=params_hash,
                )

        # --- Step 5: connector resolution ---------------------------------
        connector_instance: Connector | None
        resolution_error: ResolutionLabel | None
        exception_message: str | None
        if pre_resolved_connector_class is None:
            (
                connector_instance,
                resolution_error,
                exception_message,
            ) = await _resolve_connector_instance(descriptor, target)
        elif descriptor.source_kind == "ingested" and (
            refusal := _ingested_refusal_of(pre_resolved_connector_class, descriptor, target)
        ):
            connector_instance = None
            resolution_error, exception_message = refusal
        else:
            connector_instance, resolution_error, exception_message = (
                get_or_create_connector_instance(pre_resolved_connector_class),
                None,
                None,
            )
        if resolution_error == "target_required":
            # G0.20-T6 (#1506): a connector-bound (self-first) typed/composite
            # handler invoked with ``target=None``. Clean usage error before
            # the handler proceeds unbound and trips ``dispatch_typed``'s loud
            # self-guard RuntimeError (preserved for genuine instance-cache
            # faults, which only arise when a target *was* supplied).
            return result_target_required(op_id, _elapsed_ms(started))
        if resolution_error in INGESTED_REFUSALS:
            # Also an approved call: nothing reaches the vendor.
            duration_ms = _elapsed_ms(started)
            return await _audit_denied_and_return(
                result_ingested_refusal(
                    resolution_error, op_id, exception_message or "", duration_ms
                ),
                operator=operator,
                descriptor=descriptor,
                target=target,
                params=params,
                params_hash=params_hash,
                duration_ms=duration_ms,
            )
        if resolution_error == "no_connector":
            # #2701: the resolver miss is on the TARGET's product/version,
            # not the ``connector_id`` the caller passed. That connector_id
            # already resolved a valid descriptor at Step 2 (else
            # ``result_unknown_op`` fired), so echoing its parsed
            # ``(product, version)`` here names the wrong input and reads as
            # "your connector_id is wrong" -- the exact misattribution that
            # sent the reporter chasing connector ids. Name the target's
            # registered product and the version the resolver actually read
            # (which may be ``None``). Fall back to the connector_id pair
            # only when there is no target product to name (e.g. an ingested
            # op dispatched with ``target=None``).
            target_product = getattr(target, "product", None)
            if isinstance(target_product, str) and target_product:
                miss_product = target_product
                miss_version: str | None = resolve_target_version(target)
            else:
                miss_product = product
                miss_version = version
            return result_no_connector(
                op_id,
                miss_product,
                miss_version,
                _elapsed_ms(started),
                exception_message=exception_message,
                hint=stale_openbao_probe_hint(target),
            )
        if resolution_error == "ambiguous_connector":
            # The exception's message is the single most diagnostic string
            # the resolver computes (candidate list + remediation step);
            # surface it verbatim under ``extras["exception_message"]``.
            # ``exception_message`` is guaranteed non-None for this label
            # by ``resolve_connector_or_label``'s contract — the empty
            # string fallback is a defensive type-check guard, never hit.
            return result_ambiguous_connector(
                op_id,
                product,
                version,
                exception_message or "",
                _elapsed_ms(started),
            )

        # #3879: a target changed on another server (or by this one, before
        # this process saw it) must not be served with the login kept for its
        # old values. One dict lookup per dispatch; a drop only on a change,
        # and also the first time this process sees the target.
        if target is not None:
            await forget_target_if_changed(target)

        # An approved change waited for a person, so its kept login may have
        # ended. It starts with a fresh login, for every connector kind. A
        # child step of an approved multi-step operation is not dispatched
        # with ``_approved``, so the login is dropped once for the whole run.
        if _approved and target is not None:
            await drop_login_before_approved_change(descriptor, connector_instance, target)

        # Re-verify the live target row right before handing off to the handler
        # so an edit or deletion between Step 4 (decision) and Step 6 cannot
        # run the handler against a target the caller may no longer use.
        if target is not None:
            gone_res: OperationResult | None = None
            try:
                freshness = await check_target_unchanged_before_handler(operator, target)
                if freshness == "gone" and declared_target_param(op_id) is not None:
                    gone_res = await gone_answer(operator, op_id, params)
            except Exception:
                _log.exception(
                    "target_freshness_check_failed",
                    op_id=op_id,
                    target_id=str(getattr(target, "id", "")),
                )
                duration_ms = _elapsed_ms(started)
                check_failed = OperationResult(
                    status="error",
                    op_id=op_id,
                    error="Could not verify the target before running the call. Run it again.",
                    duration_ms=duration_ms,
                    extras={"error_code": "target_freshness_check_failed"},
                )
                return await _audit_error_and_return(
                    check_failed,
                    audit_id=uuid.uuid4(),
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params=params,
                    params_hash=params_hash,
                    duration_ms=duration_ms,
                )
            if freshness is not None:
                duration_ms = _elapsed_ms(started)
                if gone_res is not None:
                    return await _audit_error_and_return(
                        gone_res.model_copy(update={"duration_ms": duration_ms}),
                        audit_id=uuid.uuid4(),
                        operator=operator,
                        descriptor=descriptor,
                        target=None,
                        params=params,
                        params_hash=params_hash,
                        duration_ms=duration_ms,
                    )
                policy_decision_var.set(PermissionVerdict.DENY.value)
                return await _audit_denied_and_return(
                    result_denied(
                        op_id,
                        TARGET_CHANGED_MESSAGE,
                        duration_ms,
                        reason_code=TARGET_CHANGED_CODE,
                    ),
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params=params,
                    params_hash=params_hash,
                    duration_ms=duration_ms,
                )

        # --- Steps 6/7/8/9: branch + reduce + audit + broadcast -----------
        return await _execute_and_audit(
            op_id=op_id,
            connector_id=connector_id,
            descriptor=descriptor,
            connector_instance=connector_instance,
            operator=operator,
            target=target,
            params=params,
            params_hash=params_hash,
            started=started,
            # The audit row stores fingerprints in place of the hidden values
            # either way.
            secret_view=_secret_view(
                operator,
                reveal_secret=reveal_secret,
                console_value_page=console_value_page,
                op_class=op_class,
            ),
        )
    except PrincipalBlockUnavailableError as unreadable:
        # The block list cannot be read in a check of this call: the policy gate
        # (the cover of a run approval reads the list with no copy), the
        # step checks, or the checks of an approved run. The call does not
        # run. A step notes the refusal, so its multi-step operation stops
        # with it. A check inside the run answers in the run
        # (:func:`_audit_blocked_step_and_return`).
        if composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL:
            mark_step_refused(unreadable)
        refused = refusal_for_blocked_step(
            op_id,
            unreadable,
            # After an approval: what the run that waited had sent.
            earlier_sent=earlier_run_sent_a_request(op_id),
        )
        return await _audit_error_and_return(
            refused,
            audit_id=uuid.uuid4(),
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=refused.duration_ms,
        )
    finally:
        policy_decision_var.reset(_verdict_token)
        reveal_secret_var.reset(_reveal_token)
        if _approved_run_token is not None:
            approved_run_var.reset(_approved_run_token)
        restore_audit_extras(_audit_extras)
        # #3500: release the concurrency slot (no-op when none was taken --
        # the disabled / non-top-level / approved paths). Best-effort: a
        # release hiccup must not turn a decided result into an exception,
        # and the slot's safety TTL is the backstop if the DECR never lands.
        try:
            await release_dispatch_slot(_dispatch_slot_key)
        except Exception:
            import structlog as _structlog

            _structlog.get_logger(__name__).exception(
                "dispatch_slot_release_failed",
                op_id=op_id,
                operator_sub=operator.sub,
            )
