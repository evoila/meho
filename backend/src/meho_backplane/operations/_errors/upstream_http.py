# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Results for the vendor's HTTP 403, 410 and 422 answers, with the
vendor's own fault text.

Part of :mod:`meho_backplane.operations._errors`.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from kubernetes_asyncio.client.exceptions import ApiException

from meho_backplane.connectors import OperationResult
from meho_backplane.connectors._shared.k8s_api_error import (
    kubernetes_status_message,
    kubernetes_status_reason,
)
from meho_backplane.connectors._shared.soap_fault import parse_soap_fault, soap_fault_of
from meho_backplane.connectors.base import (
    ConnectorOwnMessage,
)
from meho_backplane.operations._errors.common import (
    _UPSTREAM_MESSAGE_CAP,
    UPSTREAM_SAID,
    _sanitize_free_text,
)

#: GitHub returns the accepted/required fine-grained permissions on an App
#: or fine-grained-PAT 403 via this header, and the granted classic-OAuth
#: scopes via ``x-oauth-scopes``. They are echoed verbatim (when present)
#: so an operator/agent can read the missing grant off the structured
#: error instead of re-issuing the call to inspect raw headers. Matched
#: case-insensitively through :class:`httpx.Headers`.
_HTTP_403_ECHOED_HEADERS: tuple[str, ...] = (
    "X-Accepted-GitHub-Permissions",
    "x-oauth-scopes",
)


def _replace_literal(text: str, literal: str | None) -> str:
    """Replace *literal* and escaped variants with ``"the target's secret"``."""
    if not literal or not text:
        return text
    import html
    import json
    from urllib.parse import quote as url_quote
    from urllib.parse import unquote as url_unquote

    json_inner = json.dumps(literal)[1:-1]
    repr_full = repr(literal)
    repr_inner = repr_full[1:-1]
    html_quoted = html.escape(literal, quote=True)
    html_unquoted = html.escape(literal, quote=False)
    xml_apos = html_unquoted.replace("'", "&apos;").replace('"', "&quot;")
    variants = sorted(
        {
            literal,
            repr_full,
            repr_inner,
            json_inner,
            json_inner.replace("/", r"\/"),
            literal.replace("/", r"\/"),
            literal.replace("/", r"\u002f"),
            literal.replace("/", r"\u002F"),
            html_quoted,
            html_unquoted,
            xml_apos,
            url_quote(literal, safe=""),
            url_quote(literal, safe="/"),
        },
        key=len,
        reverse=True,
    )

    # Match any per-slash mix of `/`, `\/` (or `\\/`), and `\u002f`/`\u002F`
    # so partial escaping (e.g. `tenants\/t1/canary-99`) is never left behind.
    slash_pattern = (
        re.compile(r"(?:\\+/|\\u002[fF]|/)".join(re.escape(part) for part in literal.split("/")))
        if "/" in literal
        else None
    )

    def _strip_variants(value: str) -> str:
        for variant in variants:
            if variant:
                value = value.replace(variant, "the target's secret")
        if slash_pattern is not None:
            value = slash_pattern.sub("the target's secret", value)
        return value

    def _contains_literal(candidate: str) -> bool:
        return literal in candidate or (
            slash_pattern is not None and slash_pattern.search(candidate) is not None
        )

    def _decode_once(value: str) -> str:
        if r"\u" in value:
            value = re.sub(
                r"\\u([0-9a-fA-F]{4})",
                lambda m: chr(int(m.group(1), 16)),
                value,
            )
        if "&" in value:
            value = html.unescape(value)
        if "%" in value:
            value = url_unquote(value)
        return value

    out = _strip_variants(text)
    # Normalize combined JSON \uXXXX, HTML/XML entity, and URL-encoding layers
    # iteratively until fixed point (e.g. double HTML-escaped &amp;amp; or
    # URL-encoded HTML entities %26amp%3B). Fail closed if normalization does
    # not converge within the bounded pass limit.
    decoded = out
    for _ in range(5):
        step = _decode_once(decoded)
        if step == decoded:
            break
        decoded = step
        if _contains_literal(decoded):
            out = _strip_variants(decoded)
            decoded = out
    else:
        if _decode_once(decoded) != decoded:
            return "the target's secret"
    return out


def _replace_in_json(obj: Any, literal: str) -> Any:
    if isinstance(obj, str):
        return _replace_literal(obj, literal)
    if isinstance(obj, dict):
        return {
            _replace_literal(str(k), literal): _replace_in_json(v, literal) for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_replace_in_json(item, literal) for item in obj]
    return obj


def _http_upstream_message(
    response: httpx.Response, *, redact_literal: str | None = None
) -> str | None:
    """Best-effort extraction of the upstream's human error message.

    GitHub (and most REST APIs that bother) returns a JSON body with a
    top-level ``message`` (``"Resource not accessible by integration"``
    on a 403, ``"Validation Failed"`` on a 422); that is the single most
    useful line for diagnosis, so it is preferred when the body parses as
    a JSON object carrying a string ``message``. Bodies that are not
    JSON, or JSON without a usable ``message``, fall back to the capped
    raw text. ``None`` only when the body is empty. Either branch runs
    through :func:`_sanitize_free_text` -- Tier-1 redaction plus the
    :data:`_UPSTREAM_MESSAGE_CAP` (2 KB, #3567) -- so credential-bearing
    upstream text never reaches the envelope in cleartext. Shared by
    the 403 / 422 / auth-failed builders (the body shape is identical
    across GitHub's 4xx responses).

    Defence in depth: a response raised from inside an ``httpx`` streaming
    context before its body was read (e.g. ``raise_for_status()`` under a
    ``client.stream(...)``) is **unread, then closed**, so ``.json()`` /
    ``.text`` raise :exc:`httpx.ResponseNotRead` / :exc:`httpx.StreamClosed`
    (subclasses of :exc:`httpx.StreamError`, a ``RuntimeError`` -- neither a
    ``ValueError``/``UnicodeDecodeError`` nor an ``httpx.HTTPError``). Those
    are caught here and treated as "no extractable body" (``None``) rather than
    allowed to escape and break the dispatcher's never-raises contract. The
    callers that reach an unread streamed response should still turn it into a
    clean error before it gets here (the guest file-transfer GET does), but the
    guard keeps this helper total for every arm that shares it.
    """
    try:
        body = response.json()
    except (ValueError, UnicodeDecodeError):
        body = None
    except httpx.StreamError:
        return None
    if isinstance(body, dict):
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            return _sanitize_free_text(
                _replace_literal(message, redact_literal), cap=_UPSTREAM_MESSAGE_CAP
            )
    if body is not None and redact_literal:
        import json

        cleaned_body = _replace_in_json(body, redact_literal)
        return _sanitize_free_text(
            json.dumps(cleaned_body, ensure_ascii=False), cap=_UPSTREAM_MESSAGE_CAP
        )
    try:
        text = (response.text or "").strip()
    except httpx.StreamError:
        return None
    if not text:
        return None
    return _sanitize_free_text(_replace_literal(text, redact_literal), cap=_UPSTREAM_MESSAGE_CAP)


def _vi_json_fault(response: httpx.Response) -> tuple[str, str | None] | None:
    """``(_typeName, faultstring)`` of a VI/JSON vim fault body, else ``None``.

    vCenter's VI/JSON API returns a vim fault as a JSON object whose
    ``_typeName`` names the fault class (``NotAuthenticated``,
    ``InvalidLogin``, ...) next to a ``faultstring``. It has no top-level
    ``message`` key, so :func:`_http_upstream_message` only sees it as raw
    text.
    """
    try:
        body = response.json()
    except (ValueError, UnicodeDecodeError, httpx.StreamError):
        return None
    if not isinstance(body, dict):
        return None
    fault_type = body.get("_typeName")
    if not isinstance(fault_type, str) or not fault_type.strip():
        return None
    faultstring = body.get("faultstring")
    if not isinstance(faultstring, str) or not faultstring.strip():
        faultstring = None
    return fault_type, faultstring


def _soap_fault(text: str) -> tuple[str | None, str | None] | None:
    """``(fault_type, faultstring)`` of a SOAP ``<soapenv:Fault>`` body, else ``None``."""
    try:
        fault = parse_soap_fault(text)
    except Exception:  # never raise on the error path (e.g. a defusedxml refusal)
        return None
    if fault is None or (fault.fault_type is None and fault.faultstring is None):
        return None
    return fault.fault_type, fault.faultstring


def _http_upstream_fault(
    response: httpx.Response, *, redact_literal: str | None = None
) -> dict[str, str | None] | None:
    """Structured ``{type, faultstring}`` of an upstream vim fault body (#3567).

    Two body shapes are recognised: a VI/JSON fault from vCenter
    (``{"_typeName": ..., "faultstring": ...}``) and a SOAP
    ``<soapenv:Fault>`` from the ESXi / vim25 SOAP path (parsed by
    :func:`~meho_backplane.connectors._shared.soap_fault.parse_soap_fault`).
    Any other body yields ``None``. The fault type is the most useful field
    for triage (``NotAuthenticated`` vs ``InvalidLogin`` vs
    ``InvalidArgument``), so it gets its own field instead of being buried in
    the capped ``upstream_message`` text. Both values are Tier-1-redacted,
    then capped, like every other free-text field here. Never raises.
    """
    try:
        text = (response.text or "").strip()
    except httpx.StreamError:
        return None
    if not text:
        return None
    parsed = _soap_fault(text) if text.startswith("<") else _vi_json_fault(response)
    if parsed is None:
        return None
    return _upstream_fault_fields(*parsed, redact_literal=redact_literal)


def _upstream_fault_fields(
    fault_type: str | None,
    faultstring: str | None,
    *,
    redact_literal: str | None = None,
) -> dict[str, str | None]:
    """Redact, then cap, the two ``upstream_fault`` fields (type at 256, text at 2 KB)."""
    return {
        "type": (
            _sanitize_free_text(_replace_literal(fault_type, redact_literal))
            if fault_type is not None
            else None
        ),
        "faultstring": (
            _sanitize_free_text(
                _replace_literal(faultstring, redact_literal), cap=_UPSTREAM_MESSAGE_CAP
            )
            if faultstring is not None
            else None
        ),
    }


def _add_upstream_fault(
    extras: dict[str, Any],
    response: httpx.Response,
    *,
    redact_literal: str | None = None,
) -> None:
    """Set ``extras["upstream_fault"]`` when the upstream body is a vim fault.

    The key is added only when a fault was found, so envelopes from other
    upstreams keep their exact shape.
    """
    fault = _http_upstream_fault(response, redact_literal=redact_literal)
    if fault is not None:
        extras["upstream_fault"] = fault


def _add_attached_upstream_fault(
    extras: dict[str, Any],
    exc: BaseException,
    *,
    redact_literal: str | None = None,
) -> None:
    """Set ``extras["upstream_fault"]`` from a SOAP fault stored on *exc* (#3567).

    On the ESXi SOAP path the connector parses the fault itself and raises a
    plain :exc:`RuntimeError` or a ``ConnectorAuthError`` with the parsed fault
    attached (:func:`~meho_backplane.connectors._shared.soap_fault.attach_soap_fault`).
    No :exc:`httpx.HTTPStatusError` reaches the builders there, so this reads the
    attached fault instead. Same redact-then-cap steps as the HTTP case. Does
    nothing when no fault is attached, or when the key is already set.
    """
    if "upstream_fault" in extras:
        return
    fault = soap_fault_of(exc)
    if fault is None or (fault.fault_type is None and fault.faultstring is None):
        return
    extras["upstream_fault"] = _upstream_fault_fields(
        fault.fault_type, fault.faultstring, redact_literal=redact_literal
    )


def _http_validation_errors(response: httpx.Response) -> list[Any]:
    """Extract the GitHub-style ``errors[]`` validation array from a 422 body.

    GitHub's 422 ``Validation Failed`` body carries an ``errors`` array
    naming each offending field (``[{"resource", "field", "code", ...}]``);
    that array is the actionable detail an operator/agent needs to fix the
    payload (the requestBody-mangling bug T5 #1656 is exactly the class of
    failure it pinpoints). It is echoed **verbatim** when the body parses
    as a JSON object whose ``errors`` is a list -- never required, so a
    non-GitHub 422 (or a 422 whose body carried no ``errors``) yields an
    empty list rather than a fabricated shape. A non-JSON body yields an
    empty list too; its human text is still surfaced via
    :func:`_http_upstream_message`.
    """
    try:
        body = response.json()
    except (ValueError, UnicodeDecodeError):
        return []
    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list):
            return errors
    return []


def result_connector_http_403(
    op_id: str,
    exc: httpx.HTTPStatusError,
    duration_ms: float,
) -> OperationResult:
    """Connector raised an upstream **403 Forbidden** on dispatch.

    G0.24-T4 (#1649), extending the G0.23-T1 (#1627) dispatch
    structured-cause pattern to the transport-error sibling. A write
    dispatch whose backing credential is authenticated but lacks the
    *permission* the operation needs (e.g. a GitHub App with
    ``issues: read`` but not ``issues: write`` hitting
    ``POST /repos/{owner}/{repo}/issues``) surfaces as
    :exc:`httpx.HTTPStatusError`. The shared :class:`HttpConnector`
    adapter does no error mapping, so routing it through
    :func:`result_connector_error` flattened a genuinely useful 403
    -- GitHub returns a body message *and* headers enumerating the
    accepted/required permissions -- into an opaque
    ``connector_error: HTTPStatusError`` with only the httpx status
    line, the actionable detail buried in
    ``extras["exception_message"]`` (consumer feedback).

    The cause is kept **connector-agnostic**: any upstream 403 means the
    upstream refused the call, not a transport fault. Most often the
    account lacks a permission, but some vendors (NSX, for one) also
    answer a wrong password or a locked account with 403. So the
    operator-facing ``error`` claims no successful login and gives no
    retry advice: it names both causes, points at ``upstream_message``,
    and says to check the target's account first, because more calls
    with a wrong password can lock the account (#6254).
    ``extras`` carries the machine-usable fields an agent can branch on
    without re-parsing a transport error: ``http_status`` (always
    ``403`` -- the dispatcher scopes this builder to that code; 401/429
    are deliberate follow-ups, not this surface), the upstream
    ``upstream_message`` when the body carried one, and any of the
    standard GitHub permission headers
    (:data:`_HTTP_403_ECHOED_HEADERS`) that were present -- echoed,
    never required, so a non-GitHub 403 still yields the structured
    cause with an empty ``permission_headers``.

    An error class with the
    :class:`~meho_backplane.connectors.base.ConnectorOwnMessage` mark can
    name a fixed sentence of the connector in its class attribute
    ``OWN_TEXT``: which request was refused and which right is missing (for
    example
    :class:`~meho_backplane.connectors.keycloak.managed_realm_check.ManagedRealmReadRefusedError`).
    The ``error`` text then gives that sentence instead of the general one.
    The text of the error itself is never used: an HTTP error's text can
    hold the request URL. The sentence stays in front of the vendor's text,
    so an operation that sends a secret keeps it when the vendor's text is
    hidden. The ``extras`` are the same.
    """
    response = exc.response
    upstream_message = _http_upstream_message(response)
    permission_headers = {
        header: value
        for header in _HTTP_403_ECHOED_HEADERS
        if (value := response.headers.get(header)) is not None
    }
    summary = (
        "connector_http_403: the upstream returned HTTP 403 Forbidden -- it "
        "refused this call. A 403 can mean that the target's account lacks a "
        "permission this operation needs, or that its password is wrong or "
        "the account is locked (some vendors answer a failed login with 403). "
        "Read extras.upstream_message to see which. Do not retry yet: more "
        "calls with a wrong password can lock the account, or keep it locked. "
        "First check the target's account: its password, whether it is "
        "locked, and its permissions (for a GitHub App / fine-grained PAT, "
        "the accepted permission is echoed in extras.permission_headers when "
        "the upstream sent it). See docs/codebase/error-message-shape.md for "
        "the dispatch error convention."
    )
    own_text = getattr(type(exc), "OWN_TEXT", None)
    if isinstance(exc, ConnectorOwnMessage) and isinstance(own_text, str):
        summary = f"connector_http_403: {own_text}"
    if upstream_message is not None:
        summary = f"{summary}{UPSTREAM_SAID}{upstream_message}"
    extras: dict[str, Any] = {
        "error_code": "connector_http_403",
        "http_status": 403,
        "upstream_message": upstream_message,
        "permission_headers": permission_headers,
    }
    _add_upstream_fault(extras, response)
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras=extras,
    )


def result_connector_http_422(
    op_id: str,
    exc: httpx.HTTPStatusError,
    duration_ms: float,
) -> OperationResult:
    """Connector raised an upstream **422 Unprocessable Entity** on dispatch.

    G0.24-T4 (#1649), the validation sibling of
    :func:`result_connector_http_403`. A write dispatch whose request
    *payload* the upstream rejected as invalid (a malformed body, a
    missing required field) surfaces as :exc:`httpx.HTTPStatusError` with
    a 422 status. GitHub returns a genuinely useful 422 -- a body
    ``message`` (``"Validation Failed"``) and an ``errors`` array naming
    each offending field -- but the shared :class:`HttpConnector` adapter
    does no error mapping, so routing it through
    :func:`result_connector_error` flattened all of it into an opaque
    ``connector_error: HTTPStatusError`` with only the httpx status line,
    the actionable detail buried in ``extras["exception_message"]``. That
    bare shape is exactly what slowed the diagnosis of the
    requestBody-mangling bug T5 #1656 (consumer feedback).

    The cause is kept **connector-agnostic**: any upstream 422 means the
    upstream parsed the request and rejected its *content*, not transport
    or authorization -- so the operator-facing ``error`` names the
    payload-rejected cause regardless of which connector raised.
    ``extras`` carries the machine-usable fields an agent can branch on
    without re-parsing a transport error: ``http_status`` (always
    ``422`` -- the dispatcher scopes this builder to that code), the
    upstream ``upstream_message`` when the body carried one, and the
    GitHub-style ``validation_errors`` array (the body's ``errors[]``)
    echoed verbatim when present -- never required, so a non-GitHub 422
    (or one with no ``errors``) still yields the structured cause with an
    empty ``validation_errors``.
    """
    response = exc.response
    upstream_message = _http_upstream_message(response)
    validation_errors = _http_validation_errors(response)
    summary = (
        "connector_http_422: the upstream rejected the request payload as "
        "invalid (HTTP 422 Unprocessable Entity). The credential reached the "
        "upstream and the request was understood, but its content failed the "
        "upstream's validation -- a request-shape matter, not a meho transport "
        "or permission fault. Inspect extras.validation_errors (the upstream's "
        "field-level errors[] when it sent them) to see which fields were "
        "rejected, correct the payload, and retry. See "
        "docs/codebase/error-message-shape.md for the dispatch error "
        "convention."
    )
    if upstream_message is not None:
        summary = f"{summary}{UPSTREAM_SAID}{upstream_message}"
    extras: dict[str, Any] = {
        "error_code": "connector_http_422",
        "http_status": 422,
        "upstream_message": upstream_message,
        "validation_errors": validation_errors,
    }
    _add_upstream_fault(extras, response)
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras=extras,
    )


def result_connector_http_410(
    op_id: str,
    exc: httpx.HTTPStatusError,
    duration_ms: float,
) -> OperationResult:
    """Connector got an upstream **410 Gone** on dispatch.

    A product answers 410 when its version has removed the API the call
    named. The cause is the same for every connector, so the ``error``
    says it plainly and tails the product's own message when it sent one.
    ``extras`` carries ``http_status`` (always ``410``) and
    ``upstream_message``.
    """
    response = exc.response
    upstream_message = _http_upstream_message(response)
    summary = (
        "connector_http_410: this product version no longer has this API "
        "(HTTP 410 Gone). The product understood the call and says the API "
        "was removed. Use a different operation for this product version, "
        "or check the version catalog of the connector. See "
        "docs/codebase/error-message-shape.md for the dispatch error "
        "convention."
    )
    if upstream_message is not None:
        summary = f"{summary}{UPSTREAM_SAID}{upstream_message}"
    extras: dict[str, Any] = {
        "error_code": "connector_http_410",
        "http_status": 410,
        "upstream_message": upstream_message,
    }
    _add_upstream_fault(extras, response)
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras=extras,
    )


#: Kubernetes API HTTP status codes classified directly into structured
#: ``connector_http_<status>`` error codes so RBAC denials (403), missing
#: objects (404), name/version conflicts (409), gone APIs (410), invalid
#: payloads (422), and expired/rejected cluster tokens (401) survive
#: vendor-text withholding on secret-sending operations (#5804).
K8S_CLASSIFIED_HTTP_STATUSES: frozenset[int] = frozenset({401, 403, 404, 409, 410, 422})

_K8S_DEFAULT_REASONS: dict[int, str] = {
    401: "Unauthorized",
    403: "Forbidden",
    404: "NotFound",
    409: "Conflict",
    410: "Gone",
    422: "Invalid",
}

_K8S_STATUS_SUMMARIES: dict[int, str] = {
    401: (
        "connector_http_401: the Kubernetes API rejected the cluster credential "
        "(HTTP 401 Unauthorized). Check the target's kubeconfig or token."
    ),
    403: (
        "connector_http_403: the Kubernetes API returned HTTP 403 Forbidden -- "
        "the target's ServiceAccount or user lacks RBAC permission for this "
        "operation. Read extras.upstream_message or run k8s.auth.can_i to see "
        "the missing verb/resource."
    ),
    404: (
        "connector_http_404: the Kubernetes API returned HTTP 404 NotFound -- "
        "the requested resource or API path does not exist."
    ),
    409: (
        "connector_http_409: the Kubernetes API returned HTTP 409 Conflict -- "
        "the resource already exists or changed concurrently."
    ),
    410: (
        "connector_http_410: the Kubernetes API returned HTTP 410 Gone -- "
        "this API or resource version is no longer available."
    ),
    422: (
        "connector_http_422: the Kubernetes API rejected the payload as invalid "
        "(HTTP 422 Unprocessable Entity). Correct the fields and retry."
    ),
}


def result_connector_k8s_http_error(
    op_id: str,
    exc: ApiException,
    duration_ms: float,
) -> OperationResult:
    """Classify a Kubernetes :exc:`ApiException` with a known HTTP status (#5804).

    Sets ``error_code = f"connector_http_{status}"``, ``http_status = status``,
    ``exception_class = "ApiException"``, and ``upstream_reason`` (Kubernetes
    ``Status.reason``, e.g. ``Forbidden`` / ``NotFound`` / ``AlreadyExists`` /
    ``Conflict`` / ``Invalid`` -- short identifier tokens only, never secrets).
    Any ``upstream_message`` is placed after :data:`UPSTREAM_SAID` in ``error``
    and in ``extras["upstream_message"]`` so :func:`withhold_vendor_text` keeps
    the structured status and reason on secret-sending operations while still
    withholding free-text vendor wording.
    """
    status = int(exc.status)
    error_code = f"connector_http_{status}"
    upstream_reason = kubernetes_status_reason(exc.body, exc.reason) or _K8S_DEFAULT_REASONS.get(
        status
    )
    raw_message = kubernetes_status_message(exc.body)
    upstream_message = (
        _sanitize_free_text(raw_message, cap=_UPSTREAM_MESSAGE_CAP) if raw_message else None
    )
    summary = _K8S_STATUS_SUMMARIES.get(
        status,
        f"{error_code}: the Kubernetes API returned HTTP {status}.",
    )
    if upstream_message is not None:
        summary = f"{summary}{UPSTREAM_SAID}{upstream_message}"
    extras: dict[str, Any] = {
        "error_code": error_code,
        "http_status": status,
        "exception_class": type(exc).__name__,
        "upstream_message": upstream_message,
    }
    if upstream_reason is not None:
        extras["upstream_reason"] = upstream_reason
    if status == 403:
        extras["permission_headers"] = {}
    elif status == 422:
        extras["validation_errors"] = []
    return OperationResult(
        status="error",
        op_id=op_id,
        error=summary,
        duration_ms=duration_ms,
        extras=extras,
    )
