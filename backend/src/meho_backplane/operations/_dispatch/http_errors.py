# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Turn an HTTP or connect failure of a connector into a structured error result."""

from __future__ import annotations

import ssl
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors import OperationResult, ResultHandle
from meho_backplane.connectors.base import Connector
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._dispatch.audit_rows import (
    _audit_error_and_return,
    _elapsed_ms,
    _hide_secret_ref,
)
from meho_backplane.operations._dispatch.reduce_answer import (
    _build_reducer_context,
    default_reducer,
)
from meho_backplane.operations._errors import (
    is_auth_failed_status,
    is_redirect_on_change,
    note_failed_call,
    redirect_change_may_have_run,
    result_connector_auth_failed,
    result_connector_error,
    result_connector_http_403,
    result_connector_http_410,
    result_connector_http_422,
    result_connector_redirect_on_change,
    result_connector_tls_verify_failed,
)
from meho_backplane.operations._session_expired_hook import (
    mark_session_relogin,
    session_ended_not_resent_error,
)
from meho_backplane.operations._tls_other_host import (
    other_host_of_failure,
    result_other_host_tls_verify_failed,
)
from meho_backplane.operations._tls_presented import probe_presented_leaf
from meho_backplane.operations._upstream_error_handle import attach_upstream_error_handle
from meho_backplane.operations._vendor_text import sends_secret
from meho_backplane.operations.op_class_of import descriptor_op_class
from meho_backplane.operations.uncertain_outcome import changes_target, with_uncertain_outcome
from meho_backplane.settings import get_settings


def _profile_expiry_statuses(connector_instance: Connector | None) -> frozenset[int] | None:
    """The profile-declared session-expiry status set, or ``None`` if typed.

    A profiled connector carries an
    :class:`~meho_backplane.connectors.profile.ExecutionProfile` whose
    ``expiry_statuses`` is the single source #1973 unifies across the
    session-retry harness and the dispatcher's auth-class arm. Returning it
    here lets :func:`~meho_backplane.operations._errors.is_auth_failed_status`
    classify a profiled connector's auth failure against the *profile's*
    set (default ``{401}``; vRLI ``{401, 440}``) rather than the typed-
    connector global.

    Typed (hand-coded) connectors have no profile, so this returns ``None``
    and the caller falls back to the unchanged global
    ``_AUTH_FAILED_STATUSES`` -- the regression guard in this task's AC. The
    ``getattr`` probe is deliberately duck-typed: the profile is bound onto
    the connector instance by T4 (#1970); until then no instance exposes it
    and every connector classifies via the global, so this change is inert
    for shipped connectors and live only once a profile is attached.
    """
    profile = getattr(connector_instance, "profile", None)
    if profile is None:
        return None
    expiry_statuses = getattr(profile, "expiry_statuses", None)
    if not isinstance(expiry_statuses, frozenset):
        return None
    return expiry_statuses


def _uses_change_rule(connector_instance: Any) -> bool:
    """Whether the requests of *connector_instance* get the change rule of its client.

    A connector package that does not name its logins keeps the rule of a
    read for every request (``HttpConnector.uses_change_rule``), and so the
    resend rule that goes with it.
    """
    uses_change_rule = getattr(type(connector_instance), "uses_change_rule", None)
    return bool(uses_change_rule()) if callable(uses_change_rule) else True


def _change_may_have_run(http_exc: httpx.HTTPStatusError, descriptor: EndpointDescriptor) -> bool:
    """Whether an operation that may change the target ended on a redirect after it may have run.

    A 301, 302 or 303 after a change: the target may have run it. A 307 or
    308 asks for the same request at another address, so it gets no mark.
    """
    return (
        changes_target(descriptor.safety_level)
        and is_redirect_on_change(http_exc)
        and redirect_change_may_have_run(http_exc)
    )


async def _evict_connector_credentials(connector_instance: Connector | None, target: Any) -> None:
    """Evict *connector_instance*'s cached credentials for *target*, if it advertises the hook.

    #2396: the establish-time companion to the #2067 ``invalidate_session``
    seam. A family of connectors caches the credential bytes it reads from
    Vault *before* attempting the login (e.g. ``SddcManagerConnector`` writes
    ``_creds_cache`` ahead of ``POST /v1/tokens``); when that login is rejected
    the cached bytes are the rejected ones, and ``invalidate_session`` leaves
    them intact by design (a mid-session 401 means the *token* expired, not the
    credential). A plain restage into Vault never reaches that in-process
    cache, so every re-dispatch replayed the rejected bytes until a backplane
    restart. Popping the cache on the establish-auth failure means the next
    dispatch re-reads the store and the restage converges with no restart.

    Duck-typed (``getattr``) like ``invalidate_session`` so connectors that
    re-read credentials on each establish and cache no raw credential (nsx,
    vmware_rest) or hold no credential cache at all (ProfiledRestConnector)
    expose no hook and are simply skipped -- absence is harmless.

    Eviction is deliberately *not* followed by a one-shot re-dispatch here (as
    ``invalidate_session`` is in :func:`_retry_after_session_invalidation`): at
    establish-auth-failure time the restage has not happened yet, so an
    immediate retry would only replay the same rejected bytes. Convergence
    needs the operator's out-of-band restage between dispatches; a single
    failed attempt to prime the eviction is sufficient and loop-free.
    """
    evict = getattr(connector_instance, "invalidate_credentials", None)
    if callable(evict):
        await evict(target)


def _classify_http_status_error(
    *,
    http_exc: httpx.HTTPStatusError,
    op_id: str,
    connector_instance: Connector | None,
    target: Any,
    duration_ms: float,
    relogin: Literal["not_available", "reestablished"] = "not_available",
    changes_target: bool = False,
    op_sends_secret: bool = False,
    hide_secret_ref: bool = False,
) -> OperationResult:
    """Map an upstream ``HTTPStatusError`` to its structured ``OperationResult``.

    The pure status -> builder mapping with no audit and no retry side effects,
    so both the first-failure path (after a retry is exhausted or skipped) and
    a retry's *second*-attempt failure classify a status identically:

    * ``403`` -> :func:`result_connector_http_403` (#1649) -- the credential
      authenticated but lacks the op's required scope.
    * a redirect after a change (301, 302, 303, 307, 308), only with the
      switch ``redirect_on_change_result`` on ->
      :func:`result_connector_redirect_on_change`, worded by what the code
      means, and marked uncertain after a 301, 302 or 303 when the operation
      may change the target. The redirect address is left out when the
      operation sends a secret (*op_sends_secret*). With the switch off, the
      redirect gets the generic ``connector_error`` answer below.
    * ``410`` -> :func:`result_connector_http_410` -- the product version
      removed the API.
    * ``422`` -> :func:`result_connector_http_422` (#1649) -- the upstream
      parsed the request and rejected its content.
    * an auth-class status (``401`` / vRLI's ``440``, scoped by the connector's
      profile ``expiry_statuses`` or the typed-connector global) ->
      :func:`result_connector_auth_failed` (#1804).
    * every other status (404, 429, 5xx) -> the generic
      :func:`result_connector_error`.

    *relogin* (#2400) tells the auth-failed builder which stage produced the
    status so the cause + summary are truthful. The first-failure caller
    reaches this arm only when the connector has **no** ``invalidate_session``
    hook (``not_available`` -- no session stage happened); the retry caller
    reaches it after a re-login SUCCEEDED and the fresh session was still
    rejected (``reestablished``). Only the auth-class branch consumes it.
    """
    note_failed_call(http_exc)
    status_code = http_exc.response.status_code
    if is_redirect_on_change(http_exc) and get_settings().redirect_on_change_result:
        # MEHO did not follow a redirect after a change. With the switch on,
        # the answer says what the code means. With it off, the answer is the
        # generic one below for that status.
        redirected = result_connector_redirect_on_change(
            op_id, http_exc, duration_ms, withhold_address=op_sends_secret
        )
        if changes_target and redirect_change_may_have_run(http_exc):
            return with_uncertain_outcome(redirected)
        return redirected
    if status_code == 403:
        return result_connector_http_403(op_id, http_exc, duration_ms)
    if status_code == 410:
        return result_connector_http_410(op_id, http_exc, duration_ms)
    if status_code == 422:
        return result_connector_http_422(op_id, http_exc, duration_ms)
    if is_auth_failed_status(status_code, _profile_expiry_statuses(connector_instance)):
        return result_connector_auth_failed(
            op_id,
            http_exc,
            target,
            duration_ms,
            relogin=relogin,
            changes_target=changes_target,
            hide_secret_ref=hide_secret_ref,
        )
    return result_connector_error(op_id, http_exc, duration_ms)


async def _classify_and_attach_http_error(
    *,
    http_exc: httpx.HTTPStatusError,
    op_id: str,
    descriptor: EndpointDescriptor,
    connector_instance: Any,
    operator: Operator,
    target: Any,
    audit_id: uuid.UUID,
    duration_ms: float,
    relogin: Literal["not_available", "reestablished"] = "not_available",
) -> tuple[OperationResult, ResultHandle | None]:
    """Classify *http_exc* and spill oversized/multi-message 4xx/5xx bodies to a handle (#3830)."""
    classified = _classify_http_status_error(
        http_exc=http_exc,
        op_id=op_id,
        connector_instance=connector_instance,
        target=target,
        duration_ms=duration_ms,
        relogin=relogin,
        changes_target=changes_target(descriptor.safety_level),
        op_sends_secret=sends_secret(
            descriptor.op_id, descriptor.tags, descriptor_op_class(descriptor)
        ),
        hide_secret_ref=_hide_secret_ref(operator),
    )
    return await attach_upstream_error_handle(
        classified,
        http_exc.response,
        op_id=op_id,
        descriptor=descriptor,
        operator=operator,
        target=target,
        audit_id=audit_id,
        reducer=default_reducer(),
        build_reducer_context=_build_reducer_context,
        hide_secret_ref=_hide_secret_ref(operator),
    )


async def _session_ended_not_resent(
    *,
    invalidate_session: Callable[..., Awaitable[None]],
    rejected_exc: httpx.HTTPStatusError,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    params_hash: str,
    audit_id: uuid.UUID,
    op_id: str,
    started: float,
) -> OperationResult:
    """Drop the kept session after "the session ended", without a repeat.

    The operation may already have changed the product (a typed handler or a
    multi-step operation that sent a write before the refused request, or a
    call that ran after a person's approval). So MEHO does not send it again.
    The next call signs in again on a fresh session. The caller gets
    ``connector_auth_failed`` that says the change may or may not have been
    made.
    """
    await invalidate_session(target, rejected=rejected_exc.request)
    mark_session_relogin(rejected_exc.response.status_code, resent=False)
    duration_ms = _elapsed_ms(started)
    return await _audit_error_and_return(
        result_connector_auth_failed(
            op_id,
            session_ended_not_resent_error(rejected_exc, target),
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


async def _connect_error_result(
    op_id: str,
    conn_exc: httpx.ConnectError,
    connector_instance: Connector | None,
    target: Any,
    duration_ms: float,
) -> OperationResult:
    """The answer for a ``ConnectError``, on the first try and after a new sign-in.

    A failed certificate check on another host (for example the sign-in
    host) names that host; one on the target's own host gives the target's
    TLS advice. Any other ``ConnectError`` is ``connector_error``.
    """
    # The connectors' shared ``HttpConnector._retryable`` already
    # retried this ConnectError on idempotent verbs, so by here the
    # retries are exhausted -- a TLS-verify failure is deterministic
    # and never resolves on replay.
    #
    # Narrowing: a TLS-verify failure surfaces as a ConnectError whose
    # ``__cause__`` is an ``ssl.SSLCertVerificationError`` (verified
    # against httpx 0.28.1: the transport raises ConnectError ``from``
    # the underlying ssl error). The ``CERTIFICATE_VERIFY_FAILED``
    # substring is a belt-and-suspenders fallback for the case the
    # cause chain is ever empty. A non-SSL ConnectError (DNS failure,
    # connection refused, connect timeout) matches neither and MUST
    # fall through to ``result_connector_error`` -- never mislabelled
    # as a TLS fault.
    is_tls_verify_failure = isinstance(conn_exc.__cause__, ssl.SSLCertVerificationError) or (
        "CERTIFICATE_VERIFY_FAILED" in str(conn_exc)
    )
    if not is_tls_verify_failure:
        return result_connector_error(op_id, conn_exc, duration_ms)
    note_failed_call(conn_exc)
    other_origin = other_host_of_failure(conn_exc, connector_instance, target)
    if other_origin is not None:
        return result_other_host_tls_verify_failed(op_id, conn_exc, other_origin, duration_ms)
    presented = (
        await probe_presented_leaf(
            getattr(target, "host", None) or "",
            getattr(target, "port", None),
            getattr(target, "tls_server_name", None),
        )
        if getattr(target, "tls_ca_pin", None)
        else None
    )
    return result_connector_tls_verify_failed(op_id, conn_exc, target, duration_ms, presented)
