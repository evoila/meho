# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Client-initiated poll/report HTTP client for the satellite runner.

The runner never listens; it dials central. This wraps an
:class:`httpx.AsyncClient` with the two calls the tick loop makes:

* :meth:`RunnerClient.fetch_assignment` — ``GET`` the runner's current
  assignment, echoing the cached digest as ``known_version`` so central
  can answer ``304 Not Modified`` (returned as the
  :data:`ASSIGNMENT_UNCHANGED` sentinel — the loop keeps its cache).
* :meth:`RunnerClient.post_results` — ``POST`` a batch of results.

Between two ticks a runner that checks signatures makes three more calls
(:mod:`meho_backplane.runner.commands`):

* :meth:`RunnerClient.fetch_next_command` — ``GET`` the next gateway command;
  MEHO holds the call until one is ready or the wait is over.
* :meth:`RunnerClient.post_command_result` — ``POST`` the result of one command.
* :meth:`RunnerClient.post_effect_records` — ``POST`` the effect records that did
  not fit in the report of a command.

All raise a single :class:`RunnerClientError` on any transport or
non-success status; the loop treats that uniformly as "reuse the cached
assignment / spool the batch". The central routes land in #2499; this
module is exercised against :class:`httpx.MockTransport` here.

Every request carries ``Authorization: Bearer <token>`` (the fixed
``MEHO_RUNNER_TOKEN``, or a short token the runner got with its own key, see
:mod:`meho_backplane.runner.login`), the
runner's wire version (:data:`~meho_backplane.runner.wire.SCHEMA_VERSION`
in the :data:`~meho_backplane.runner.wire.WIRE_VERSION_HEADER` header), the
digest of its connector packages (in the
:data:`~meho_backplane.runner.package_set.PACKAGE_SET_HEADER` header, #5038) and
a bounded timeout so a hung central cannot stall a tick indefinitely. When
central refuses the wire version, every call raises
:class:`RunnerWireVersionMismatchError` with central's text, which names
both versions.
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from typing import Final
from urllib.parse import quote

import httpx
import structlog

from meho_backplane.input_refusal import error_text
from meho_backplane.runner import wire
from meho_backplane.runner.effect_audit import EffectAuditRecord
from meho_backplane.runner.login import (
    RunnerLoginError,
    SignedJwtTokenProvider,
    uses_proxy_settings,
)
from meho_backplane.runner.package_set import PACKAGE_SET_HEADER, local_package_set
from meho_backplane.runner.wire import (
    GatewayCommandEnvelope,
    GatewayEffectsAck,
    GatewayEffectsBody,
    GatewayResultAck,
    GatewayResultBody,
    RefusedResult,
    RunnerAssignment,
    RunnerResultBatch,
)

__all__ = [
    "ASSIGNMENT_UNCHANGED",
    "EFFECT_CHAIN_TAMPER",
    "RunnerClient",
    "RunnerClientError",
    "RunnerWireVersionMismatchError",
]

_log = structlog.get_logger(__name__)

_ASSIGNMENT_PATH: Final[str] = "/api/v1/checks/assignment"
_RESULTS_PATH: Final[str] = "/api/v1/checks/results"
_COMMAND_ALREADY_CONSUMED: Final[str] = "gateway_command_already_consumed"
_COMMAND_UNKNOWN: Final[str] = "gateway_command_not_found"
_DEFAULT_TIMEOUT_SECONDS: Final[float] = 10.0
_RETRYABLE_CLIENT_STATUSES: Final[frozenset[int]] = frozenset({401, 403, 408, 429})
_CODE_PATTERN: Final = re.compile(r"[a-z0-9_]{1,64}")
_HTTP_401: Final[int] = 401

#: The runner names MEHO registers. Such a name is one plain part of an
#: address; ``.`` and ``..`` match too, and are refused on their own.
_RUNNER_NAME_PATTERN: Final = re.compile(r"[A-Za-z0-9_.-]+")

#: :attr:`RunnerClientError.code` when the effect records do not continue the
#: chain MEHO has for this runner.
EFFECT_CHAIN_TAMPER: Final[str] = "effect_chain_tamper"

#: The refusal codes of a command report, by the HTTP status MEHO sends them with.
_COMMAND_REFUSALS: Final[dict[int, frozenset[str]]] = {
    404: frozenset({_COMMAND_UNKNOWN}),
    409: frozenset({_COMMAND_ALREADY_CONSUMED, EFFECT_CHAIN_TAMPER}),
}


class RunnerClientError(RuntimeError):
    """A fetch or post failed (transport error or non-success status).

    The tick loop catches this and reuses the cached assignment (fetch)
    or spools the batch (post) — a down uplink is an expected condition,
    not a crash.

    ``status_code`` is the HTTP status MEHO answered with, and ``code`` is the
    short machine code of the answer (never its free text). Both are ``None``
    for a failure without an answer, such as a lost connection.
    """

    def __init__(
        self, message: str, *, status_code: int | None = None, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code

    @property
    def is_permanent(self) -> bool:
        """True when MEHO answered with a client error that a retry does not change.

        A login problem (401, 403), a time-out (408) and a rate limit (429)
        can pass, so they are not permanent. Neither is a wire version refusal.
        """
        status = self.status_code
        return (
            status is not None
            and 400 <= status < 500
            and status not in _RETRYABLE_CLIENT_STATUSES
            and not isinstance(self, RunnerWireVersionMismatchError)
        )


class RunnerWireVersionMismatchError(RunnerClientError):
    """Central refused the call because the runner speaks another wire version.

    The message is central's refusal text and names both versions. The tick
    loop logs it and runs no work, because it cannot read central's work
    correctly. A subclass of :class:`RunnerClientError`, so a refused result
    batch is still spooled like any failed post.
    """


def _raise_for_wire_version_mismatch(resp: httpx.Response) -> None:
    """Raise :class:`RunnerWireVersionMismatchError` on central's version refusal."""
    if resp.status_code != httpx.codes.CONFLICT:
        return
    try:
        body = resp.json()
    except ValueError:
        return
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, str) and detail.startswith(wire.WIRE_VERSION_MISMATCH):
        raise RunnerWireVersionMismatchError(detail)


class _ProviderAuth(httpx.Auth):
    """Sends the provider's current token; after a ``401`` it gets a new one and tries once more."""

    def __init__(self, provider: SignedJwtTokenProvider) -> None:
        self._provider = provider

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        request.headers["Authorization"] = f"Bearer {await self._provider.get_token()}"
        response = yield request
        if response.status_code == _HTTP_401:
            request.headers["Authorization"] = f"Bearer {await self._provider.refresh()}"
            yield request


class _AssignmentUnchanged:
    """Singleton sentinel: central answered ``304`` — keep the cache."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "ASSIGNMENT_UNCHANGED"


#: Returned by :meth:`RunnerClient.fetch_assignment` on a ``304`` so the
#: caller keeps its currently-cached assignment without treating the
#: unchanged response as an error.
ASSIGNMENT_UNCHANGED: Final[_AssignmentUnchanged] = _AssignmentUnchanged()


class RunnerClient:
    """Async HTTP client for the runner's poll/report calls."""

    def __init__(
        self,
        *,
        central_url: str,
        runner_id: str,
        token: str | None = None,
        token_provider: SignedJwtTokenProvider | None = None,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if (token is None) == (token_provider is None):
            raise ValueError("give either a fixed token or a token provider")
        self._runner_id = runner_id
        headers = {
            wire.WIRE_VERSION_HEADER: wire.SCHEMA_VERSION,
            PACKAGE_SET_HEADER: local_package_set().digest,
            wire.FEATURES_HEADER: wire.FEATURE_SCHEDULED_CHECKS,
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=central_url.rstrip("/"),
            headers=headers,
            auth=_ProviderAuth(token_provider) if token_provider is not None else None,
            timeout=httpx.Timeout(timeout),
            transport=transport,
            trust_env=token_provider is None or uses_proxy_settings(central_url),
        )

    async def __aenter__(self) -> RunnerClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch_assignment(
        self, known_version: str | None
    ) -> RunnerAssignment | _AssignmentUnchanged:
        """Fetch the runner's assignment; ``304`` yields the unchanged sentinel."""
        params = {"runner": self._runner_id}
        if known_version is not None:
            params["known_version"] = known_version
        try:
            resp = await self._client.get(_ASSIGNMENT_PATH, params=params)
        except (httpx.HTTPError, RunnerLoginError) as exc:
            raise RunnerClientError(f"assignment fetch failed: {exc!r}") from exc
        if resp.status_code == httpx.codes.NOT_MODIFIED:
            return ASSIGNMENT_UNCHANGED
        _raise_for_wire_version_mismatch(resp)
        if resp.status_code != httpx.codes.OK:
            raise RunnerClientError(f"assignment fetch returned status {resp.status_code}")
        try:
            return RunnerAssignment.model_validate(resp.json())
        except ValueError as exc:
            raise RunnerClientError(f"assignment payload invalid: {error_text(exc)}") from exc

    async def post_results(self, batch: RunnerResultBatch) -> list[RefusedResult]:
        """POST a result batch and return the results MEHO refused.

        Raises :class:`RunnerClientError` on failure. An answer without a
        readable ``refused`` list counts as no refused result.
        """
        try:
            resp = await self._client.post(_RESULTS_PATH, json=batch.model_dump(mode="json"))
        except (httpx.HTTPError, RunnerLoginError) as exc:
            raise RunnerClientError(f"results post failed: {exc!r}") from exc
        _raise_for_wire_version_mismatch(resp)
        if not resp.is_success:
            raise RunnerClientError(
                f"results post returned status {resp.status_code}",
                status_code=resp.status_code,
                code=_code_of(resp),
            )
        return _refused_of(resp)

    async def fetch_next_command(self, wait_seconds: int) -> GatewayCommandEnvelope | None:
        """Ask for the next gateway command; ``None`` when none came within *wait_seconds*."""
        try:
            resp = await self._client.get(
                self._gateway_path("next"),
                params={"wait": wait_seconds},
                timeout=wait_seconds + _DEFAULT_TIMEOUT_SECONDS,
            )
        except (httpx.HTTPError, RunnerLoginError) as exc:
            raise RunnerClientError(f"command fetch failed: {exc!r}") from exc
        if resp.status_code == httpx.codes.NO_CONTENT:
            return None
        _raise_for_wire_version_mismatch(resp)
        if resp.status_code != httpx.codes.OK:
            raise RunnerClientError(
                f"command fetch returned status {resp.status_code}", status_code=resp.status_code
            )
        try:
            return GatewayCommandEnvelope.model_validate(resp.json())
        except ValueError as exc:
            raise RunnerClientError(f"command payload invalid: {error_text(exc)}") from exc

    async def post_command_result(self, body: GatewayResultBody) -> None:
        """Report one command result. Returns when MEHO has it, also from an earlier try.

        Only a 200 that names this command counts. Any other answer, such as
        the page of a proxy, raises, so the caller keeps the result.
        """
        try:
            resp = await self._client.post(
                self._gateway_path("result"), json=body.model_dump(mode="json")
            )
        except (httpx.HTTPError, RunnerLoginError) as exc:
            raise RunnerClientError(f"command result post failed: {exc!r}") from exc
        _raise_for_wire_version_mismatch(resp)
        code = _command_refusal_code(resp)
        if code == _COMMAND_ALREADY_CONSUMED:
            return
        if resp.status_code == httpx.codes.OK:
            try:
                ack = GatewayResultAck.model_validate(resp.json())
            except ValueError as exc:
                raise RunnerClientError(
                    "command result post got an unreadable answer", status_code=resp.status_code
                ) from exc
            if ack.command_id == body.command_id:
                return
            raise RunnerClientError(
                "command result post got the answer of another command",
                status_code=resp.status_code,
            )
        raise RunnerClientError(
            f"command result post returned status {resp.status_code} ({code or 'no code'})",
            status_code=resp.status_code,
            code=code,
        )

    async def post_effect_records(self, records: list[EffectAuditRecord]) -> None:
        """Send effect records that no result report carried. Returns when MEHO has them all.

        Only a 200 that names the last of *records* counts. Any other answer
        raises, so the caller keeps them.
        """
        body = GatewayEffectsBody(effect_records=records)
        try:
            resp = await self._client.post(
                self._gateway_path("effects"), json=body.model_dump(mode="json")
            )
        except (httpx.HTTPError, RunnerLoginError) as exc:
            raise RunnerClientError(f"effect record post failed: {exc!r}") from exc
        _raise_for_wire_version_mismatch(resp)
        if resp.status_code != httpx.codes.OK:
            code = _command_refusal_code(resp)
            raise RunnerClientError(
                f"effect record post returned status {resp.status_code} ({code or 'no code'})",
                status_code=resp.status_code,
                code=code,
            )
        try:
            ack = GatewayEffectsAck.model_validate(resp.json())
        except ValueError as exc:
            raise RunnerClientError(
                "effect record post got an unreadable answer", status_code=resp.status_code
            ) from exc
        if ack.last_seq != records[-1].seq:
            raise RunnerClientError(
                "effect record post got the answer of other records", status_code=resp.status_code
            )

    def _gateway_path(self, call: str) -> str:
        """The address of a gateway call. Raises when the runner name could change the path."""
        name = self._runner_id
        if name in (".", "..") or _RUNNER_NAME_PATTERN.fullmatch(name) is None:
            raise RunnerClientError(
                "the runner name may hold only letters, digits, '-', '_' and '.', "
                "and may not be '.' or '..'"
            )
        return f"/api/v1/gateway/{quote(name, safe='')}/{call}"


def _command_refusal_code(resp: httpx.Response) -> str | None:
    """The refusal code of a command report: the part of ``detail`` before a colon, or ``None``.

    Only a code this module knows is returned, never the text MEHO sent, and
    only with the HTTP status MEHO sends it with. A 404 of a proxy has none,
    so it is not read as an unknown command.
    """
    known = _COMMAND_REFUSALS.get(resp.status_code)
    if known is None:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    code = detail.partition(":")[0] if isinstance(detail, str) else None
    return code if code in known else None


def _refused_of(resp: httpx.Response) -> list[RefusedResult]:
    """The ``refused`` list of a result-batch answer, or an empty list."""
    try:
        body = resp.json()
        refused = body.get("refused") if isinstance(body, dict) else None
        return [RefusedResult.model_validate(entry) for entry in refused or []]
    except ValueError:
        return []


def _code_of(resp: httpx.Response) -> str | None:
    """The short machine code of an error answer, or ``None``.

    Reads ``detail.code`` or the ``type`` of the first ``detail`` entry. Free
    text is never returned: a value that is not a short code is dropped.
    """
    try:
        body = resp.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    code: object = None
    if isinstance(detail, dict):
        code = detail.get("code")
    elif isinstance(detail, list) and detail and isinstance(detail[0], dict):
        code = detail[0].get("type")
    if isinstance(code, str) and _CODE_PATTERN.fullmatch(code):
        return code
    return None
