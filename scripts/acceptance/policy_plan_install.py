# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""How ``policy_plan_e2e.py`` talks to a running install of MEHO.

Three ways in, each with one login's token: REST (``/api/v1/...``), MCP
(``/mcp``, the tools ``call_operation`` and ``preview_operation``), and the
``meho`` command line. Every text that leaves this module goes through
:class:`Hider` first, so no token, password or other secret value is ever
printed or written. No HTTP call follows a redirect: the answer is the
redirect itself, so a token never goes to another address.

A login with a refresh token renews its token during the run (:class:`Key`).

HTTPS trusts the system's CA list, or only the CA of ``ca_file`` in the
stand-in file. A call that gets no HTTP answer says why in plain words
(:func:`_fault`): the certificate is not trusted, the connection was refused,
or it timed out.
"""

from __future__ import annotations

import functools
import http.client
import json
import os
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

#: How long one request may take, in seconds.
TIMEOUT = 60

MCP_PROTOCOL = "2025-06-18"

#: The fixed sentences of a command line step that failed. No text of the
#: command line's own error goes into a result.
CLI_FAILED = "the meho command line ended with an error"
CLI_NOT_RUN = "the meho command line did not start or did not end in time"

#: The answer of a call, a preview and explain, in the words of the plan.
_ANSWER_WORDS = {
    "ok": "run",
    "awaiting_approval": "wait",
    "denied": "refused",
    "auto-execute": "run",
    "needs-approval": "wait",
    "deny": "refused",
    "run": "run",
    "wait": "wait",
}


def answer_word(value: Any) -> str:
    """``run``, ``wait`` or ``refused`` for MEHO's word *value*; else the value itself."""
    if not isinstance(value, str) or not value:
        return "no answer"
    return _ANSWER_WORDS.get(value, value)


class SecretLeftError(RuntimeError):
    """A text still holds a secret value after hiding."""


class Hider:
    """Hides every secret value it knows in a text."""

    def __init__(self) -> None:
        self._secrets: list[str] = []

    def add(self, value: str | None) -> None:
        """Hide *value* from now on. Short values are hidden too."""
        if value and value not in self._secrets:
            self._secrets.append(value)
            self._secrets.sort(key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def hide(self, value: Any) -> Any:
        """*value* with every secret hidden in each text it holds, before it is encoded."""
        if isinstance(value, str):
            return self(value)
        if isinstance(value, dict):
            return {self(str(k)): self.hide(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self.hide(v) for v in value]
        return value

    def safe(self, text: str) -> str:
        """*text* hidden; raises :class:`SecretLeftError` if a secret is still in it.

        It looks for each secret as it is, in each form that JSON writes it, and
        in the form that Python writes it.
        """
        text = self(text)
        for secret in self._secrets:
            forms = {secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]}
            forms.add(repr(secret)[1:-1])
            if any(form in text for form in forms):
                raise SecretLeftError("a secret value is still in the text after hiding")
        return text


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect: urllib then gives the 3xx answer as an error."""

    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


@functools.cache
def opener(ca_file: str | None = None) -> urllib.request.OpenerDirector:
    """The opener of the runner's HTTP calls. It follows no redirect.

    With *ca_file*, HTTPS trusts only the CA in that PEM file; without it,
    the system's CA list.
    """
    if ca_file is None:
        return urllib.request.build_opener(_NoRedirect)
    context = ssl.create_default_context(cafile=ca_file)
    return urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))


#: The clock of :class:`Key`, in seconds. A test may replace it.
_now = time.monotonic


def _fault(exc: BaseException) -> str:
    """Why a call got no full answer, in plain words; else only the kind of fault.

    The words come from this module and from the local TLS check, never from
    the text of an answer.
    """
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if not isinstance(reason, BaseException):
        reason = exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        why = reason.verify_message or "certificate verify failed"
        return f"the server's certificate is not trusted: {why}"
    if isinstance(reason, ssl.SSLError):
        return f"the TLS connection failed: {reason.reason or type(reason).__name__}"
    if isinstance(reason, ConnectionRefusedError):
        return "the connection was refused"
    if isinstance(reason, TimeoutError):
        return f"the connection timed out after {TIMEOUT} seconds"
    return type(reason).__name__


def _open(
    request: urllib.request.Request, ca_file: str | None = None
) -> tuple[int, dict[str, str], bytes, str]:
    """Send *request*: the HTTP code (0 when there was none), headers, body, why it failed."""
    try:
        with opener(ca_file).open(request, timeout=TIMEOUT) as answer:
            return answer.status, dict(answer.headers.items()), answer.read(), ""
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                return exc.code, dict(exc.headers.items()), exc.read(), ""
            except (OSError, ValueError, http.client.HTTPException) as fault:
                # The body broke off, but the HTTP code came: keep it, so a 401 stays a 401.
                return exc.code, {}, b"", _fault(fault)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        # A broken answer is no answer. Only why is kept, never a text of the answer.
        return 0, {}, b"", _fault(exc)


def reach(url: str, ca_file: str | None = None) -> str:
    """Empty when *url* gives any HTTP answer to a HEAD request; else why not.

    It sends no token and no body, so it changes nothing.
    """
    code, _, _, why = _open(urllib.request.Request(url, method="HEAD"), ca_file)
    return "" if code else why


class RenewalError(RuntimeError):
    """The token of a login could not be renewed. Its text holds no value of an answer."""


@dataclass(frozen=True)
class Renewal:
    """Where a login renews its token: the token address and the client name of the install.

    *ca_file*: the CA that HTTPS trusts at the token address (None: the system's CA list).
    """

    token_url: str
    client_id: str
    ca_file: str | None = None


class Key:
    """The token of one login. With a refresh token, it renews the token during the run.

    The life of the token from the environment is not known, so a login with
    a refresh token renews at its first use. It renews again when half of the
    new token's life (``expires_in``) has passed, and once more when MEHO
    answers HTTP 401 (:meth:`Install.rest`). It asks the token address with a
    form (the refresh token grant of OAuth 2.0, RFC 6749 section 6), never in
    the address. Each token and refresh token it gets is hidden first.
    """

    def __init__(
        self,
        name: str,
        token: str,
        hider: Hider,
        refresh: str | None = None,
        renewal: Renewal | None = None,
    ) -> None:
        self.name = name
        self._token = token
        self._refresh = refresh
        self._renewal = renewal if refresh else None
        self._hider = hider
        #: When the next renewal is due; None: only on HTTP 401.
        self._renew_at: float | None = 0.0 if self._renewal else None
        self.renewals = 0
        #: A due renewal that fails keeps the token in hand (:meth:`keep_token_on_failure`).
        self._keep_on_failure = False
        #: Why a due renewal failed while the token in hand was kept (None: none failed).
        self.failed_renewal: RenewalError | None = None

    @property
    def can_renew(self) -> bool:
        return self._renewal is not None

    def token(self) -> str:
        """The token to send now; renewed first when its renewal is due."""
        if self._renew_at is not None and _now() >= self._renew_at:
            try:
                self.renew()
            except RenewalError as exc:
                if not self._keep_on_failure:
                    raise
                self.failed_renewal = exc
                self._renew_at = None
        return self._token

    def keep_token_on_failure(self) -> None:
        """From now on, a due renewal that fails keeps the token in hand, which may still work.

        The error is kept in :attr:`failed_renewal`. Later calls renew only
        when MEHO answers HTTP 401.
        """
        self._keep_on_failure = True

    def renew_only_on_401(self) -> None:
        """Send the token in hand from now on; renew it only when MEHO answers HTTP 401."""
        self._renew_at = None

    def renew(self) -> None:
        """Get a new token, or raise :class:`RenewalError`."""
        if self._renewal is None or self._refresh is None:
            raise RenewalError(f"the login {self.name} has no refresh token")
        form = {
            "grant_type": "refresh_token",
            "refresh_token": self._refresh,
            "client_id": self._renewal.client_id,
        }
        request = urllib.request.Request(
            self._renewal.token_url,
            data=urllib.parse.urlencode(form).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        code, _, raw, why = _open(request, self._renewal.ca_file)
        body = _json(raw)
        token = body.get("access_token") if isinstance(body, dict) else None
        if code != 200 or not isinstance(token, str) or not token:
            answer = f"HTTP {code}" if code else f"no answer: {why}"
            raise RenewalError(
                f"the token of the login {self.name} could not be renewed ({answer})"
            )
        self._hider.add(token)
        refresh = body.get("refresh_token")
        if isinstance(refresh, str) and refresh:
            # The token address may give a new refresh token with each renewal.
            self._hider.add(refresh)
            self._refresh = refresh
        self._token = token
        life = body.get("expires_in")
        good_life = isinstance(life, int | float) and not isinstance(life, bool) and life > 0
        self._renew_at = _now() + life / 2 if good_life else None
        self.renewals += 1


@dataclass
class Reply:
    """One answer: the HTTP status (0 when there was none), JSON body, and truncation flag."""

    code: int
    body: Any = None
    error: str = ""
    more_results: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 200 and isinstance(self.body, dict)


@dataclass
class Install:
    """One running install, at *url*. HTTPS trusts the CA of *ca_file*, when given."""

    url: str
    hider: Hider
    run_ref: str
    cli: str | None = None
    tenant: str | None = None
    ca_file: str | None = None
    _sessions: dict[str, str] = field(default_factory=dict)

    # --- REST ---------------------------------------------------------------

    def rest(
        self,
        method: str,
        path: str,
        token: str | Key,
        body: Any = None,
        work_ref: str | None = None,
    ) -> Reply:
        """One REST call with *token*. Never raises for an HTTP or network fault.

        Raises :class:`RenewalError` when the token of a :class:`Key` is due
        for renewal, or answered HTTP 401, and cannot be renewed.
        """

        def send(value: str) -> Reply:
            headers = {"Authorization": f"Bearer {value}", "Accept": "application/json"}
            if self.tenant:
                headers["Meho-Tenant"] = self.tenant
            if work_ref:
                headers["Meho-Work-Ref"] = work_ref
            code, answer_headers, raw, error = self._send(method, path, headers, body)
            more_results = any(
                k.lower() == "x-meho-more-results" and v.strip().lower() == "true"
                for k, v in answer_headers.items()
            )
            return Reply(code, _json(raw), error, more_results=more_results)

        return _signed_in(token, send)

    def _send(
        self, method: str, path: str, headers: dict[str, str], body: Any
    ) -> tuple[int, dict[str, str], bytes, str]:
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers = {**headers, "Content-Type": "application/json"}
        request = urllib.request.Request(
            self.url.rstrip("/") + path, data=data, headers=headers, method=method
        )
        return _open(request, self.ca_file)

    # --- MCP ----------------------------------------------------------------

    def mcp(self, token: str | Key, tool: str, arguments: dict[str, Any], work_ref: str) -> Reply:
        """One MCP ``tools/call``; the body of the reply is the tool's result.

        A renewed token starts its own MCP session. When a step of the start
        fails, the reply holds why, and the next call starts a session.

        A :class:`Key` that can renew renews once when MEHO answers the
        ``tools/call`` with HTTP 401, and sends it once more. Each start of a
        session has one more try of its own (:meth:`_mcp_ready`): it does not
        use up the one of the ``tools/call``.
        """

        def send(value: str) -> Reply:
            session, failed = self._mcp_session(value)
            if failed:
                return failed
            headers = self._mcp_headers(value, work_ref)
            if session:
                headers["Mcp-Session-Id"] = session
            message = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
            code, answer_headers, raw, error = self._send("POST", "/mcp", headers, message)
            envelope = _mcp_message(raw, answer_headers)
            return Reply(code, _tool_result(envelope), error)

        if isinstance(token, str):
            return send(token)
        value, failed = self._mcp_ready(token)
        if failed is not None:
            return failed
        reply = send(value)
        if reply.code == 401 and token.can_renew:
            token.renew()
            value, failed = self._mcp_ready(token)
            if failed is not None:
                return failed
            reply = send(value)
        return reply

    def _mcp_ready(self, key: Key) -> tuple[str, Reply | None]:
        """The token of *key* with its MCP session open; or the reply of the start that failed.

        A start that MEHO answers with HTTP 401 gets a new token and one more
        try of its own.
        """
        value = key.token()
        failed = self.mcp_open(value)
        if failed is not None and failed.code == 401 and key.can_renew:
            key.renew()
            value = key.token()
            failed = self.mcp_open(value)
        return value, failed

    def mcp_open(self, token: str) -> Reply | None:
        """Open the MCP session of *token* now; the reply of the step that failed, else None.

        The session is kept, so the next :meth:`mcp` call with *token* sends
        only its ``tools/call``.
        """
        return self._mcp_session(token)[1]

    def _mcp_headers(self, token: str, work_ref: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL,
            "Meho-Work-Ref": work_ref,
        }
        if self.tenant:
            headers["Meho-Tenant"] = self.tenant
        return headers

    def _mcp_session(self, token: str) -> tuple[str, Reply | None]:
        """The MCP session of *token*, or the reply of the step of its start that failed.

        A session is kept only when MEHO answered ``initialize`` with an MCP
        result and took ``notifications/initialized``.
        """
        if token in self._sessions:
            return self._sessions[token], None
        headers = self._mcp_headers(token, f"{self.run_ref}-mcp-start")
        start = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "policy-plan-e2e", "version": "1"},
            },
        }
        code, answer_headers, raw, why = self._send("POST", "/mcp", headers, start)
        envelope = _mcp_message(raw, answer_headers)
        if code != 200 or not isinstance(envelope, dict) or "result" not in envelope:
            return "", Reply(code, None, why or _start_failed(envelope))
        session = next((v for k, v in answer_headers.items() if k.lower() == "mcp-session-id"), "")
        if session:
            headers["Mcp-Session-Id"] = session
            done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            code, _, _, why = self._send("POST", "/mcp", headers, done)
            if code not in (200, 202):
                return "", Reply(code, None, why or _start_failed(None))
        self._sessions[token] = session
        return session, None

    # --- The meho command line ------------------------------------------------

    def explain(self, args: list[str]) -> Reply:
        """``meho policy explain ARGS --json`` at this install, in the tenant of the stand-in file.

        Reply(0) without a command line. The command line takes the tenant from
        ``MEHO_TENANT``. With *ca_file*, ``SSL_CERT_FILE`` names that CA: the
        meho command line trusts the CA file that variable names on Linux.
        """
        if not self.cli:
            return Reply(0, None, "no command line")
        command = [self.cli, "policy", "explain", *args, "--json", "--backplane", self.url]
        extra = {"MEHO_TENANT": self.tenant, "SSL_CERT_FILE": self.ca_file}
        env = {**os.environ, **{k: v for k, v in extra.items() if v}}
        try:
            done = subprocess.run(
                command, capture_output=True, text=True, timeout=TIMEOUT, check=False, env=env
            )
        except (OSError, subprocess.TimeoutExpired):
            # No text of the fault: it may hold a value of the answer.
            return Reply(0, None, CLI_NOT_RUN)
        if done.returncode != 0:
            # Only the exit code: the command line's error text may hold a value.
            return Reply(0, None, f"{CLI_FAILED} (exit code {done.returncode})")
        return Reply(200, _json(done.stdout.encode()))


def _signed_in(token: str | Key, send: Callable[[str], Reply]) -> Reply:
    """*send* with the token; a :class:`Key` that can renew renews once on HTTP 401."""
    if isinstance(token, str):
        return send(token)
    reply = send(token.token())
    if reply.code == 401 and token.can_renew:
        token.renew()
        reply = send(token.token())
    return reply


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _mcp_message(raw: bytes, headers: dict[str, str]) -> Any:
    """The JSON-RPC message of an MCP answer, as JSON or as server-sent events."""
    kind = next((v for k, v in headers.items() if k.lower() == "content-type"), "")
    if "text/event-stream" not in kind:
        return _json(raw)
    message = None
    for line in raw.decode("utf-8", "replace").splitlines():
        if line.startswith("data:"):
            message = _json(line[5:].strip().encode()) or message
    return message


def _start_failed(envelope: Any) -> str:
    """Why the MCP session did not start; only the JSON-RPC error code, never its text."""
    error = envelope.get("error") if isinstance(envelope, dict) else None
    number = error.get("code") if isinstance(error, dict) else None
    if isinstance(number, int) and not isinstance(number, bool):
        return f"the MCP session did not start: JSON-RPC error {number}"
    return "the MCP session did not start"


def _tool_result(envelope: Any) -> Any:
    if not isinstance(envelope, dict) or not isinstance(envelope.get("result"), dict):
        return None
    result = envelope["result"]
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for part in result.get("content") or []:
        if isinstance(part, dict) and part.get("type") == "text":
            found = _json(str(part.get("text", "")).encode())
            if isinstance(found, dict):
                return found
    return None


def quote(path_part: str) -> str:
    """*path_part* made safe for one part of a URL path."""
    return urllib.parse.quote(path_part, safe="")
