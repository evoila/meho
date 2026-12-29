# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answer of a topology refresh that could not read its target.

The REST route and the console call :func:`refresh_failure`, so both give
the same status, code and text. It covers a refresh MEHO refused before it
called the connector, and an error raised while the connector read the
target (:data:`DISCOVERY_FAILED_NOTE`). A 4xx means that a person can fix
the target record or its secret in MEHO. A 502 means that the target or the
secret store did not give what MEHO asked for.

Any other error, for example of MEHO's own database, gets ``None``. The
caller raises it again, so it stays a 500 and is never blamed on the target.

The text of an error can hold a password, a URL or an answer of the target.
So an answer and a log line show a sentence MEHO wrote and the class of the
error, never the text of an error that MEHO did not write itself.
"""

from __future__ import annotations

import traceback
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final

import asyncssh
import httpx
import hvac.exceptions
import structlog
from kubernetes_asyncio.client.exceptions import ApiException
from starlette.exceptions import HTTPException as StarletteHTTPException

from meho_backplane.auth.agent_admission import is_agent_caller
from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.auth.store_errors import log_store_error
from meho_backplane.auth.vault import VaultClientError
from meho_backplane.connectors._shared.authenticated_tls import InsecureTransportError
from meho_backplane.connectors._shared.credential_backend import (
    CredentialsReadError,
    UnknownCredentialBackendError,
)
from meho_backplane.connectors._shared.fingerprint import address_refusal, failure_reason
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
    TargetSecretReadFailedError,
    TargetSecretUnconfiguredError,
)
from meho_backplane.connectors.adapters.ssh import (
    ConnectorLoginRequiredError,
    SshHostKeyUnpinnedError,
    SshTargetChangedError,
)
from meho_backplane.connectors.base import Connector, ConnectorUpstreamError
from meho_backplane.connectors.resolver import (
    AmbiguousConnectorResolution,
    NoMatchingConnector,
    resolve_connector,
)
from meho_backplane.operations._dispatch.http_errors import _connect_error_result
from meho_backplane.operations._errors import (
    MESSAGE_SOURCE_KEY,
    connector_failure_text,
    result_connector_error,
    result_connector_tls_verify_failed,
)
from meho_backplane.operations._errors_target_secret import target_secret_error_detail
from meho_backplane.operations._handler_resolve import get_or_create_connector_instance
from meho_backplane.operations._target_freshness import (
    TARGET_CHANGED_CODE,
    TARGET_CHANGED_MESSAGE,
    TargetChangedDuringCallError,
)
from meho_backplane.operations.deny_reasons import POLICY_DENIED
from meho_backplane.operations.live_read_gate import LiveReadDeniedError

__all__ = [
    "DISCOVERY_FAILED_NOTE",
    "RefreshFailure",
    "block_list_unreadable",
    "refresh_failure",
]

_log = structlog.get_logger(__name__)

_OP_ID: Final = "topology.refresh"
_DOCS: Final = "docs/codebase/error-message-shape.md"
_DOCS_SENTENCE: Final = f" See {_DOCS} for the dispatch error convention."

#: The refresh service adds this note to every error raised while the
#: connector reads the target. It is how :func:`refresh_failure` tells such
#: an error from a failure of MEHO's own, for example of its database.
DISCOVERY_FAILED_NOTE: Final = "raised while the topology refresh read the target"

#: The status when a setting of the target, its secret or the caller's login
#: stops the read. A 422 of the REST route is only ``no_matching_connector``,
#: and clients rely on that, so these refusals have a status of their own.
_FIX_IN_MEHO: Final = 424

_GRAPH_KEPT: Final = "The topology map did not change."

#: Errors of MEHO's way to the secret store: no answer, or a refused login.
_STORE_ERRORS: Final = (VaultClientError, TargetSecretReadFailedError, hvac.exceptions.VaultError)
#: The secret, or the target's reference to it, does not fit.
_CREDENTIAL_ERRORS: Final = (CredentialsReadError, UnknownCredentialBackendError)


@dataclass(frozen=True)
class RefreshFailure:
    """One failed refresh: the HTTP status, the stable code, the text and more facts."""

    status_code: int
    error: str
    message: str
    extras: dict[str, Any] = field(default_factory=dict)

    def detail(self) -> dict[str, Any]:
        """The ``detail`` of the REST answer."""
        return {"error": self.error, "message": self.message, **self.extras}


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """*exc*, then each error it was raised from or during, once each."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _first[E: BaseException](exc: BaseException, kinds: type[E] | tuple[type[E], ...]) -> E | None:
    """The first error of *kinds* in the chain of *exc*."""
    return next((error for error in _chain(exc) if isinstance(error, kinds)), None)


def block_list_unreadable(exc: BaseException) -> bool:
    """Whether MEHO stopped the read because it could not read its own block list.

    A step then raises :class:`PrincipalBlockedStepError` with ``unavailable``
    set. It says nothing about the caller, so it is never a "blocked" answer.
    """
    return any(
        isinstance(error, PrincipalBlockedStepError) and error.unavailable for error in _chain(exc)
    )


def _refused_before_the_connector(exc: Exception, target: Any) -> RefreshFailure | None:
    """The answers for a refresh that never reached the connector."""
    if isinstance(exc, NoMatchingConnector):
        return RefreshFailure(
            422, "no_matching_connector", str(exc), extras={"product": target.product}
        )
    if isinstance(exc, AmbiguousConnectorResolution):
        candidates = [{"product": p, "version": v, "impl_id": i} for p, v, i in exc.candidates]
        return RefreshFailure(
            409,
            "ambiguous_connector",
            "More than one connector fits this target. Set preferred_impl_id on the "
            "target to one of the candidates, then refresh again.",
            extras={"product": target.product, "candidates": candidates},
        )
    if isinstance(exc, LiveReadDeniedError):
        return RefreshFailure(403, exc.code, exc.reason)
    return None


def _secret_failure(exc: Exception, operator: Operator) -> RefreshFailure | None:
    """The answer when MEHO could not read the login of the target."""
    hide_ref = is_agent_caller(operator)
    for error in _chain(exc):
        if not isinstance(
            error,
            TargetSecretUnconfiguredError | TargetSecretNotFoundError | TargetSecretForbiddenError,
        ):
            continue
        detail = target_secret_error_detail(
            error, tenant_id=operator.tenant_id, hide_secret_ref=hide_ref
        )
        code = detail.pop("error")
        # The code and the document have fields of their own in the detail.
        text = str(detail.pop("message")).removeprefix(f"{code}: ").replace(_DOCS_SENTENCE, "")
        return RefreshFailure(_FIX_IN_MEHO, code, text, extras=detail)
    credential_error = _first(exc, _CREDENTIAL_ERRORS)
    if credential_error is not None:
        # MEHO's own words: they name the target and a field, never a value.
        why = (
            "Ask an operator to check the secret of the target."
            if hide_ref
            else connector_failure_text(credential_error, op_id=_OP_ID, cap=1024)
        )
        return RefreshFailure(
            _FIX_IN_MEHO,
            "target_credentials_unreadable",
            f"MEHO cannot use the target's login. {why}",
        )
    store_error = _first(exc, _STORE_ERRORS)
    if store_error is not None:
        log_store_error(store_error, op_id=_OP_ID)
        return RefreshFailure(
            502,
            "secret_store_error",
            "MEHO could not read the target's login: the secret store did not answer, or it "
            "refused the request. Check the store and your rights there, then refresh again.",
        )
    return None


def _precondition_failure(exc: Exception) -> RefreshFailure | None:
    """The answer when a setting of the target or of the caller stopped the read."""
    if (blocked := _first(exc, PrincipalBlockedStepError)) is not None:
        return RefreshFailure(403, POLICY_DENIED, str(blocked))
    if (insecure := _first(exc, InsecureTransportError)) is not None:
        return RefreshFailure(_FIX_IN_MEHO, "connector_insecure_transport", str(insecure))
    if (unpinned := _first(exc, SshHostKeyUnpinnedError)) is not None:
        return RefreshFailure(_FIX_IN_MEHO, "ssh_host_key_unpinned", str(unpinned))
    if (no_login := _first(exc, ConnectorLoginRequiredError)) is not None:
        return RefreshFailure(_FIX_IN_MEHO, "connector_login_required", no_login.remediation)
    if _first(exc, (SshTargetChangedError, TargetChangedDuringCallError)) is not None:
        return RefreshFailure(_FIX_IN_MEHO, TARGET_CHANGED_CODE, TARGET_CHANGED_MESSAGE)
    # Only the error itself: a connector may catch one and go on another way.
    if isinstance(exc, NotImplementedError):
        return RefreshFailure(
            _FIX_IN_MEHO,
            "connector_unsupported",
            "The connector does not support a setting of this target, for example its "
            "auth_model. Check the settings of the target, then refresh again.",
        )
    refusal = address_refusal(exc)
    if refusal is not None and failure_reason(exc) == "address_refused":
        return RefreshFailure(_FIX_IN_MEHO, "target_address_refused", str(refusal))
    return None


def _connector_of(target: Any) -> Connector | None:
    """The connector that read *target*. It knows which host is the target's own."""
    try:
        return get_or_create_connector_instance(resolve_connector(target))
    except LookupError:
        return None


async def _certificate_failure(exc: Exception, target: Any) -> RefreshFailure:
    """The answer for a certificate MEHO does not trust, from the dispatcher's facts."""
    connect_error = _first(exc, httpx.ConnectError)
    result = None
    if connect_error is not None:
        # Tells apart another host (a sign-in host) and a stale CA pin.
        result = await _connect_error_result(
            _OP_ID, connect_error, _connector_of(target), target, 0.0
        )
    code = "connector_tls_verify_failed"
    if result is None or (result.extras or {}).get("error_code") != code:
        result = result_connector_tls_verify_failed(_OP_ID, exc, target, 0.0)
    facts = result.extras or {}
    host = facts.get("host")
    extras: dict[str, Any] = {"host": host, "docs": _DOCS}
    if facts.get("pin_stale"):
        extras["presented_certificate"] = facts.get("presented_certificate")
        text = (
            f"The certificate of {host} does not match the tls_ca_pin of the target. The "
            "certificate was probably issued again. Check it, then set tls_ca_pin to the CA "
            "that issued it and refresh again."
        )
    elif "remediation_ca_pin" in facts:
        text = (
            f"MEHO does not trust the certificate of {host}. Set tls_ca_pin on the target to "
            "the certificate of its CA, or add that CA to MEHO's trust bundle, then refresh "
            "again."
        )
    else:
        # Another host than the target's, for example its sign-in host.
        text = f"MEHO's {facts['exception_message']}. {facts['remediation_secure']}"
    return RefreshFailure(502, code, text, extras=extras)


def _vendor_status(exc: Exception) -> int | None:
    """The HTTP status the target answered, when an error of the chain has one."""
    for error in _chain(exc):
        status = None
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
        elif isinstance(error, ConnectorUpstreamError):
            status = error.http_status
        elif isinstance(error, ApiException):
            status = error.status
        if isinstance(status, int) and status > 0:
            return status
    return None


async def _target_failure(exc: Exception, target: Any) -> RefreshFailure:
    """The 502 for a target that did not give MEHO what it asked for."""
    status = _vendor_status(exc)
    reason = failure_reason(
        exc,
        login_refused=status == 401 or _first(exc, asyncssh.PermissionDenied) is not None,
        access_denied=status == 403,
    )
    if reason == "tls_failed":
        return await _certificate_failure(exc, target)
    extras: dict[str, Any] = {"exception_class": type(exc).__name__}
    if status is not None:
        extras["http_status"] = status
    texts = {
        "auth_failed": (
            "connector_auth_failed",
            "The target refused MEHO's login. Check the login in the target's secret, "
            "then refresh again.",
        ),
        "access_denied": (
            "connector_http_403",
            "The target accepted MEHO's login but refused the read. Give the target's "
            "login the right to read the inventory, then refresh again.",
        ),
        "name_unresolved": (
            "target_name_unresolved",
            "MEHO cannot find the target's host name in DNS. Check the host of the "
            "target, then refresh again.",
        ),
        "connect_failed": (
            "connector_unreachable",
            "MEHO got no connection to the target, or the target did not answer in "
            "time. Check its host, port and network, then refresh again.",
        ),
    }
    if reason in texts:
        code, text = texts[reason]
        return RefreshFailure(502, code, text, extras=extras)
    own = result_connector_error(_OP_ID, exc, 0.0).extras or {}
    if MESSAGE_SOURCE_KEY in own:
        why = str(own["exception_message"])
    elif status is not None:
        why = f"The target answered with HTTP status {status}."
    else:
        why = f"The connector stopped with {type(exc).__name__}. The log of MEHO says where."
    return RefreshFailure(
        502,
        "connector_error",
        f"MEHO could not read a complete picture of the target. {why}",
        extras=extras,
    )


def _raised_at(exc: BaseException) -> str | None:
    """The last file and line of MEHO's own code behind *exc*, with no error text."""
    frames = list(traceback.extract_tb(exc.__traceback__))
    frames = [frame for frame in frames if "/meho_" in frame.filename] or frames
    return f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else None


async def refresh_failure(
    exc: Exception, *, target: Any, operator: Operator
) -> RefreshFailure | None:
    """Return the answer for *exc* of ``refresh_target_topology``, and log it.

    ``None`` means that *exc* is not a refusal and not a failed read of the
    target: the caller raises it again. That is also so for an HTTP answer
    MEHO chose itself, and for a block list MEHO cannot read, which has its
    own handler in the app.
    """
    failure = _refused_before_the_connector(exc, target)
    if failure is not None:
        return failure
    if DISCOVERY_FAILED_NOTE not in getattr(exc, "__notes__", ()):
        return None
    if block_list_unreadable(exc) or _first(exc, StarletteHTTPException) is not None:
        return None
    failure = (
        _precondition_failure(exc)
        or _secret_failure(exc, operator)
        or await _target_failure(exc, target)
    )
    failure = replace(failure, message=f"{failure.message} {_GRAPH_KEPT}")
    _log.warning(
        "topology_refresh_failed",
        error_code=failure.error,
        status_code=failure.status_code,
        target_id=str(target.id),
        target_name=target.name,
        tenant_id=str(operator.tenant_id),
        product=target.product,
        exception_class=type(exc).__name__,
        raised_at=_raised_at(exc),
    )
    return failure
