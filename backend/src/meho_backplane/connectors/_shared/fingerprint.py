# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Why a probe failed: one reason for every connector kind.

A connector's :meth:`fingerprint` that cannot detect the system returns
``reachable=False``. This module sets the same fields on that result for
every connector kind:

* ``reason`` -- one of
  :data:`~meho_backplane.connectors.schemas.ProbeFailureReason`, chosen from
  the class of the error where the failure happens (:func:`failure_reason`).
  Never from the text of the error.
* ``refusal`` -- the address rule's own fixed text, when the rule refused the
  address. The "Test connection" card shows it without asking the rule again.
* ``extras["error"]`` -- the class name of the error and the reason
  (:func:`redact_fingerprint_error`). Never ``str(exc)``: the text of a
  system can hold a URL, a user name or an address (evoila/meho#3297).

The address rule's error is found also when a driver or the shared HTTP
client wraps it (:func:`address_refusal` follows the error chain).

:func:`fingerprint_or_unreachable` is the net under every kind's own catch:
an error of the target that a connector lets out also ends as a stored
``reachable=False`` result.
"""

from __future__ import annotations

import ssl
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp
import httpx
import hvac.exceptions
import structlog
from fastapi import HTTPException

from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.auth.vault import VaultClientError
from meho_backplane.connectors._shared.credential_backend import (
    CredentialsReadError,
    UnknownCredentialBackendError,
)
from meho_backplane.connectors._shared.dial_guard import DialHostUnresolvedError
from meho_backplane.connectors._shared.login_mark import is_login
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
    TargetSecretReadFailedError,
)
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.schemas import FingerprintResult, ProbeFailureReason
from meho_backplane.targets.ssrf_guard import TargetDestinationBlockedError

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.base import Connector

__all__ = [
    "SECRET_READ_PATH_ERRORS",
    "FingerprintFailureReason",
    "address_refusal",
    "failure_reason",
    "fingerprint_or_unreachable",
    "redact_fingerprint_error",
    "unreachable_fingerprint",
]

#: Errors that mean MEHO got no connection to the system.
_CONNECT_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    httpx.TransportError,
    aiohttp.ClientConnectionError,
)

#: The old name of :data:`ProbeFailureReason`. Kept so a connector package
#: built against an older MEHO still imports.
FingerprintFailureReason = ProbeFailureReason

#: Errors that mean MEHO did not trust the certificate of the system, or it
#: does not match the host name. Any other TLS error (for example HTTPS to a
#: plain HTTP port) is not one of them.
_CERTIFICATE_ERRORS: tuple[type[BaseException], ...] = (
    ssl.SSLCertVerificationError,
    aiohttp.ClientConnectorCertificateError,
)

#: Errors of MEHO's own read of the credential: not a fault of the system.
_CREDENTIAL_READ_ERRORS: tuple[type[BaseException], ...] = (
    CredentialsReadError,
    VaultClientError,
)


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """*exc*, then each error it was raised from or during, once each."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def address_refusal(exc: BaseException | None) -> TargetDestinationBlockedError | None:
    """The address rule's error in the chain of *exc*, or ``None``."""
    if exc is None:
        return None
    for error in _chain(exc):
        if isinstance(error, TargetDestinationBlockedError):
            return error
        # The shared HTTP client's wrap keeps the rule's error as ``refusal``.
        refusal = getattr(error, "refusal", None)
        if isinstance(refusal, TargetDestinationBlockedError):
            return refusal
    return None


def _login_refused(error: BaseException) -> bool:
    """A login refusal that every kind shares, read from the failed request.

    HTTP 401 on any request, HTTP 403 on the login request itself (the
    shared HTTP client marks each login it sends), or MEHO's login error.
    """
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status == 401 or (status == 403 and is_login(error.request))
    return isinstance(error, ConnectorAuthError)


def _read_refused(error: BaseException) -> bool:
    """HTTP 403 on a request that is not a login: the system refused the read."""
    return (
        isinstance(error, httpx.HTTPStatusError)
        and error.response.status_code == 403
        and not is_login(error.request)
    )


def failure_reason(
    exc: BaseException,
    *,
    login_refused: bool = False,
    access_denied: bool = False,
    connect_errors: tuple[type[BaseException], ...] = (),
) -> ProbeFailureReason:
    """The reason of a failed probe, from the class of *exc*.

    In this order: the address rule's error (also wrapped), MEHO's own read
    of the credential (``other``), a certificate MEHO does not trust or that
    does not match the host name (a verify error in the chain), a refused login
    (*login_refused*, which the connector sets from its driver's login
    errors, an HTTP 401 on any request, an HTTP 403 on the login request,
    or a :class:`~meho_backplane.connectors._shared.vcf_auth.ConnectorAuthError`),
    a read the system refused after the login (an HTTP 403 on any other
    request, or *access_denied*, which the connector sets from its driver's
    own code), another TLS error
    (``other``), then an error of the connection (*connect_errors* adds a
    driver's own classes). Anything else is ``other``.
    """
    refusal = address_refusal(exc)
    if refusal is not None:
        if isinstance(refusal, DialHostUnresolvedError):
            return "name_unresolved"
        return "address_refused"
    if isinstance(exc, _CREDENTIAL_READ_ERRORS):
        return "other"
    chain = list(_chain(exc))
    if any(isinstance(error, _CERTIFICATE_ERRORS) for error in chain):
        return "tls_failed"
    if login_refused or any(_login_refused(error) for error in chain):
        return "auth_failed"
    if access_denied or any(_read_refused(error) for error in chain):
        return "access_denied"
    if any(isinstance(error, (ssl.SSLError, aiohttp.ClientSSLError)) for error in chain):
        return "other"  # A TLS error that is not about the certificate.
    if any(isinstance(error, _CONNECT_ERRORS + connect_errors) for error in chain):
        return "connect_failed"
    return "other"


def redact_fingerprint_error(exc: BaseException, reason: ProbeFailureReason) -> str:
    """The stored error of a failed probe: the class name and the reason.

    Safe to store and to log: it never holds ``str(exc)``, which can carry
    a URL, the login's user name or an address.
    """
    return f"{type(exc).__name__}: {reason}"


def unreachable_fingerprint(
    exc: BaseException,
    *,
    vendor: str,
    product: str,
    probe_method: str,
    probed_at: datetime | None = None,
    reason: ProbeFailureReason | None = None,
    extras: Mapping[str, Any] | None = None,
) -> FingerprintResult:
    """A ``reachable=False`` result for *exc*, with the reason and the stored error.

    *reason* defaults to :func:`failure_reason` of *exc*. *extras* are kept,
    and ``extras["error"]`` is set to :func:`redact_fingerprint_error`.
    """
    why = reason or failure_reason(exc)
    refusal = address_refusal(exc)
    caught = _caught_in_probe.get()
    if caught is not None:
        caught.append(exc)
    return FingerprintResult(
        vendor=vendor,
        product=product,
        reachable=False,
        probed_at=probed_at or datetime.now(UTC),
        probe_method=probe_method,
        reason=why,
        refusal=str(refusal) if refusal is not None else None,
        extras={**(extras or {}), "error": redact_fingerprint_error(exc, why)},
    )


_log = structlog.get_logger(__name__)

#: Every error class that MEHO's own read of a target's secret can raise.
#: The classes have no common base, so each is listed with the reason it is
#: here. ``tests/test_probe_unusable_answers.py`` walks the modules of the
#: read path and fails when one of their error classes is missing here.
SECRET_READ_PATH_ERRORS: tuple[type[BaseException], ...] = (
    # The read error of every store backend (Vault, Google Secret Manager)
    # and its subclasses: no login, a ref outside the tenant, a bad shape.
    CredentialsReadError,
    # Vault has no secret at the target's ref.
    TargetSecretNotFoundError,
    # Vault refused to read the target's ref (also an hvac ``Forbidden``).
    TargetSecretForbiddenError,
    # The read did not finish: a timeout or no connection to the store.
    TargetSecretReadFailedError,
    # MEHO's own login to Vault failed, and its subclasses.
    VaultClientError,
    # The ref names a store kind MEHO does not know.
    UnknownCredentialBackendError,
    # Another hvac error that the read lets pass (for example a 5xx of Vault).
    hvac.exceptions.VaultError,
    # MEHO's block of the caller stopped the read before it was sent.
    PrincipalBlockedStepError,
)

#: Errors that are not a fact about the target: MEHO's own secret read path,
#: and an HTTP answer MEHO itself chose. They keep their own answer and never
#: replace the target's stored result.
_NOT_THE_TARGETS_ERRORS: tuple[type[BaseException], ...] = (
    *SECRET_READ_PATH_ERRORS,
    HTTPException,
)

#: The errors that the kinds' own catches turned into a result, during one
#: :func:`fingerprint_or_unreachable` call.
_caught_in_probe: ContextVar[list[BaseException] | None] = ContextVar(
    "meho_probe_caught", default=None
)


async def fingerprint_or_unreachable(
    connector: Connector,
    target: Any,
    operator: Operator | None,
    *,
    target_errors: list[Exception] | None = None,
) -> FingerprintResult:
    """The connector's fingerprint of *target*; an error of the target is stored, not raised.

    The net under each kind's own catch, for every caller that stores a
    probe result. An error that a connector lets out ends as a
    ``reachable=False`` result: the reason from :func:`failure_reason` (so
    the address rule's error, a refused login and a certificate error keep
    their reasons through the error chain), else ``other``, and the error's
    class name. The log line holds the class name and the reason only.

    Exempt, by class and its subclasses: every class of
    :data:`SECRET_READ_PATH_ERRORS` (MEHO's own secret read path), and an
    :class:`~fastapi.HTTPException` (an answer MEHO chose); none is a fact
    about the target. They pass to the caller, which answers them as on
    v0.49.0 and keeps the target's stored result. This holds also when a
    kind's own catch turned the error into a "not reachable" result: the
    error is raised again. A cancel passes too (it is not an
    :class:`Exception`).

    A kind whose probe checks MEHO's own Vault connection
    (``probes_meho_secret_store``: the Vault and OpenBao kinds) is not under
    the net: its answer and stored result are those of v0.49.0.

    *target_errors* gets each error of the target that the net stored, so a
    caller can still answer it as an error.
    """
    if getattr(connector, "probes_meho_secret_store", False):
        return await connector.fingerprint(target, operator=operator)
    caught: list[BaseException] = []
    token = _caught_in_probe.set(caught)
    try:
        result = await connector.fingerprint(target, operator=operator)
    except _NOT_THE_TARGETS_ERRORS:
        raise
    except Exception as exc:
        product = str(getattr(connector, "product", "") or getattr(target, "product", ""))
        result = unreachable_fingerprint(
            exc, vendor=product, product=product, probe_method="fingerprint"
        )
        _log.warning(
            "probe_fingerprint_unreachable",
            target=getattr(target, "name", None),
            connector=type(connector).__name__,
            exception_class=type(exc).__name__,
            reason=result.reason,
        )
        if target_errors is not None:
            target_errors.append(exc)
        return result
    finally:
        _caught_in_probe.reset(token)
    own = next((exc for exc in caught if isinstance(exc, SECRET_READ_PATH_ERRORS)), None)
    if own is not None and not result.reachable:
        raise own
    return result
