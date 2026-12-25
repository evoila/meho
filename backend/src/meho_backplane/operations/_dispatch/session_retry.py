# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
# code-quality-allow: file-size — three functions moved as they were from the dispatcher.

"""A connector call that ended with an HTTP error status.

When the login session had ended, the call is sent once more with a new login,
but only when that cannot run a change twice.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import structlog

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.connectors import OperationResult, ResultHandle
from meho_backplane.connectors._shared.login_mark import track_operation_send
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.adapters.http import change_sent_once_before
from meho_backplane.connectors.base import Connector
from meho_backplane.db.models import AuditEventClass, EndpointDescriptor
from meho_backplane.operations._audit import AuditCommitError, audit_safe
from meho_backplane.operations._dispatch.audit_rows import (
    _audit_blocked_step_and_return,
    _audit_error_and_return,
    _audit_returned_result,
    _elapsed_ms,
    _hide_secret_ref,
)
from meho_backplane.operations._dispatch.http_errors import (
    _change_may_have_run,
    _classify_and_attach_http_error,
    _connect_error_result,
    _evict_connector_credentials,
    _profile_expiry_statuses,
    _session_ended_not_resent,
    _uses_change_rule,
)
from meho_backplane.operations._dispatch.reduce_answer import _handle_metadata_for_audit
from meho_backplane.operations._dispatch.run_handler import _run_source_kind_branch
from meho_backplane.operations._errors import (
    is_auth_failed_status,
    is_redirect_on_change,
    note_failed_call,
    result_audit_commit_failed,
    result_connector_auth_failed,
    result_connector_error,
)
from meho_backplane.operations._session_expired_hook import (
    mark_session_relogin,
    may_resend_after_session_end,
    same_answer_after_signin_error,
    session_expired_by_hook,
    with_refused_signin_remediation,
)
from meho_backplane.operations._vendor_text import sends_secret
from meho_backplane.operations.uncertain_outcome import UNCERTAIN_OUTCOME

_log = structlog.get_logger(__name__)


async def _handle_http_status_error(
    *,
    http_exc: httpx.HTTPStatusError,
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
    """Convert a dispatch ``HTTPStatusError`` to a result, recovering session expiry.

    G0.24-T4 (#1649): an upstream 403 or 422 carries actionable detail the
    generic ``connector_error`` arm would bury in ``extras.exception_message``
    (consumer feedback), because the shared
    ``HttpConnector`` adapter does no error mapping. 403 -> insufficient
    permission (authenticated but lacking the op's scope); 422 -> invalid
    payload (the upstream parsed the request and rejected its content).

    G0.26-T5 (#1804) extended the same arm to auth-class statuses: a ``401``
    (and vRLI's ``440``) carries an actionable auth/session-failure cause the
    generic ``connector_error`` likewise buried (the #1798 vRLI dispatch the
    operator saw as opaque ``connector_error (440)``).

    G0.29-T2 (#2067) makes the auth-class status *recoverable* here, the seam
    both the typed session connectors (vCenter 401, vRLI 440, nsx) and a
    future ``ProfiledRestConnector`` traverse: this is the only place a
    generic-ingested dispatch acts on an auth failure. When the status is
    auth-class **and** the connector advertises a duck-typed
    ``invalidate_session(target, *, rejected)`` hook, evict the cached session token and
    re-dispatch the *same* ingested request exactly once. A re-login that
    succeeds returns the raw payload up to the caller's success path, which
    runs the redact -> reduce -> audit sequence -- so a recovered call writes
    exactly one *success* audit row and no spurious error row (the error audit
    is deferred until a failure is actually returned). A second auth failure
    (re-login also failed) falls through to ``connector_auth_failed`` -- the
    credential is missing/invalid/expired in Vault, or the ``auth_model`` is
    wrong. The hook is duck-typed (``getattr``) rather than an ``isinstance``
    ladder so it satisfies the typed connectors and a future profiled one
    without coupling; a connector with no session state (stateless / Basic)
    exposes no hook and is never retried.

    A ``401`` / ``440`` means the upstream refused *that* request before
    executing it. It does not mean the handler sent no change before it: a
    typed handler or a multi-step operation may have sent a write first. So
    the repeat is gated by :func:`may_resend_after_session_end`, the same
    rule as the "session ended" hook below: only a ``safe`` operation, or an
    ingested one that sent one request outside a run after an approval.
    Otherwise the session is dropped and the caller gets
    ``connector_auth_failed`` (:func:`_session_ended_not_resent`). The
    recovery is gated strictly on the auth-class set; a 5xx / timeout --
    which may have executed -- is never retried (it classifies straight to
    ``connector_error`` with no invalidation).

    The whole conversion stays inside the caller's ``try`` (this coroutine is
    awaited from the ``except httpx.HTTPStatusError`` arm) and the retry's
    second attempt is itself classified rather than re-raised, so the
    dispatcher's never-raises contract holds on every path. Scoped to
    403 + 422 + the auth-class set; every other status (404, 429, 5xx)
    flattens to the unchanged generic ``connector_error`` shape.

    A connector may also say that a 4xx status outside the auth-class set
    means "the session ended" (``is_session_expired(response)``, see
    :mod:`~meho_backplane.operations._session_expired_hook`). MEHO then drops
    the kept session. It repeats the call once
    (:func:`_retry_after_expired_session_answer`) only when a repeat cannot
    send a change twice; otherwise it returns ``connector_auth_failed`` and
    does not send the operation again (:func:`_session_ended_not_resent`).
    """
    status_code = http_exc.response.status_code
    is_auth_failure = is_auth_failed_status(
        status_code, _profile_expiry_statuses(connector_instance)
    )
    invalidate_session = getattr(connector_instance, "invalidate_session", None)
    # A connector package that does not name its logins keeps the resend
    # rule of a read for every request (``HttpConnector.uses_change_rule``).
    change_rule = _uses_change_rule(connector_instance)
    redirect_on_change = change_rule and is_redirect_on_change(http_exc)
    if (
        redirect_on_change
        and callable(invalidate_session)
        and (is_auth_failure or session_expired_by_hook(connector_instance, http_exc.response))
    ):
        # The login ended, so the kept session is dropped. The change is not
        # sent again; the redirect result below tells the caller what happened.
        await invalidate_session(target, rejected=http_exc.request)
        mark_session_relogin(status_code, resent=False)
    if (
        callable(invalidate_session)
        and not redirect_on_change
        and (is_auth_failure or session_expired_by_hook(connector_instance, http_exc.response))
    ):
        # One rule for both paths: repeat only when it cannot send a change twice.
        if not may_resend_after_session_end(
            descriptor,
            connector_instance,
            http_exc.request,
            after_redirect=change_rule and bool(http_exc.response.history),
        ):
            return await _session_ended_not_resent(
                invalidate_session=invalidate_session,
                rejected_exc=http_exc,
                descriptor=descriptor,
                operator=operator,
                target=target,
                params=params,
                params_hash=params_hash,
                audit_id=audit_id,
                op_id=op_id,
                started=started,
            )
        if is_auth_failure:
            return await _retry_after_session_invalidation(
                invalidate_session=invalidate_session,
                rejected=http_exc.request,
                rejected_status=status_code,
                descriptor=descriptor,
                connector_instance=connector_instance,
                operator=operator,
                target=target,
                params=params,
                params_hash=params_hash,
                audit_id=audit_id,
                op_id=op_id,
                started=started,
            )
        return await _retry_after_expired_session_answer(
            invalidate_session=invalidate_session,
            rejected_exc=http_exc,
            descriptor=descriptor,
            connector_instance=connector_instance,
            operator=operator,
            target=target,
            params=params,
            params_hash=params_hash,
            audit_id=audit_id,
            op_id=op_id,
            started=started,
        )

    duration_ms = _elapsed_ms(started)
    if redirect_on_change and status_code in (301, 302, 303):
        from meho_backplane.operations._redirect_outcome import resolve_redirect_on_change

        try:
            resolution = await resolve_redirect_on_change(
                http_exc=http_exc,
                op_id=op_id,
                descriptor=descriptor,
                connector_instance=connector_instance,
                operator=operator,
                target=target,
                params=params,
                audit_id=audit_id,
                duration_ms=duration_ms,
                op_sends_secret=sends_secret(descriptor.op_id, descriptor.tags),
            )
        except Exception as exc:
            _log.warning(
                "redirect_resolution_failed",
                op_id=op_id,
                status_code=status_code,
                error_type=type(exc).__name__,
            )
            resolution = None
        if resolution is not None:
            audit_keys = tuple(resolution.audit_extras.keys())
            if audit_keys:
                structlog.contextvars.bind_contextvars(**resolution.audit_extras)
            try:
                if resolution.result.status == "ok":
                    try:
                        receipt = await audit_safe(
                            audit_id=audit_id,
                            event_class=AuditEventClass.OPERATION_EXECUTION,
                            operator=operator,
                            descriptor=descriptor,
                            target=target,
                            params_hash=params_hash,
                            result_status="ok",
                            duration_ms=duration_ms,
                            raw_payload=resolution.raw_payload,
                            require_audit=True,
                        )
                    except AuditCommitError:
                        return result_audit_commit_failed(op_id, duration_ms)
                    return resolution.result.model_copy(update={"audit_id": receipt})
                return await _audit_error_and_return(
                    resolution.result,
                    audit_id=audit_id,
                    operator=operator,
                    descriptor=descriptor,
                    target=target,
                    params=params,
                    params_hash=params_hash,
                    duration_ms=duration_ms,
                    change_may_have_run=(
                        resolution.result.extras.get("execution_outcome") == UNCERTAIN_OUTCOME
                    ),
                )
            finally:
                if audit_keys:
                    structlog.contextvars.unbind_contextvars(*audit_keys)

    error_result, error_handle = await _classify_and_attach_http_error(
        http_exc=http_exc,
        op_id=op_id,
        descriptor=descriptor,
        connector_instance=connector_instance,
        operator=operator,
        target=target,
        audit_id=audit_id,
        duration_ms=duration_ms,
    )
    return await _audit_error_and_return(
        error_result,
        audit_id=audit_id,
        operator=operator,
        descriptor=descriptor,
        target=target,
        params=params,
        params_hash=params_hash,
        duration_ms=duration_ms,
        handle_metadata=_handle_metadata_for_audit(error_handle),
        change_may_have_run=_change_may_have_run(http_exc, descriptor),
    )


async def _retry_after_expired_session_answer(
    *,
    invalidate_session: Callable[..., Awaitable[None]],
    rejected_exc: httpx.HTTPStatusError,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    op_id: str,
    started: float,
) -> Any | OperationResult:
    """Sign in again once, after the connector said an answer means "session ended".

    The connector's ``is_session_expired(response)`` method said yes for a
    4xx status outside the known set (a product that answers an ended
    session with 403, for example), and a repeat cannot send a change twice
    (:func:`may_resend_after_session_end`). Like
    :func:`_retry_after_session_invalidation`, this drops the kept login and
    repeats the call once. Differences:

    * It is never a loop. The repeated call is not asked again.
    * The audit row and the trace show that MEHO signed in again
      (:func:`mark_session_relogin`).
    * When the fresh sign-in is refused, the caller gets
      ``connector_auth_failed`` with the text "the product refused the
      sign-in" (wrong password or locked account), never "grant a
      permission". When the repeated call gets the same "session ended"
      answer, the text says the product took the new sign-in and still
      ended the session.

    Any other answer to the repeated call is classified as it would be on
    its own, so a real 403 still reads as "insufficient permission".
    """
    rejected_status = rejected_exc.response.status_code
    await invalidate_session(target, rejected=rejected_exc.request)
    may_have_run = False
    retry_handle: ResultHandle | None = None
    try:
        # The change was sent once already, so the repeat follows no redirect.
        with change_sent_once_before(), track_operation_send() as op_sent:
            raw = await _run_source_kind_branch(
                descriptor=descriptor,
                connector_instance=connector_instance,
                operator=operator,
                target=target,
                params=params,
                audit_id=audit_id,
            )
    except PrincipalBlockedStepError as blocked_exc:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
        # The person was blocked before the repeat: the same answer as on the
        # first try.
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
    except httpx.HTTPStatusError as retry_exc:
        mark_session_relogin(
            rejected_status,
            resent=op_sent[0],
            result_unknown=False,
        )
        duration_ms = _elapsed_ms(started)
        if session_expired_by_hook(connector_instance, retry_exc.response):
            note_failed_call(retry_exc)
            result = result_connector_auth_failed(
                op_id,
                same_answer_after_signin_error(retry_exc, target),
                target,
                duration_ms,
                relogin="reestablished",
                hide_secret_ref=_hide_secret_ref(operator),
            )
        else:
            may_have_run = _change_may_have_run(retry_exc, descriptor)
            result, retry_handle = await _classify_and_attach_http_error(
                http_exc=retry_exc,
                op_id=op_id,
                descriptor=descriptor,
                connector_instance=connector_instance,
                operator=operator,
                target=target,
                audit_id=audit_id,
                duration_ms=duration_ms,
                relogin="reestablished",
            )
    except ConnectorAuthError as retry_exc:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
        # The fresh sign-in was refused, so the read was never sent again. Drop
        # the kept credential too, so a restage is read on the next call.
        await _evict_connector_credentials(connector_instance, target)
        result = result_connector_auth_failed(
            op_id,
            with_refused_signin_remediation(retry_exc),
            target,
            _elapsed_ms(started),
            relogin="attempted_failed",
            hide_secret_ref=_hide_secret_ref(operator),
        )
    except httpx.ConnectError as retry_exc:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
        result = await _connect_error_result(
            op_id, retry_exc, connector_instance, target, _elapsed_ms(started)
        )
    except Exception as retry_exc:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
        result = result_connector_error(op_id, retry_exc, _elapsed_ms(started))
    else:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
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
    return await _audit_error_and_return(
        result,
        audit_id=audit_id,
        operator=operator,
        descriptor=descriptor,
        target=target,
        params=params,
        params_hash=params_hash,
        duration_ms=_elapsed_ms(started),
        change_may_have_run=may_have_run,
        handle_metadata=_handle_metadata_for_audit(retry_handle),
    )


async def _retry_after_session_invalidation(
    *,
    invalidate_session: Callable[..., Awaitable[None]],
    rejected: httpx.Request,
    rejected_status: int,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    op_id: str,
    started: float,
) -> Any | OperationResult:
    """Evict the cached session for *target* and re-dispatch the op once.

    Helper for :func:`_handle_http_status_error`'s G0.29-T2 (#2067) recovery
    seam. Invalidates the connector's cached session token (forcing the next
    transport call to re-login -- vCenter's modern->legacy ``/api/session``
    404 fallback re-runs because ``_establish_and_cache_session`` runs on the
    now-cold cache), then re-runs :func:`_run_source_kind_branch` with the
    same arguments. On success the raw payload flows back to the caller's
    success path (redact -> reduce -> audit) so no error audit row is written.

    The second attempt is wrapped so any exception it raises is converted to a
    structured result with the error audit row written *here* -- the retry is
    awaited outside the dispatcher's ``except`` ladder, so a re-raise would
    not be caught by the sibling arms and would breach the never-raises
    contract. ``HTTPStatusError`` is classified through the same status map as
    the first failure (a second auth failure => ``connector_auth_failed``;
    every other status => its usual shape); a ``ConnectError`` gets the same
    answer as on the first try (:func:`_connect_error_result`); any other
    exception (a loader ``RuntimeError`` from the re-login itself, ...)
    flattens to ``connector_error``.

    The hook gets the *rejected* request (#5033). A connector whose token is
    shared by several targets drops its cached token only when the rejected
    request sent it: a late ``401`` must not drop the new token another call
    just logged in for.
    """
    await invalidate_session(target, rejected=rejected)
    try:
        # The change was sent once already, so the repeat follows no redirect.
        with change_sent_once_before(), track_operation_send() as op_sent:
            raw = await _run_source_kind_branch(
                descriptor=descriptor,
                connector_instance=connector_instance,
                operator=operator,
                target=target,
                params=params,
                audit_id=audit_id,
            )
    except PrincipalBlockedStepError as blocked_exc:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
        # The person was blocked before the repeat: the same answer as on the
        # first try.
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
    except httpx.HTTPStatusError as retry_exc:
        mark_session_relogin(
            rejected_status,
            resent=op_sent[0],
            result_unknown=False,
        )
        duration_ms = _elapsed_ms(started)
        # #2400: the re-login SUCCEEDED (invalidate_session ran, the re-dispatch
        # re-established a fresh session) yet the fresh session was still
        # rejected -- ``reestablished`` stamps ``session_dispatch_<s>_after_relogin``.
        error_result, error_handle = await _classify_and_attach_http_error(
            http_exc=retry_exc,
            op_id=op_id,
            descriptor=descriptor,
            connector_instance=connector_instance,
            operator=operator,
            target=target,
            audit_id=audit_id,
            duration_ms=duration_ms,
            relogin="reestablished",
        )
        return await _audit_error_and_return(
            error_result,
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
            handle_metadata=_handle_metadata_for_audit(error_handle),
            change_may_have_run=_change_may_have_run(retry_exc, descriptor),
        )
    except ConnectorAuthError as retry_exc:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
        # #2329 convergence with #2067: the one-shot re-dispatch forces a
        # cold-cache re-establish; if that re-login is itself rejected with a
        # 401/403, the establish site raises ``ConnectorAuthError``. Classify
        # it to the same ``connector_auth_failed`` code the first-failure path
        # uses rather than flattening to ``connector_error`` in the generic
        # arm below -- so a stale credential surfaced via mid-session recovery
        # reads identically to one surfaced at first establish.
        #
        # #2396: the cold-cache re-establish re-read Vault yet was still
        # rejected -- the cached credential is stale. Evict it (in addition to
        # the session token ``invalidate_session`` already dropped) so the next
        # dispatch after a restage re-reads the store without a restart.
        await _evict_connector_credentials(connector_instance, target)
        duration_ms = _elapsed_ms(started)
        # #2400: the forced re-login POST was itself rejected -- an establish
        # failure (``session_establish_<s>``), narrowed by ``attempted_failed``
        # to the "re-login after a mid-session expiry" sub-case in the summary.
        return await _audit_error_and_return(
            result_connector_auth_failed(
                op_id,
                retry_exc,
                target,
                duration_ms,
                relogin="attempted_failed",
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
    except httpx.ConnectError as retry_exc:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            await _connect_error_result(op_id, retry_exc, connector_instance, target, duration_ms),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    except Exception as retry_exc:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
        duration_ms = _elapsed_ms(started)
        return await _audit_error_and_return(
            result_connector_error(op_id, retry_exc, duration_ms),
            audit_id=audit_id,
            operator=operator,
            descriptor=descriptor,
            target=target,
            params=params,
            params_hash=params_hash,
            duration_ms=duration_ms,
        )
    else:
        mark_session_relogin(rejected_status, resent=op_sent[0], result_unknown=False)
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
