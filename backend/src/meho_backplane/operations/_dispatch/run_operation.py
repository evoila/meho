# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
# code-quality-allow: file-size — one 550-line error map, moved as it was from the dispatcher.

"""Phase 5 of a dispatch: run the operation, clean and shorten the answer, write the row.

An error of the handler becomes a structured error result here; nothing is
raised to the caller.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

import httpx
import hvac.exceptions
from kubernetes_asyncio.client.exceptions import ApiException

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.auth.principal_block_agents import acting_agent_name
from meho_backplane.auth.principal_block_run import tracking_run
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors._shared.vault_creds import (
    SecretRefReadError,
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
    TargetSecretUnconfiguredError,
)
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.base import (
    Connector,
    ConnectorInvalidParamsError,
    ConnectorPathNotAllowedError,
    ConnectorResourceNotFoundError,
    shim_kind,
)
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict
from meho_backplane.flight_recorder import attach_agent_trace_handle
from meho_backplane.flight_recorder import capture as flight_recorder_capture
from meho_backplane.operations._audit import policy_decision_var
from meho_backplane.operations._composite_steps import track_composite_steps
from meho_backplane.operations._dispatch.audit_rows import (
    _audit_blocked_step_and_return,
    _audit_denied_and_return,
    _audit_error_and_return,
    _audit_returned_result,
    _elapsed_ms,
    _hide_secret_ref,
)
from meho_backplane.operations._dispatch.http_errors import (
    _connect_error_result,
    _evict_connector_credentials,
)
from meho_backplane.operations._dispatch.redact_answer import (
    SecretView,
    _apply_redaction_middleware,
    _protect_secret_values,
)
from meho_backplane.operations._dispatch.reduce_answer import (
    _reduce_and_audit_composite_error,
    _reduce_and_audit_success,
)
from meho_backplane.operations._dispatch.run_handler import (
    _run_source_kind_branch,
    _ScrubbedBranchPayload,
)
from meho_backplane.operations._dispatch.session_retry import _handle_http_status_error
from meho_backplane.operations._dispatch.terminal_error import _composite_terminal_error_code
from meho_backplane.operations._errors import (
    K8S_CLASSIFIED_HTTP_STATUSES,
    is_probe_pool_busy,
    is_probe_refused,
    note_failed_call,
    result_connector_auth_failed,
    result_connector_error,
    result_connector_k8s_http_error,
    result_connector_not_found,
    result_connector_path_not_allowed,
    result_connector_probe_refused,
    result_connector_timeout,
    result_connector_unsupported,
    result_connector_vault_forbidden,
    result_connector_vault_write_forbidden,
    result_denied,
    result_handler_invalid_params,
    result_handler_unreachable,
    result_probe_pool_busy,
    result_vault_credentials_read_error,
)
from meho_backplane.operations._errors_target_secret import (
    result_target_no_login,
    result_target_secret_not_found,
)
from meho_backplane.operations._target_freshness import (
    TARGET_CHANGED_CODE,
    TARGET_CHANGED_MESSAGE,
    TargetChangedDuringCallError,
)
from meho_backplane.operations.composite import COMPOSITE_DEPTH_TOP_LEVEL, composite_depth_var
from meho_backplane.operations.op_class_of import descriptor_op_class
from meho_backplane.operations.reducer import handle_owner_sub_var
from meho_backplane.operations.target_param import DeclaredTargetGoneError
from meho_backplane.operations.uncertain_outcome import (
    changes_target,
    connection_lost_after_send,
    with_uncertain_outcome,
)
from meho_backplane.redaction.call_secrets import call_secrets_scope
from meho_backplane.redaction.target_secrets import use_kept_login_secrets
from meho_backplane.settings import get_settings


async def _execute_and_audit(
    *,
    op_id: str,
    connector_id: str,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    started: float,
    secret_view: SecretView = "hidden",
) -> OperationResult:
    """Run the source_kind branch, redact, reduce, audit, broadcast, return.

    Wraps the dispatch's success path (steps 6-9) so the main
    :func:`dispatch` body stays a flat sequence of phase calls.
    Failures inside the branch land as ``handler_unreachable`` /
    ``connector_error`` :class:`OperationResult` shapes; the audit row
    still gets written before the return so the operator-visible record
    is consistent with the dispatcher's reply.

    G11.4-T2 (#1071) inserts the connector-boundary redaction
    middleware between the handler's raw return and the JSONFlux
    reducer: the raw payload is captured, the redaction engine
    rewrites secret-shaped string leaves, and the redacted view is
    what the reducer (and therefore the caller / LLM) sees. The
    audit row records both the raw payload (verbatim) and the
    engine's manifest so an auditor can reconstruct the
    pre-redaction view and a CI gate (#1073) can prove the
    redactor stays deterministic across policy revisions.
    """
    audit_id = uuid.uuid4()
    # Flight-recorder capture seam (#3214). Opened once at the root dispatch
    # (F1 should_capture, fail-open) and joined by nested composite children so
    # every sub-step span lands under the one parent trace. Best-effort (F7):
    # begin/end never raise, and the trace is persisted in the ``finally`` after
    # the audit row has committed, so a recorder failure can never fail, block,
    # or materially slow the dispatch.
    with call_secrets_scope(params):
        capture_handle = await flight_recorder_capture.begin_dispatch_capture(
            audit_id=audit_id,
            operator=operator,
            target=target,
            descriptor=descriptor,
            connector_id=connector_id,
            # An approved call runs under the approver, but the trace belongs to
            # the requester, the same owner as its result handle.
            owner_sub=handle_owner_sub_var.get(),
            params=params,
        )
        try:
            # A multi-step run keeps a log of its steps, so its error result is
            # stored as uncertain when a step ended uncertain (_composite_steps).
            with (
                track_composite_steps(audit_id, enabled=descriptor.source_kind == "composite"),
                # What this operation sent, and the step the block list refused.
                tracking_run(
                    is_step=composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL,
                    login=(operator.sub, operator.tenant_id),
                    op_id=op_id,
                    agent_name=acting_agent_name(operator),
                ),
            ):
                use_kept_login_secrets(target)
                result = await _execute_and_audit_inner(
                    op_id=op_id,
                    connector_id=connector_id,
                    descriptor=descriptor,
                    connector_instance=connector_instance,
                    operator=operator,
                    target=target,
                    params=params,
                    params_hash=params_hash,
                    audit_id=audit_id,
                    started=started,
                    secret_view=secret_view,
                )
        finally:
            # Persists the trace via record_trace on the recorder's best-effort
            # path (owning root only); never raises (F7). Inside the call's list
            # of secrets, so the target's login secret is removed from the trace.
            await flight_recorder_capture.end_dispatch_capture(capture_handle)
    # Agent read-surface live trigger (#3216, F5). Only the owning ROOT dispatch
    # (whose OperationResult the agent sees) surfaces a trace handle; nested
    # composite children never persist their own trace, so they never attach.
    # ``attach_agent_trace_handle`` is best-effort (F7): it mints the handle
    # behind the per-tenant gate + redaction-uncertainty degrade and returns the
    # unmodified ``result`` on every no-handle / failure path, so the trigger can
    # never fail, block, or alter the dispatch. Runs after the audit commit.
    if capture_handle.owns and capture_handle.scope is not None:
        result = await attach_agent_trace_handle(
            result,
            operator=operator,
            audit_id=capture_handle.scope.audit_id,
        )
    return result


async def _execute_and_audit_inner(
    *,
    op_id: str,
    connector_id: str,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    started: float,
    secret_view: SecretView = "hidden",
) -> OperationResult:
    """The redact -> reduce -> audit success/error body of :func:`_execute_and_audit`.

    Extracted so :func:`_execute_and_audit` stays a thin wrapper that owns only
    the flight-recorder capture scope (open before the branch runs, persist in
    ``finally`` after the audit commits). ``audit_id`` is minted by the caller
    so the trace and the audit row share one id.
    """
    branch_result = await _run_branch_with_error_handling(
        op_id=op_id,
        descriptor=descriptor,
        connector_instance=connector_instance,
        operator=operator,
        target=target,
        params=params,
        params_hash=params_hash,
        audit_id=audit_id,
        started=started,
    )
    if isinstance(branch_result, OperationResult):
        return branch_result
    pre_scrub_terminal_error_code: str | None = None
    if isinstance(branch_result, _ScrubbedBranchPayload):
        raw = branch_result.payload
        pre_scrub_terminal_error_code = branch_result.terminal_error_code
    else:
        raw = branch_result

    # Step 7a -- connector-boundary redaction (G11.4-T2 #1071). The raw
    # payload is captured for the audit row before the engine runs;
    # the engine's redacted output is what flows into the JSONFlux
    # reducer and ultimately back to the caller. Errors inside the
    # middleware surface as ``connector_error`` so the dispatcher's
    # never-raises contract is preserved -- a redactor failure must
    # not leak raw payloads through a 500 with no audit record.
    redaction = _apply_redaction_middleware(
        raw=raw,
        connector_id=connector_id,
        operator=operator,
        op_id=op_id,
        op_class=descriptor_op_class(descriptor),
    )
    if isinstance(redaction, OperationResult):
        return await _audit_error_and_return(
            redaction,
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=_elapsed_ms(started),
        )
    # Step 7b -- composite terminal-error envelope (#3809). A composite handler
    # signals a load-bearing failure by RETURNING an envelope with an
    # ``error``-severity issue rather than raising; without this arm the
    # dispatcher would record it as ``result_status='ok'`` / 200 below. Re-route
    # it through the error-audit path so the failure is first-class: the durable
    # DISPATCH row reads ``error``, the caller (and a parked-then-approved run's
    # decision result + step events) sees ``status='error'`` + ``error_code``,
    # and the redacted envelope's upstream detail is preserved on both surfaces.
    #
    # The envelope goes through the reducer like a success payload, so a large
    # per-item list (``vm.power.bulk`` over hundreds of VMs) comes back as a
    # result handle, not inline (postulate 6). ``status`` / ``summary`` /
    # ``issues`` always stay inline so the caller can see why it failed.
    terminal_error_code = pre_scrub_terminal_error_code or _composite_terminal_error_code(
        descriptor, redaction.redacted
    )
    if terminal_error_code is not None:
        return await _reduce_and_audit_composite_error(
            op_id=op_id,
            descriptor=descriptor,
            operator=operator,
            target=target,
            params=params,
            params_hash=params_hash,
            audit_id=audit_id,
            redaction=redaction,
            started=started,
            error_code=terminal_error_code,
            secret_view=secret_view,
        )

    redaction = await _protect_secret_values(redaction, op_id=op_id, secret_view=secret_view)
    op_result = await _reduce_and_audit_success(
        op_id=op_id,
        descriptor=descriptor,
        operator=operator,
        target=target,
        params=params,
        params_hash=params_hash,
        audit_id=audit_id,
        redaction=redaction,
        started=started,
    )
    await _maybe_harvest_topology_read(
        op_result=op_result,
        secret_view=secret_view,
        target=target,
        descriptor=descriptor,
        operator=operator,
        op_id=op_id,
        payload=redaction.redacted,
        audit_id=audit_id,
    )
    return op_result


async def _maybe_harvest_topology_read(
    *,
    op_result: OperationResult,
    secret_view: SecretView,
    target: Any,
    descriptor: EndpointDescriptor,
    operator: Operator,
    op_id: str,
    payload: Any,
    audit_id: uuid.UUID,
) -> None:
    """Passively harvest a safe, non-credential, non-revealed read into topology."""
    if (
        op_result.status != "ok"
        or secret_view != "hidden"
        or target is None
        or descriptor.safety_level != "safe"
        or descriptor.effect == "change"
        or not get_settings().topology_estate_graph
    ):
        return
    from meho_backplane.op_classes import CREDENTIAL_OP_CLASSES
    from meho_backplane.topology.observe import harvest_read_operation

    if descriptor_op_class(descriptor) in CREDENTIAL_OP_CLASSES:
        return
    await harvest_read_operation(
        operator=operator,
        target=target,
        op_id=op_id,
        payload=payload,
        audit_id=audit_id,
    )


async def _run_branch_with_error_handling(
    *,
    op_id: str,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    started: float,
) -> Any | OperationResult:
    """Invoke the source_kind branch; convert handler errors to OperationResults.

    Extracted from :func:`_execute_and_audit` so the success-path code
    is the linear "redact → reduce → audit → return" sequence. The
    handler's :exc:`ImportError` / :exc:`TypeError` map to
    ``handler_unreachable`` (the importlib walk failed or resolved a
    non-callable); every other exception maps to ``connector_error``.
    Both paths write the audit row before returning so the operator-
    visible record is consistent with the structured failure.

    G0.23-T1 (#1627) adds the symmetric ``connector_unsupported``
    catch for :exc:`NotImplementedError` -- the deliberate "this
    connector doesn't do that" signal (unsupported
    ``target.auth_model``; unreplaced ingest auto-shim) whose
    already-descriptive message used to flatten into the same opaque
    ``connector_error`` envelope.

    G0.24-T4 (#1649) adds ``connector_http_403`` / ``connector_http_422``
    catches for an upstream ``403`` / ``422`` :exc:`httpx.HTTPStatusError`
    -- a refused call (a missing permission, or a wrong password or
    locked account on vendors that answer that with 403) and an
    invalid-payload rejection
    (the upstream parsed the request but rejected its content), whose
    useful upstream body + GitHub permission headers / ``errors[]``
    validation array used to flatten into the same opaque
    ``connector_error``. Scoped to ``403`` + ``422``; every other status
    falls through to the auth-class check below or ``connector_error``.

    T5 (#1804) adds a ``connector_auth_failed`` catch in the same
    ``httpx.HTTPStatusError`` arm for an auth-class status (``401``, plus
    vRLI's ``440``); G0.29-T2 (#2067) then makes that status *recoverable*
    at the dispatch path itself (the delegation lives in
    :func:`_handle_http_status_error`): a session-stateful connector that
    advertises a duck-typed ``invalidate_session(target, *, rejected)`` hook has its
    cached token evicted and the op re-dispatched once, so an expired vCenter
    (401) / vRLI (440) session re-logs-in and recovers without a backplane
    restart. Only when the re-login *also* fails does the missing/invalid/
    expired-credential or misconfigured-``auth_model`` cause surface as
    ``connector_auth_failed`` (the shape that made the #1798 vRLI dispatch --
    ``connector_error (440)`` -- unactionable). Scoped to the auth-class set;
    every other status (404, 429, 5xx) still falls through to
    ``connector_error``.

    Initiative #1774 T3 (#1782) adds a ``connector_tls_verify_failed``
    catch for an :exc:`httpx.ConnectError` whose ``__cause__`` is an
    :exc:`ssl.SSLCertVerificationError` (with a ``CERTIFICATE_VERIFY_FAILED``
    substring fallback) -- the self-signed / internal-CA appliance case,
    whose actionable SSL cause used to vanish into the opaque
    ``connector_error: ConnectError``. Narrowed to TLS-verify failures;
    every other ``ConnectError`` (DNS, connection-refused, timeout) falls
    through to ``connector_error`` unchanged.

    #2091 adds a ``connector_vault_forbidden`` catch for
    :exc:`hvac.exceptions.Forbidden` -- Vault answering ``permission
    denied`` during dispatch, whose load-bearing case is credential
    resolution reading a ``target.secret_ref`` outside the readable
    per-tenant subtree (#1723). The bare ``connector_error: Forbidden``
    flatten read exactly like a missing Vault grant and invited the
    wrong fix (widening the deploy-owned Vault policy); the structured
    shape names the ref, the ``tenants/<tenant_id>/<name>`` convention,
    and the stage-the-credential remediation instead.
    """
    try:
        raw = await _run_source_kind_branch(
            descriptor=descriptor,
            connector_instance=connector_instance,
            operator=operator,
            target=target,
            params=params,
            audit_id=audit_id,
        )
    except PrincipalBlockedStepError as blocked_exc:
        # A step or a request was not sent: a login of the step is blocked,
        # or the list cannot be read.
        return await _audit_blocked_step_and_return(
            blocked_exc,
            op_id=op_id,
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            started=started,
        )
    except (ImportError, TypeError) as exc:
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_handler_unreachable(op_id, descriptor.handler_ref or "", exc, duration_ms),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except NotImplementedError as nie_exc:
        # G0.23-T1 (#1627): a connector raising NotImplementedError is a
        # deliberate "I don't do this" -- VmwareRestConnector.auth_headers
        # on an unsupported target.auth_model, the ingest auto-shim's
        # auth_headers/execute, a vendor connector's unwired session
        # mode. The raise sites already carry actionable messages;
        # flattening them into the generic ``connector_error`` below
        # buried the diagnostic in extras.exception_message (the RDC
        # cycle-8 dead end). NotImplementedError subclasses RuntimeError,
        # not ImportError/TypeError, so this catch is disjoint from the
        # handler_unreachable branch above; it sits ahead of the generic
        # ``except Exception`` so the structured shape wins.
        #
        # The import is call-time on purpose: the dispatcher is imported
        # everywhere, while ``operations.ingest`` drags the whole
        # ingest-pipeline package (anthropic client, api schemas) in via
        # its __init__. Deferring to the error path keeps dispatcher
        # import light; in production the package is already loaded by
        # the REST routes, so this is a dict lookup.
        from meho_backplane.operations.ingest.connector_registration import (
            sibling_handrolled_impl_id,
        )

        # G0.28-T1 (#1967): only a *bare* auto-shim (GenericRestConnector,
        # shim_kind == "bare") is the "unreplaced auto-shim" dead end. A
        # profiled connector (shim_kind == "profiled") that raises
        # NotImplementedError is a dispatchable connector whose profile
        # wiring is incomplete, not a dead shim — it gets the generic
        # unsupported_feature cause.
        is_auto_shim = connector_instance is not None and shim_kind(connector_instance) == "bare"
        cause: Literal["unsupported_feature", "unreplaced_auto_shim"] = (
            "unreplaced_auto_shim" if is_auto_shim else "unsupported_feature"
        )
        # G0.25-T2 (#1753): when a stray auto-shim is what dispatch
        # landed on, check whether a hand-rolled class for the same
        # (product, version) already ships under a different impl_id.
        # If so, the remediation is "re-ingest under that sibling," not
        # "write a subclass" -- one exists. The shim carries its own
        # (product, version, impl_id) as class attrs; exclude its own
        # impl_id so it cannot name itself.
        sibling_impl_id: str | None = None
        if is_auto_shim and connector_instance is not None:
            sibling_impl_id = sibling_handrolled_impl_id(
                product=connector_instance.product,
                version=connector_instance.version,
                exclude_impl_id=connector_instance.impl_id,
            )
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_connector_unsupported(
                op_id,
                nie_exc,
                cause=cause,
                connector_class=(
                    type(connector_instance).__name__ if connector_instance is not None else None
                ),
                duration_ms=duration_ms,
                sibling_impl_id=sibling_impl_id,
            ),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except httpx.HTTPStatusError as http_exc:
        return await _handle_http_status_error(
            http_exc=http_exc,
            op_id=op_id,
            descriptor=descriptor,
            connector_instance=connector_instance,
            operator=operator,
            target=target,
            params=params,
            params_hash=params_hash,
            audit_id=audit_id,
            started=started,
        )
    except ApiException as k8s_exc:
        duration_ms = _elapsed_ms(started)
        note_failed_call(k8s_exc)
        k8s_status = k8s_exc.status if isinstance(k8s_exc.status, int) else 0
        k8s_result = (
            result_connector_k8s_http_error(op_id, k8s_exc, duration_ms)
            if k8s_status in K8S_CLASSIFIED_HTTP_STATUSES
            else result_connector_error(op_id, k8s_exc, duration_ms)
        )
        return await _audit_error_and_return(
            k8s_result,
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except httpx.ConnectError as conn_exc:
        # #1782: a TLS-verify failure gets ``connector_tls_verify_failed``
        # (see :func:`_connect_error_result`); this arm sits ahead of the
        # generic ``except Exception`` so the structured shape wins.
        duration_ms = _elapsed_ms(started)
        conn_result = await _connect_error_result(
            op_id, conn_exc, connector_instance, target, duration_ms
        )
        return await _audit_error_and_return(
            conn_result,
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except httpx.TimeoutException as timeout_exc:
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_connector_timeout(
                op_id,
                timeout_exc,
                duration_ms,
                changes_target=changes_target(descriptor.safety_level),
            ),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except httpx.TransportError as transport_exc:
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_connector_timeout(
                op_id,
                transport_exc,
                duration_ms,
                changes_target=changes_target(descriptor.safety_level),
            ),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except hvac.exceptions.Forbidden as vault_exc:
        # #2091: Vault answering "permission denied" during dispatch is a
        # classifiable authorization failure, not an unforeseen crash. The
        # builder picks the answer: the target's own ref (the loader's
        # ``TargetSecretForbiddenError``), another path, or no target. The
        # arm sits ahead of the generic ``except Exception`` so the
        # structured shape wins; ``hvac.exceptions.Forbidden`` is disjoint
        # from every earlier arm's exception types. Login-phase denials never
        # reach this arm: ``vault_client_for_operator`` wraps them into the
        # ``VaultClientError`` family before the handler sees them.
        duration_ms = _elapsed_ms(started)
        # #2331: a typed KV-v2 *write* (``vault.kv.put`` / ``patch`` /
        # ``delete``) that Vault denies is the post-approval write-identity
        # gap, not a credential-resolution read. The read-oriented
        # ``connector_vault_forbidden`` below would mis-describe it (it talks
        # about a target's ``secret_ref`` outside the readable subtree, which
        # does not apply to a write against the operator's own templated
        # write path). Emit the write-specific structured cause naming the
        # data path + acting identity + the §6.1 write stanza instead. The
        # park-time preflight (#1514) already warns on this at approval time;
        # this is the post-approval terminal error when the warning went
        # unheeded (or the reviewer's token lacked the grant the dispatcher's
        # did).
        from meho_backplane.connectors.vault.ops import (
            VAULT_KV_WRITE_CAPABILITIES,
            vault_kv_write_target_path,
        )
        from meho_backplane.connectors.vault.target_auth import resolve_vault_target_auth

        if op_id in VAULT_KV_WRITE_CAPABILITIES:
            try:
                write_path = vault_kv_write_target_path(op_id, params)
            except (KeyError, ValueError):
                # ``path`` normalises to nothing (validate_params guarantees
                # presence, but stay defensive inside the never-raises arm) —
                # omit the path rather than fault.
                write_path = None
            vault_result = result_connector_vault_write_forbidden(
                op_id,
                vault_exc,
                duration_ms,
                write_path=write_path,
                identity_hint=operator.sub,
                # #3716: name the acting target + role so the remediation can
                # point at a retarget before a policy edit.
                target_name=getattr(target, "name", None),
                vault_role=resolve_vault_target_auth(target).role,
                hide_secret_ref=_hide_secret_ref(operator),
            )
        else:
            expected_secret_ref: str | None = None
            # A refused read of a target's own ref names its target: the
            # ``targets.probe`` op reads a target that is not the dispatch target.
            target_name = (
                vault_exc.target_name
                if isinstance(vault_exc, TargetSecretForbiddenError)
                else getattr(target, "name", None)
            )
            if target_name:
                # Call-time import on purpose (the ingest-arm precedent above):
                # ``tenant_paths`` drags the vault ops module in via its
                # imports, and the dispatcher must stay import-light.
                from meho_backplane.connectors.vault.tenant_paths import tenant_secret_ref

                try:
                    expected_secret_ref = tenant_secret_ref(operator.tenant_id, target_name)
                except ValueError:
                    # Whitespace/slash-only target identity — no derivable
                    # leaf; the builder falls back to the convention template.
                    expected_secret_ref = None
            vault_result = result_connector_vault_forbidden(
                op_id,
                vault_exc,
                target,
                duration_ms,
                expected_secret_ref=expected_secret_ref,
                check_runner=bool(operator.check_runner_dispatch),
                tenant_id=operator.tenant_id,
                hide_secret_ref=_hide_secret_ref(operator),
            )
        return await _audit_error_and_return(
            vault_result,
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except ConnectorAuthError as auth_exc:
        # #2329: a session *establish* rejected the credential (401/403 at the
        # login POST, family-wide across the VCF connectors). Before #2329
        # every establish site wrapped this into a bare ``RuntimeError`` that
        # fell through to the generic ``connector_error`` arm below, burying
        # the auth cause in ``extras.exception_message`` -- exactly the opaque
        # shape #2091 established the structured convention to prevent. Route
        # it to the same ``connector_auth_failed`` builder the mid-session
        # recovery path (#2067) reaches from the ``HTTPStatusError`` arm, so
        # the code is emitted consistently regardless of *when* auth died.
        # ``ConnectorAuthError`` subclasses ``SessionLoginError`` (a
        # ``RuntimeError``), so this arm MUST sit ahead of the generic
        # ``except Exception`` to win.
        #
        # #2396: evict any credentials the connector cached before the rejected
        # login so the operator's restage takes effect on the next dispatch
        # without a backplane restart (duck-typed; no-op for connectors with no
        # credential cache).
        await _evict_connector_credentials(connector_instance, target)
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_connector_auth_failed(
                op_id,
                auth_exc,
                target,
                duration_ms,
                changes_target=changes_target(descriptor.safety_level),
                hide_secret_ref=_hide_secret_ref(operator),
            ),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except SecretRefReadError as ref_exc:
        # #3864: a secret named in the op params (a password ref) could not be
        # read. The write did not run; say so with its own code.
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_vault_credentials_read_error(
                op_id,
                ref_exc,
                duration_ms,
                hide_secret_ref=_hide_secret_ref(operator),
            ),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except TargetSecretUnconfiguredError as no_login_exc:
        # Target has no secret_ref configured; MEHO did not call the secret store.
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_target_no_login(
                op_id,
                no_login_exc,
                duration_ms=duration_ms,
                hide_secret_ref=_hide_secret_ref(operator),
            ),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except TargetSecretNotFoundError as missing_exc:
        # Vault has no secret at the target's own secret_ref. Name the target,
        # the ref and the fix, never the hvac text.
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_target_secret_not_found(
                op_id,
                missing_exc,
                tenant_id=operator.tenant_id,
                duration_ms=duration_ms,
                hide_secret_ref=_hide_secret_ref(operator),
            ),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except TargetChangedDuringCallError:
        policy_decision_var.set(PermissionVerdict.DENY.value)
        duration_ms = _elapsed_ms(started)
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
    except DeclaredTargetGoneError as gone:
        # #8039: the target the params name went away, or out of the view,
        # while the handler ran. The answer is the one of a new call, and
        # the row names no target, as for a call whose target is not there.
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            gone.answer.model_copy(update={"duration_ms": duration_ms}),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=None,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except ConnectorInvalidParamsError as input_exc:
        # The handler found that the input does not fit before it sent
        # anything: the same error code as a call the params check refuses.
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_handler_invalid_params(op_id, input_exc, duration_ms),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except ConnectorResourceNotFoundError as not_found_exc:
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_connector_not_found(op_id, not_found_exc, duration_ms),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except Exception as exc:
        # #2784: a ``net.*`` probe the allowlist refused never opened a
        # socket, so it produced no observation -- the same "blocked from
        # observing" category as the #2091 Vault denial, and the opposite of
        # the return-failures contract's "a failed probe is the product".
        # ``ProbeNotAllowedError`` subclasses ``ValueError``, which no earlier
        # arm catches, so it is narrowed out of the generic arm here rather
        # than in a dedicated ``except``: the exception type is only
        # resolvable through a deferred import (``is_probe_refused``), because
        # importing ``connectors.net`` at module scope would close a cycle
        # back through ``operations/__init__``. A probe refused because its
        # tenant's share of the probe pool was in use is narrowed the same way.
        #
        # A change whose call timed out or lost its connection on a client
        # library that is not httpx (an SSH command under ``wait_for``, the
        # Kubernetes client, a database driver) may have reached the target.
        # It is stored as uncertain, like the httpx arms above do.
        duration_ms = _elapsed_ms(started)
        if isinstance(exc, ConnectorPathNotAllowedError):
            exc_result = result_connector_path_not_allowed(op_id, exc, duration_ms)
        elif is_probe_refused(exc):
            exc_result = result_connector_probe_refused(op_id, exc, duration_ms)
        elif is_probe_pool_busy(exc):
            exc_result = result_probe_pool_busy(op_id, exc, duration_ms)
        elif changes_target(descriptor.safety_level) and connection_lost_after_send(exc):
            exc_result = with_uncertain_outcome(result_connector_error(op_id, exc, duration_ms))
        else:
            exc_result = result_connector_error(op_id, exc, duration_ms)
        return await _audit_error_and_return(
            exc_result,
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    else:
        return await _audit_returned_result(
            raw,
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            started=started,
        )
