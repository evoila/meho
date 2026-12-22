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
an error of the target that a connector lets out also ends as a
``reachable=False`` result. The caller decides whether it is stored.
"""

from __future__ import annotations

import ssl
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp
import httpx
import hvac.exceptions
import structlog
from fastapi import HTTPException
from starlette.exceptions import HTTPException as StarletteHTTPException

from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.auth.store_errors import log_store_error
from meho_backplane.auth.vault import VaultClientError
from meho_backplane.connectors._shared.credential_backend import (
    CredentialsReadError,
    SecretReadFailure,
    UnknownCredentialBackendError,
    watch_secret_reads,
)
from meho_backplane.connectors._shared.dial_guard import DialHostUnresolvedError
from meho_backplane.connectors._shared.login_mark import is_login
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
    TargetSecretReadFailedError,
    TargetSecretUnconfiguredError,
)
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.schemas import FingerprintResult, ProbeFailureReason
from meho_backplane.targets.ssrf_guard import TargetDestinationBlockedError

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.base import Connector

__all__ = [
    "SECRET_READ_CAUGHT_MESSAGE",
    "SECRET_READ_PATH_ERRORS",
    "CaughtSecretReadError",
    "FingerprintFailureReason",
    "SecretReadAnswer",
    "address_refusal",
    "failure_reason",
    "fingerprint_or_unreachable",
    "redact_fingerprint_error",
    "secret_read_answer",
    "store_error_status",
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
    released_as_error: bool = False,
) -> FingerprintResult:
    """A ``reachable=False`` result for *exc*, with the reason and the stored error.

    *reason* defaults to :func:`failure_reason` of *exc*. *extras* are kept,
    and ``extras["error"]`` is set to :func:`redact_fingerprint_error`.

    *released_as_error* marks a catch that v0.49.0 did not have: there the
    error left the probe and the caller answered an error. Inside
    :func:`fingerprint_or_unreachable` such an error goes to its
    *target_errors*, so a caller can still give that answer.
    """
    why = reason or failure_reason(exc)
    refusal = address_refusal(exc)
    released = _released_as_errors.get()
    if released_as_error and released is not None and isinstance(exc, Exception):
        released.append(exc)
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

#: Every error class that MEHO's own read of a target's secret can raise: a
#: second line under the place mark of :func:`fingerprint_or_unreachable`
#: (an error is MEHO's own because of where it left, whatever its class).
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

#: The message of a failed read of the target's secret that the connector caught.
SECRET_READ_CAUGHT_MESSAGE = "MEHO could not read the secret of the target from the secret store."


class CaughtSecretReadError(Exception):
    """MEHO's own read of a secret failed, and that read ended the probe.

    It holds only the reason in the record of that read (``fault``), the
    kind of the store's error (``kind``), its HTTP status when the store
    raised an HTTP error (``status_code``), and the fixed
    :data:`SECRET_READ_CAUGHT_MESSAGE`. It holds no text of the store's error
    and no link to it, because that text can hold a secret.
    """

    def __init__(self, failure: SecretReadFailure) -> None:
        super().__init__(SECRET_READ_CAUGHT_MESSAGE)
        # Logged once here, before this error replaces it (the probe's log
        # guard keeps the store's text out of the line).
        log_store_error(failure.error, op_id="targets.probe")
        self.fault = failure.fault
        self.kind = type(failure.error).__name__
        self.status_code = store_error_status(failure.error)


class SecretReadAnswer(HTTPException):
    """A probe's answer to a failed read at the store: its HTTP status and the fixed message."""

    def __init__(self, caught: CaughtSecretReadError, status_code: int) -> None:
        super().__init__(status_code, detail=SECRET_READ_CAUGHT_MESSAGE)
        self.fault = caught.fault


def store_error_status(error: BaseException) -> int | None:
    """The HTTP status that an error of the secret store carries, or ``None``.

    FastAPI's HTTP error and Starlette's share the Starlette base type.
    """
    return error.status_code if isinstance(error, StarletteHTTPException) else None


def secret_read_answer(
    exc: BaseException, failed_reads: list[SecretReadFailure]
) -> Exception | None:
    """The answer of every probe way when *exc* ended it after a failed read at the store.

    Built from the record of the newest failed read at the store, whatever
    error the connector raised, never from an error's text: the store's
    status (:class:`SecretReadAnswer`), else the :class:`CaughtSecretReadError`
    that the caller answers as every failed secret read. ``None`` (the error
    keeps its own answer) when no failed read at the store is on record, or
    when *exc* is MEHO's own error of a read that failed before the store.
    """
    if isinstance(exc, CaughtSecretReadError):
        caught = exc
    else:
        own = (
            TargetSecretNotFoundError,
            TargetSecretForbiddenError,
            TargetSecretUnconfiguredError,
        )
        if isinstance(exc, own) or any(
            f.error is exc and f.fault != "store_error" for f in failed_reads
        ):
            return None
        store_reads = [f for f in failed_reads if f.fault == "store_error"]
        if not store_reads:
            return None
        if isinstance(store_reads[-1].error, own):
            return store_reads[-1].error
        caught = CaughtSecretReadError(store_reads[-1])
    return SecretReadAnswer(caught, caught.status_code) if caught.status_code else caught


#: The errors of catches that v0.49.0 did not have, during one
#: :func:`fingerprint_or_unreachable` call (``released_as_error``).
_released_as_errors: ContextVar[list[Exception] | None] = ContextVar(
    "meho_probe_released_as_errors", default=None
)


async def fingerprint_or_unreachable(
    connector: Connector,
    target: Any,
    operator: Operator | None,
    *,
    target_errors: list[Exception] | None = None,
    failed_reads: list[SecretReadFailure] | None = None,
    check_first: Callable[[], Awaitable[None]] | None = None,
) -> FingerprintResult:
    """The connector's fingerprint of *target*; an error of the target is returned, not raised.

    The net under each kind's own catch, for every caller that stores a
    probe result. An error that a connector lets out ends as a
    ``reachable=False`` result: the reason from :func:`failure_reason` (so
    the address rule's error, a refused login and a certificate error keep
    their reasons through the error chain), else ``other``, and the error's
    class name. The log line holds the class name and the reason only.

    MEHO's own failure is never stored as the target's. The place decides:
    every error that left MEHO's read of the target's secret
    (:func:`~meho_backplane.connectors._shared.credential_backend.watch_secret_reads`,
    noted in ``vault_creds._resolve_and_load``) is raised again unchanged,
    whatever its class, and the stored result stays. As a second line, every
    class of :data:`SECRET_READ_PATH_ERRORS` and an
    :class:`~fastapi.HTTPException` (an answer MEHO chose) are raised again
    too. The caller answers them as v0.49.0 did. When the connector caught
    such an error itself and returned ``reachable=False``, that result is
    not stored: the target was not the one that failed, so its stored
    result stays. A :class:`CaughtSecretReadError` is raised in its place,
    with only the kind of the error and a fixed message, also for a catch
    this change added (``released_as_error``). A missing secret and one the
    store refuses are raised again unchanged: MEHO's own answer for them
    holds no text of the store. A ``reachable=True`` result is returned as
    usual: the system answered. A
    failed read that a later read of the same probe repaired (a retry) does
    not count: the result is then the target's.
    A cancel passes too (it is not an :class:`Exception`).

    A kind whose probe checks MEHO's own Vault connection
    (``probes_meho_secret_store``: the Vault and OpenBao kinds) is not under
    the net: its answer and stored result are those of v0.49.0.

    *target_errors* gets each error of the target that v0.49.0 answered as an
    error: one the connector let out, and one of a catch this change added
    (``released_as_error``). The result is returned all the same, and the
    caller decides whether it is stored: a caller with
    ``TARGETS_PROBE_REASON`` off answers it as the error of v0.49.0 and
    stores nothing.

    *failed_reads* gets the record of each failed secret read that no later
    read repaired, also when the call raises. The caller answers from it.
    *check_first*, MEHO's own check that reads the secret too (the field
    map), runs first under the same watch, for every kind; its errors pass
    unchanged.
    """
    released: list[Exception] = []
    token = _released_as_errors.set(released)
    try:
        with watch_secret_reads() as secret_read_failures:
            if check_first is not None:
                await check_first()
            if getattr(connector, "probes_meho_secret_store", False):
                return await connector.fingerprint(target, operator=operator)
            try:
                result = await connector.fingerprint(target, operator=operator)
            except Exception as exc:
                if secret_read_failures or isinstance(exc, _NOT_THE_TARGETS_ERRORS):
                    raise  # MEHO's own failure: the caller answers it as v0.49.0 did.
                result = _target_error_result(exc, connector, target)
                released.append(exc)
    finally:
        _released_as_errors.reset(token)
        if failed_reads is not None:
            failed_reads.extend(secret_read_failures)
    if secret_read_failures and not result.reachable:
        # The connector caught MEHO's own failed secret read and made its own
        # "not reachable" result: not a fact about the target. The newest
        # failed read that no good read cleared is the one that ended it.
        ended = secret_read_failures[-1]
        if isinstance(ended.error, (TargetSecretNotFoundError, TargetSecretForbiddenError)):
            raise ended.error
        if isinstance(ended.error, TargetSecretUnconfiguredError) and not any(
            f.fault == "store_error" for f in secret_read_failures
        ):
            raise ended.error
        raise CaughtSecretReadError(ended)
    if target_errors is not None:
        target_errors.extend(released)
    return result


def _target_error_result(exc: Exception, connector: Connector, target: Any) -> FingerprintResult:
    """The stored result of an error of the target that a connector let out."""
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
    return result
