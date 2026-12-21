# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Console-way plan generation and done-file parsing for ``policy_plan_e2e.py`` (#7715).

The public runner keeps no passwords and drives no browser. Instead:

1. ``--console-plan <file>`` writes the list of web-console calls the test
   install's own kit should run in the console's run window, each tagged with
   a strict runner-generated ``work_ref`` (only for operations marked
   ``may_run: true`` and never for approve cells whose request runs at once).
2. ``--console-done <file>`` loads the kit's completed list so the runner can
   verify each call back over REST by its ``work_ref`` — counting a call only
   when MEHO's audit row proves ``caller_kind == "person"`` and the expected
   login's ``operator_sub``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from policy_plan_standin import Login, Operation, StandIn

__all__ = [
    "ConsoleCallSpec",
    "ConsoleDone",
    "ConsoleDoneEntry",
    "ConsoleDoneError",
    "ConsolePlanError",
    "build_console_plan",
    "console_call_key",
    "load_console_done",
    "pick_other_person",
]

_RUN_REF_RE = re.compile(r"^policy-plan-e2e-[0-9a-f]{8}$")
_CONSOLE_WORK_REF_RE = re.compile(r"^(policy-plan-e2e-[0-9a-f]{8}):console:([1-9][0-9]*)$")

_COVER_KEY = {"none": "", "agent_rule": "_with_rule", "standing_grant": "_with_grant"}

_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_PLAIN_KEY_NAMES = frozenset({"primary_key", "partition_key", "sort_key", "key_id", "public_key"})
_SECRET_TOKENS = frozenset(
    {
        "password",
        "passwd",
        "passphrase",
        "pwd",
        "secret",
        "secrets",
        "token",
        "tokens",
        "credential",
        "credentials",
        "apikey",
        "cookie",
        "authorization",
        "bearer",
        "psk",
        "preshared",
        "community",
        "totp",
        "otp",
        "pin",
    }
)
_SECRET_KEY_PAIRS = frozenset(
    {
        ("api", "key"),
        ("access", "key"),
        ("private", "key"),
        ("secret", "key"),
        ("signing", "key"),
        ("auth", "key"),
        ("priv", "key"),
        ("client", "key"),
        ("master", "key"),
        ("session", "key"),
        ("encryption", "key"),
        ("license", "key"),
        ("hmac", "key"),
        ("shared", "key"),
        ("ssh", "key"),
    }
)


def _is_secret_param_key(name: str) -> bool:
    """True when a parameter key name looks like it may carry a secret value."""
    flat = name.replace("-", "_").replace(".", "_")
    split = _CAMEL_BOUNDARY_RE.sub("_", flat).lower()
    if split in _PLAIN_KEY_NAMES:
        return False
    tokens = [tok for tok in split.split("_") if tok]
    if not tokens:
        return False
    if any(tok in _SECRET_TOKENS for tok in tokens):
        return True
    if any(
        (tokens[i], tokens[i + 1]) in _SECRET_KEY_PAIRS for i in range(len(tokens) - 1)
    ):
        return True
    return flat.lower() in {a + b for a, b in _SECRET_KEY_PAIRS}


_SECRET_VALUE_PATTERNS = (
    # URL with embedded user:password@host credentials
    re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:[^/\s@]+@"),
    # Authorization header or Bearer token
    re.compile(r"\bAuthorization\s*:\s*[A-Za-z]+\s+\S+", re.IGNORECASE),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    # PEM private key block
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    # Common vendor token prefixes and JWTs
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bsk-(?:live|test|proj)?-?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    # Inline labelled secrets (password=..., secret: ..., api_key=...)
    re.compile(
        r"\b(?:password|passwd|passphrase|secret|api[_-]?key|access[_-]?token|private[_-]?key|token)\s*[:=]\s*['\"]?[^\s'\"<>$,;]{4,}",
        re.IGNORECASE,
    ),
)


def _has_secret_string_value(text: str) -> bool:
    """True when *text* matches a recognizable embedded secret shape."""
    return any(pat.search(text) is not None for pat in _SECRET_VALUE_PATTERNS)


def _has_secret_param(value: Any, *, _depth: int = 0) -> bool:
    """True when *value* contains any secret-named key, key/name pair, or secret-shaped text."""
    if _depth > 16:
        # Fail closed on unusually deep parameter structures.
        return True
    if isinstance(value, str):
        return _has_secret_string_value(value)
    if isinstance(value, Mapping):
        if "value" in value:
            for pair_key in ("name", "key"):
                pair_label = value.get(pair_key)
                if isinstance(pair_label, str) and _is_secret_param_key(pair_label):
                    return True
        for k, v in value.items():
            if isinstance(k, str) and (_is_secret_param_key(k) or _has_secret_string_value(k)):
                return True
            if _has_secret_param(v, _depth=_depth + 1):
                return True
    elif isinstance(value, list | tuple):
        for item in value:
            if _has_secret_param(item, _depth=_depth + 1):
                return True
    return False


class ConsolePlanError(ValueError):
    """Raised when ``--console-plan`` cannot safely be written (e.g. secret-named params)."""


class ConsoleDoneError(ValueError):
    """Raised when a ``--console-done`` file is malformed or fails strict work_ref checks."""


@dataclass(frozen=True)
class ConsoleCallSpec:
    """One console call emitted by ``--console-plan``."""

    work_ref: str
    login: str
    connector: str
    op_id: str
    target: str | None
    params: dict[str, Any]
    level: str
    cells: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_ref": self.work_ref,
            "login": self.login,
            "connector": self.connector,
            "op_id": self.op_id,
            "target": self.target,
            "params": self.params,
            "level": self.level,
            "cells": list(self.cells),
        }


@dataclass(frozen=True)
class ConsoleDoneEntry:
    """One console call reported by ``--console-done``."""

    work_ref: str
    login: str
    connector: str
    op_id: str
    target: str | None
    params: dict[str, Any]


@dataclass(frozen=True)
class ConsoleDone:
    """Validated ``--console-done`` manifest indexed by canonical call key."""

    run_ref: str
    entries: dict[tuple[str, str, str, str, str], ConsoleDoneEntry]

    def find(self, login: Login, op: Operation) -> ConsoleDoneEntry | None:
        return self.entries.get(console_call_key(login.name, op))


def console_call_key(
    login_name: str, op_or_connector: Operation | str, op_id: str = "", target: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> tuple[str, str, str, str, str]:
    """Canonical deduplication/lookup key for a console call."""
    if isinstance(op_or_connector, Operation):
        connector = op_or_connector.connector
        resolved_op_id = op_or_connector.op_id
        resolved_target = op_or_connector.target or ""
        resolved_params = op_or_connector.params
    else:
        connector = op_or_connector
        resolved_op_id = op_id
        resolved_target = target or ""
        resolved_params = dict(params or {})
    return (
        login_name,
        connector,
        resolved_op_id,
        resolved_target,
        json.dumps(resolved_params, sort_keys=True),
    )


def pick_other_person(stand_in: StandIn, reader: Login) -> Login | None:
    """Choose a person login distinct from *reader* for ``other_person`` approve cells.

    Prefers ``callers.person``, then ``requesters.other_person``, then
    ``requesters.other_person_2``. Returns ``None`` if every candidate is
    *reader* itself or no person login is named.
    """
    candidates = [
        stand_in.callers.get("person"),
        stand_in.requesters.get("other_person"),
        stand_in.requesters.get("other_person_2"),
    ]
    for candidate in candidates:
        if candidate is not None and candidate.kind == "person" and candidate.name != reader.name:
            return candidate
    return None


def build_console_plan(
    cases: Mapping[str, Any], stand_in: StandIn, run_ref: str
) -> dict[str, Any]:
    """Build the deduplicated list of console calls needed by *cases* and *stand_in*.

    Only emits operations marked ``may_run: true``. Never emits a console call
    for an approve cell whose ``expect.request`` says the call runs at once or
    never waits.
    """
    if not _RUN_REF_RE.fullmatch(run_ref):
        raise ValueError("run_ref must match policy-plan-e2e-<8 hex>")

    ordered_keys: list[tuple[str, str, str, str, str]] = []
    meta: dict[tuple[str, str, str, str, str], tuple[str, Operation, str, list[str]]] = {}

    def _add(login: Login | None, op: Operation | None, level: str, cell_id: str) -> None:
        if login is None or login.kind != "person" or op is None or not op.may_run:
            return
        if _has_secret_param(op.params):
            raise ConsolePlanError(
                "refusing to write a console plan: an operation includes a secret-named parameter"
            )
        key = console_call_key(login.name, op)
        if key not in meta:
            ordered_keys.append(key)
            meta[key] = (login.name, op, level, [cell_id])
        elif cell_id not in meta[key][3]:
            meta[key][3].append(cell_id)

    for case in cases.get("cases", []):
        table = case.get("table")
        if table in ("default_policy", "hard_limit"):
            if "console" not in case.get("ways", ()):
                continue
            caller_key = case["caller"] + _COVER_KEY[case["cover"]]
            _add(stand_in.callers.get(caller_key), stand_in.levels.get(case["level"]), case["level"], case["id"])
        elif table == "missing_attribute":
            if "console" not in case.get("ways", ()):
                continue
            caller_key = case["caller"] + _COVER_KEY[case["cover"]]
            _add(
                stand_in.callers.get(caller_key),
                stand_in.missing_attribute.get(case["row"]),
                case["id"],
                case["id"],
            )
        elif table == "approve":
            if case.get("expect", {}).get("request", "waits") != "waits":
                continue
            relation = case.get("relation")
            if relation not in ("own", "other_person"):
                continue
            reader = stand_in.roles.get(case["role"])
            if reader is None:
                continue
            requester = reader if relation == "own" else pick_other_person(stand_in, reader)
            _add(requester, stand_in.levels.get(case["level"]), case["level"], case["id"])

    calls: list[dict[str, Any]] = []
    for idx, key in enumerate(ordered_keys, start=1):
        login_name, op, level, cells = meta[key]
        spec = ConsoleCallSpec(
            work_ref=f"{run_ref}:console:{idx}",
            login=login_name,
            connector=op.connector,
            op_id=op.op_id,
            target=op.target,
            params=dict(op.params),
            level=level,
            cells=tuple(cells),
        )
        calls.append(spec.to_dict())

    return {
        "run_ref": run_ref,
        "tenant": stand_in.tenant,
        "calls": calls,
    }


def load_console_done(path: Path) -> ConsoleDone:
    """Read and validate a ``--console-done`` JSON file.

    Raises :class:`ConsoleDoneError` with a fixed message (never echoing file
    contents) if the file cannot be read or fails schema/work_ref validation.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConsoleDoneError(f"the console-done file cannot be read ({type(exc).__name__})") from None

    if not isinstance(raw, dict):
        raise ConsoleDoneError("the console-done file must be a JSON object")
    run_ref = raw.get("run_ref")
    if not isinstance(run_ref, str) or not _RUN_REF_RE.fullmatch(run_ref):
        raise ConsoleDoneError("the console-done file has an invalid run_ref")
    done_list = raw.get("done")
    if not isinstance(done_list, list):
        raise ConsoleDoneError("the console-done file must contain a 'done' list")

    entries: dict[tuple[str, str, str, str, str], ConsoleDoneEntry] = {}
    seen_refs: set[str] = set()
    for idx, item in enumerate(done_list, start=1):
        if not isinstance(item, dict):
            raise ConsoleDoneError(f"console-done entry {idx} must be an object")
        work_ref = item.get("work_ref")
        if not isinstance(work_ref, str):
            raise ConsoleDoneError(f"console-done entry {idx} has no work_ref")
        match = _CONSOLE_WORK_REF_RE.fullmatch(work_ref)
        if match is None or match.group(1) != run_ref:
            raise ConsoleDoneError(
                f"console-done entry {idx} work_ref does not match the file's run_ref format"
            )
        if work_ref in seen_refs:
            raise ConsoleDoneError(f"console-done entry {idx} repeats a work_ref")
        seen_refs.add(work_ref)

        login = item.get("login")
        connector = item.get("connector")
        op_id = item.get("op_id")
        target = item.get("target")
        params = item.get("params", {})
        if (
            not isinstance(login, str)
            or not login.strip()
            or not isinstance(connector, str)
            or not connector.strip()
            or not isinstance(op_id, str)
            or not op_id.strip()
            or (target is not None and not isinstance(target, str))
            or not isinstance(params, dict)
        ):
            raise ConsoleDoneError(f"console-done entry {idx} is missing required call fields")

        entry = ConsoleDoneEntry(
            work_ref=work_ref,
            login=login,
            connector=connector,
            op_id=op_id,
            target=target,
            params=params,
        )
        key = console_call_key(login, connector, op_id, target, params)
        if key in entries:
            raise ConsoleDoneError(f"console-done entry {idx} duplicates an earlier console call")
        entries[key] = entry

    return ConsoleDone(run_ref=run_ref, entries=entries)
