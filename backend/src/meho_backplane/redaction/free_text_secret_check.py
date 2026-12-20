# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared write-time secret-shape check for free-text Memory and Broadcast surfaces.

Every Memory write and every Broadcast announcement runs through this check
before any database insert, embedding, or stream publish. It reuses the single
shared secret-shape scanner (:func:`meho_backplane.kb.secret_check.find_secret`)
plus secret-named metadata key/pair detection so passwords, tokens, JWTs,
bearer lines, and private keys are rejected cleanly without ever storing or
echoing any secret value.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

import structlog

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.redaction.patterns import get_pattern, secret_spans
from meho_backplane.redaction.secret_shapes import listed_patterns

__all__ = [
    "FreeTextSecretDetectedError",
    "audit_free_text_secret_refusal",
    "check_free_text_fields",
]

_SAFE_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
_SECRET_PATTERNS: Final[tuple[str, ...]] = listed_patterns(
    {
        "kubeconfig": "documentation and notes show config shapes",
    }
)
_QUOTED_KEY_STR_RE: Final[re.Pattern[str]] = re.compile(
    r"""(["'])([A-Za-z0-9_.-]{1,64})\1\s*:\s*(?:"([^"\r\n]+)"|'([^'\r\n]+)')"""
)
_QUOTED_KEY_NUM_RE: Final[re.Pattern[str]] = re.compile(
    r"""(["'])([A-Za-z0-9_.-]{1,64})\1\s*:\s*(-?\d+(?:\.\d+)?)"""
)
_LABELLED_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?<![A-Za-z0-9_.-])([A-Za-z][A-Za-z0-9_.-]{1,63})"""
    r"""[ \t]*[:=](?:[ \t]*(?:\r?\n[ \t]+)?|[ \t]+)"""
    r"""(?:"([^"\r\n]+)"|'([^'\r\n]+)'|`([^`\r\n]+)`|([^\s,;'"`]+))"""
)
_NON_SECRET_UNQUOTED_LITERALS: Final[frozenset[str]] = frozenset(
    {
        "true",
        "false",
        "null",
        "none",
        "n/a",
        "na",
        "unset",
        "empty",
        "required",
        "optional",
        "redacted",
        "hidden",
        "masked",
        "omitted",
        "withheld",
    }
)
#: Hard cap on any single field or metadata string scanned (matches MCP 64 KiB cap).
_MAX_SCAN_TEXT_CHARS: Final[int] = 65_536
#: Exact placeholder token after stripping outer quotes/punctuation (bounded for linear matching).
_INNER_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:<[^<>\s]{1,128}>|\$\{[^{}\s]{1,128}\}|\*{3,64}|\[REDACTED(?::[^\]\s]{1,64})?\])$"
)
_LABEL_PREFIX: Final[dict[str, re.Pattern[str]]] = {
    "authorization_header": re.compile(r"Authorization\s*:\s*[A-Za-z]+\s+", re.IGNORECASE),
    "bearer_token": re.compile(r"Bearer\s+", re.IGNORECASE),
    "api_key": re.compile(r"[ \t]*(?i:bindpw|rootpw)[ \t]+|[A-Za-z0-9_-]+\s*[=:]\s*"),
    "ceph_key": re.compile(r"key['\"]?\s*[=:]\s*", re.IGNORECASE),
}
_NEVER_A_PLACEHOLDER: Final[frozenset[str]] = frozenset({"pem_private_key"})


class FreeTextSecretDetectedError(ValueError):
    """Raised when a Memory or Broadcast free-text payload matches a secret shape.

    Carries only the field path, pattern kind, and location — never the
    matched secret value itself.
    """

    def __init__(self, *, surface_label: str, field: str, location: str) -> None:
        self.surface_label = surface_label
        self.field = field
        self.location = location
        self.secret_kind = location.split(" ", 1)[0]
        super().__init__(
            f"{surface_label} refused: {field} looks like a secret ({location}). "
            "Remove the secret or replace it with a placeholder such as <password>."
        )


def _matches_placeholder_value(raw: str) -> bool:
    """Return True when *raw* is one placeholder token (bounded linear check)."""
    s = raw.strip()
    if not s or len(s) > 256:
        return False
    s = s.rstrip(".,;:!?)")
    for _ in range(4):
        if not s:
            return False
        candidate = s
        if candidate[0] in "`'\"":
            candidate = candidate[1:]
        if candidate and candidate[-1] in "`'\"":
            candidate = candidate[:-1]
        if _INNER_PLACEHOLDER_RE.fullmatch(candidate) is not None:
            return True
        if s[-1] in "]}.,;:!?)":
            s = s[:-1]
        else:
            return False
    return False


def _is_placeholder_value(value: str) -> bool:
    return _matches_placeholder_value(value)


def _is_placeholder_match(name: str, found: str) -> bool:
    prefix = _LABEL_PREFIX.get(name)
    if prefix is not None:
        label = prefix.match(found)
        if label is None:
            return False
        found = found[label.end() :]
    return _matches_placeholder_value(found.rstrip(" \t"))


class _DuplicateJsonKeyError(ValueError):
    """Raised when an embedded JSON object repeats a key (hides earlier values)."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _DuplicateJsonKeyError("duplicate key")
        out[k] = v
    return out


def _find_secret_in_embedded_json(text: str) -> str | None:
    """Scan JSON objects/arrays embedded in free text using structured metadata rules."""
    decoder = json.JSONDecoder(object_pairs_hook=_reject_duplicate_json_keys)
    idx = 0
    length = len(text)
    # Bound cumulative characters scanned on failed parses so pathological inputs
    # like repeated '{"a":' stay O(n), while normal markdown checklists, bracketed
    # logs, footnotes, and template braces are never falsely refused.
    failed_work_budget = max(length * 2, 16_384)
    window_size = 4_096
    while idx < length:
        next_obj = text.find("{", idx)
        next_arr = text.find("[", idx)
        candidates = [pos for pos in (next_obj, next_arr) if pos != -1]
        if not candidates:
            break
        pos = min(candidates)
        try:
            window = text[pos : pos + window_size]
            try:
                parsed, end_rel = decoder.raw_decode(window, 0)
                end = pos + end_rel
            except json.JSONDecodeError as exc:
                # Retry against the full remainder when truncation at the window edge
                # could have cut a valid JSON token or string (Python reports
                # "Unterminated string" at the opening quote, not at window end).
                if pos + window_size < length and (
                    exc.pos >= len(window) - 8 or exc.msg.startswith("Unterminated string")
                ):
                    parsed, end = decoder.raw_decode(text, pos)
                else:
                    failed_work_budget -= max(exc.pos, 1)
                    if failed_work_budget <= 0:
                        line = text.count("\n", 0, pos) + 1
                        return f"json_scan_limit on line {line}"
                    idx = pos + 1
                    continue
        except json.JSONDecodeError as exc:
            cost = (
                max(length - pos, 1)
                if exc.msg.startswith("Unterminated string")
                else max(exc.pos - pos, 1)
            )
            failed_work_budget -= cost
            if failed_work_budget <= 0:
                line = text.count("\n", 0, pos) + 1
                return f"json_scan_limit on line {line}"
            idx = pos + 1
            continue
        except _DuplicateJsonKeyError:
            line = text.count("\n", 0, pos) + 1
            return f"duplicate_json_key on line {line}"
        except RecursionError:
            line = text.count("\n", 0, pos) + 1
            return f"json_scan_limit on line {line}"
        if isinstance(parsed, (dict, list)):
            try:
                _scan_metadata(
                    parsed,
                    surface_label="Text",
                    field_path="json",
                    depth=0,
                    scan_json=False,
                )
            except FreeTextSecretDetectedError as exc:
                line = text.count("\n", 0, pos) + 1
                return f"{exc.secret_kind} on line {line}"
        idx = max(end, pos + 1)
    return None


def _find_secret_in_text(text: str, *, scan_json: bool = True) -> str | None:
    if not text:
        return None
    if len(text) > _MAX_SCAN_TEXT_CHARS:
        return "text_size_limit"
    for name in _SECRET_PATTERNS:
        pattern = get_pattern(name)
        for start, end in secret_spans(pattern, text):
            if name not in _NEVER_A_PLACEHOLDER and _is_placeholder_match(name, text[start:end]):
                continue
            line = text.count("\n", 0, start) + 1
            return f"{name} on line {line}"
    from meho_backplane.broadcast.events import is_secret_param_name, number_name_is_secret

    for match in _QUOTED_KEY_STR_RE.finditer(text):
        key_name = match.group(2)
        raw_val = match.group(3) if match.group(3) is not None else match.group(4)
        if not is_secret_param_name(key_name):
            continue
        if not raw_val.strip() or _is_placeholder_value(raw_val):
            continue
        line = text.count("\n", 0, match.start()) + 1
        return f"secret_param_name on line {line}"
    for match in _QUOTED_KEY_NUM_RE.finditer(text):
        key_name = match.group(2)
        if not number_name_is_secret(key_name):
            continue
        line = text.count("\n", 0, match.start()) + 1
        return f"secret_param_name on line {line}"
    scan_pos = 0
    while (label_match := _LABELLED_SECRET_RE.search(text, scan_pos)) is not None:
        key_name = label_match.group(1)
        if not is_secret_param_name(key_name):
            scan_pos = label_match.end(1) + 1
            continue
        quoted_val = next(
            (
                g
                for g in (
                    label_match.group(2),
                    label_match.group(3),
                    label_match.group(4),
                )
                if g is not None
            ),
            None,
        )
        raw_val = quoted_val if quoted_val is not None else label_match.group(5)
        if raw_val is None or not raw_val.strip() or _is_placeholder_value(raw_val):
            scan_pos = label_match.end()
            continue
        if quoted_val is None and raw_val.strip().lower() in _NON_SECRET_UNQUOTED_LITERALS:
            scan_pos = label_match.end()
            continue
        line = text.count("\n", 0, label_match.start()) + 1
        return f"secret_param_name on line {line}"
    if scan_json and ("{" in text or "[" in text):
        return _find_secret_in_embedded_json(text)
    return None


def _is_allowed_secret_field_value(
    value: Any,
    *,
    key_name: str,
    surface_label: str,
    field_path: str,
    depth: int,
) -> bool:
    """Return True only when *value* under a secret-named key holds no secret data."""
    if depth > 16:
        raise FreeTextSecretDetectedError(
            surface_label=surface_label,
            field=field_path,
            location="nesting_depth_exceeded",
        )
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, str):
        return not value.strip() or _is_placeholder_value(value)
    if isinstance(value, (int, float)):
        from meho_backplane.broadcast.events import number_name_is_secret

        return not number_name_is_secret(key_name)
    if isinstance(value, (list, tuple)):
        return all(
            _is_allowed_secret_field_value(
                item,
                key_name=key_name,
                surface_label=surface_label,
                field_path=f"{field_path}[{i}]",
                depth=depth + 1,
            )
            for i, item in enumerate(value)
        )
    if isinstance(value, Mapping):
        return all(
            _is_allowed_secret_field_value(
                mv,
                key_name=key_name,
                surface_label=surface_label,
                field_path=f"{field_path}.<key {i}>",
                depth=depth + 1,
            )
            for i, mv in enumerate(value.values())
        )
    return False


def _scan_metadata(
    value: Any,
    *,
    surface_label: str,
    field_path: str,
    depth: int = 0,
    in_snmp: bool = False,
    scan_json: bool = True,
) -> None:
    if depth > 16:
        raise FreeTextSecretDetectedError(
            surface_label=surface_label,
            field=field_path,
            location="nesting_depth_exceeded",
        )
    if isinstance(value, str):
        hit = _find_secret_in_text(value, scan_json=scan_json)
        if hit is not None:
            raise FreeTextSecretDetectedError(
                surface_label=surface_label,
                field=field_path,
                location=hit,
            )
        return
    if isinstance(value, Mapping):
        from meho_backplane.broadcast.events import (
            has_snmp_word,
            is_secret_name_value_pair,
            is_secret_param_name,
            is_snmp_community_key,
        )

        pair_name: str | None = None
        if is_secret_name_value_pair(value):
            pair_name = str(value.get("name", ""))
        elif "name" in value and "value" in value:
            raw_pair_name = value.get("name")
            if isinstance(raw_pair_name, str) and (
                is_secret_param_name(raw_pair_name)
                or is_snmp_community_key(
                    {raw_pair_name: value.get("value")}, raw_pair_name, in_snmp=in_snmp
                )
            ):
                pair_name = raw_pair_name
        if pair_name is None and "key" in value and "value" in value:
            raw_pair_key = value.get("key")
            if isinstance(raw_pair_key, str) and (
                is_secret_param_name(raw_pair_key)
                or is_snmp_community_key(
                    {raw_pair_key: value.get("value")}, raw_pair_key, in_snmp=in_snmp
                )
            ):
                pair_name = raw_pair_key
        if pair_name is not None:
            pair_val = value.get("value")
            if not _is_allowed_secret_field_value(
                pair_val,
                key_name=pair_name,
                surface_label=surface_label,
                field_path=f"{field_path}.value",
                depth=depth + 1,
            ):
                raise FreeTextSecretDetectedError(
                    surface_label=surface_label,
                    field=f"{field_path}.value",
                    location="secret_param_name",
                )
        for idx, (k, v) in enumerate(value.items()):
            if isinstance(k, str):
                key_hit = _find_secret_in_text(k)
                if key_hit is not None:
                    raise FreeTextSecretDetectedError(
                        surface_label=surface_label,
                        field=f"{field_path}.<key {idx}>",
                        location=key_hit,
                    )
                safe_key = k if _SAFE_KEY_RE.fullmatch(k) else f"<key {idx}>"
                is_secret_key = is_secret_param_name(k) or is_snmp_community_key(
                    value, k, in_snmp=in_snmp
                )
                if is_secret_key and not _is_allowed_secret_field_value(
                    v,
                    key_name=k,
                    surface_label=surface_label,
                    field_path=f"{field_path}.{safe_key}",
                    depth=depth + 1,
                ):
                    raise FreeTextSecretDetectedError(
                        surface_label=surface_label,
                        field=f"{field_path}.{safe_key}",
                        location="secret_param_name",
                    )
                child_in_snmp = in_snmp or has_snmp_word(k)
            else:
                safe_key = f"<key {idx}>"
                child_in_snmp = in_snmp
            _scan_metadata(
                v,
                surface_label=surface_label,
                field_path=f"{field_path}.{safe_key}",
                depth=depth + 1,
                in_snmp=child_in_snmp,
            )
        return
    if isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _scan_metadata(
                item,
                surface_label=surface_label,
                field_path=f"{field_path}[{idx}]",
                depth=depth + 1,
                in_snmp=in_snmp,
            )


def check_free_text_fields(
    *,
    surface_label: str,
    fields: Mapping[str, str | None],
    metadata: Mapping[str, Any] | None = None,
) -> None:
    """Raise :class:`FreeTextSecretDetectedError` if any field or metadata holds a secret."""
    for field_name, text in fields.items():
        if text is None:
            continue
        hit = _find_secret_in_text(text)
        if hit is not None:
            raise FreeTextSecretDetectedError(
                surface_label=surface_label,
                field=field_name,
                location=hit,
            )
    if metadata is not None:
        _scan_metadata(metadata, surface_label=surface_label, field_path="metadata")


def _safe_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    if _find_secret_in_text(value) is not None:
        return "[REDACTED:secret_detected]"
    return value.replace("\x00", "")[:256]


async def audit_free_text_secret_refusal(
    *,
    tenant_id: uuid.UUID,
    actor_sub: str | None,
    op_id: str,
    policy_rule: str,
    surface: str,
    error: FreeTextSecretDetectedError,
    identifier: str | None = None,
    method: str = "POST",
) -> uuid.UUID:
    """Commit one synchronous ``policy_decision`` audit row for a secret-refused write.

    Never stores the entry body, announcement text, metadata values, or any
    matched secret.
    """
    from meho_backplane.operations._audit import resolve_audit_session_id

    audit_id = uuid.uuid4()
    session_id = resolve_audit_session_id()
    payload: dict[str, Any] = {
        "op_id": op_id,
        "op_class": "write",
        "result_status": "denied",
        "reason": "secret_detected",
        "surface": surface,
        "field": error.field,
        "secret_kind": error.secret_kind,
    }
    if session_id is not None:
        payload["agent_session_id"] = str(session_id)
    safe_id = _safe_identifier(identifier)
    if safe_id is not None:
        payload["identifier"] = safe_id
    async with get_sessionmaker()() as session:
        row = AuditLog(
            id=audit_id,
            occurred_at=datetime.now(UTC),
            operator_sub=(actor_sub or "unknown").replace("\x00", "")[:256],
            tenant_id=tenant_id,
            agent_session_id=session_id,
            event_class=AuditEventClass.POLICY_DECISION,
            audit_query=False,
            method=method,
            path=op_id,
            status_code=422,
            policy_decision="deny",
            policy_rule=policy_rule,
            duration_ms=Decimal("0.0"),
            payload=payload,
        )
        session.add(row)
        await session.commit()
    structlog.get_logger(__name__).warning(
        "free_text_secret_refused",
        op_id=op_id,
        policy_rule=policy_rule,
        surface=surface,
        field=error.field,
        secret_kind=error.secret_kind,
        tenant_id=str(tenant_id),
        audit_id=str(audit_id),
    )
    return audit_id
