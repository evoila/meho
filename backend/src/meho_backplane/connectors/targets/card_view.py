# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Approval card read views for ``targets.register`` and ``targets.update``.

When a reader views a parked ``targets.register`` or ``targets.update``
approval request (in the web console, over REST, or over MCP — including
requests stored before the safe-character registration rules existed):

* ``name``, ``aliases``, ``secret_ref``, and ``background_secret_ref`` are
  exposed in quoted form with control characters written visibly
  (``preview["quoted_values"]``).
* Each value outside the safe character set appends a warning line to
  ``target_warnings`` naming the field, its quoted form, and
  :data:`~meho_backplane.targets.field_rules.UNSAFE_CARD_VALUE_WARNING`.
* Safe values add no warning line.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from meho_backplane.auth.agent_admission import is_agent_caller
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import is_human_principal
from meho_backplane.targets.field_rules import (
    UNSAFE_CARD_VALUE_WARNING,
    format_card_value_quoted,
    is_safe_secret_ref,
    is_safe_target_name,
)

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator

__all__ = [
    "reads_whole_target_preview",
    "strip_restricted_preview_envelope",
    "strip_restricted_secret_ref_keys",
    "targets_register_card_as_read",
    "targets_update_card_as_read",
]

_RESTRICTED_SECRET_REF_KEYS: frozenset[str] = frozenset({"secret_ref", "background_secret_ref"})


def _without_secret_ref_keys(mapping: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in mapping.items() if key not in _RESTRICTED_SECRET_REF_KEYS}


def strip_restricted_secret_ref_keys(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of *mapping* omitting ``secret_ref`` and ``background_secret_ref``."""
    return _without_secret_ref_keys(mapping)


def reads_whole_target_preview(operator: Operator) -> bool:
    """True when *operator* is a human outside a hosted run or delegated call."""
    return (
        is_human_principal(operator)
        and not is_agent_caller(operator)
        and resolve_actor_sub() is None
    )


def strip_restricted_preview_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a direct preview *envelope* without secret-ref paths.

    Applied to direct ``preview_operation`` envelopes for restricted callers
    (MCP, agents, hosted runs, service/runner logins) after ``preview_hash``
    is computed, so neither ``proposed_effect`` (``params_echo``,
    ``preview.target``, ``preview.changes`` including stored ``from`` and
    proposed ``to`` values, ``quoted_values``) nor ``redacted_body`` leaks
    secret-ref paths.
    """
    out = dict(envelope)
    body = out.get("redacted_body")
    if isinstance(body, Mapping):
        out["redacted_body"] = _without_secret_ref_keys(body)
    effect = out.get("proposed_effect")
    if isinstance(effect, Mapping):
        out["proposed_effect"] = _strip_restricted_secret_refs(dict(effect))
    return out


def _strip_restricted_secret_refs(effect: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *effect* omitting secret-ref paths on restricted views."""
    out = dict(effect)
    echo = out.get("params_echo")
    if isinstance(echo, Mapping):
        out["params_echo"] = _without_secret_ref_keys(echo)

    preview = out.get("preview")
    if isinstance(preview, Mapping):
        clean_preview = dict(preview)
        preview_echo = clean_preview.get("params_echo")
        if isinstance(preview_echo, Mapping):
            clean_preview["params_echo"] = _without_secret_ref_keys(preview_echo)
        target = clean_preview.get("target")
        if isinstance(target, Mapping):
            clean_preview["target"] = _without_secret_ref_keys(target)
        changes = clean_preview.get("changes")
        if isinstance(changes, Mapping):
            clean_preview["changes"] = _without_secret_ref_keys(changes)
        quoted_values = clean_preview.get("quoted_values")
        if isinstance(quoted_values, Mapping):
            clean_quoted = _without_secret_ref_keys(quoted_values)
            if clean_quoted:
                clean_preview["quoted_values"] = clean_quoted
            else:
                clean_preview.pop("quoted_values", None)
        out["preview"] = clean_preview

    top_quoted = out.get("quoted_values")
    if isinstance(top_quoted, Mapping):
        clean_top_quoted = _without_secret_ref_keys(top_quoted)
        if clean_top_quoted:
            out["quoted_values"] = clean_top_quoted
        else:
            out.pop("quoted_values", None)

    return out


def _append_unique_warnings(effect: dict[str, Any], new_warnings: list[str]) -> dict[str, Any]:
    if not new_warnings:
        return effect
    existing_raw = effect.get("target_warnings")
    existing = (
        [str(item) for item in existing_raw] if isinstance(existing_raw, (list, tuple)) else []
    )
    merged = list(existing)
    for line in new_warnings:
        if line not in merged:
            merged.append(line)
    return {**effect, "target_warnings": merged}


def _collect_register_fields(
    effect: Mapping[str, Any], *, include_secret_ref: bool
) -> tuple[Any, Any, Any, Any]:
    preview = effect.get("preview")
    target = preview.get("target") if isinstance(preview, Mapping) else None
    echo = effect.get("params_echo")
    name = target.get("name") if isinstance(target, Mapping) else None
    if name is None and isinstance(echo, Mapping):
        name = echo.get("name")
    aliases = target.get("aliases") if isinstance(target, Mapping) else None
    if aliases is None and isinstance(echo, Mapping):
        aliases = echo.get("aliases")
    secret_ref: Any = None
    background_secret_ref: Any = None
    if include_secret_ref:
        secret_ref = target.get("secret_ref") if isinstance(target, Mapping) else None
        if secret_ref is None and isinstance(echo, Mapping):
            secret_ref = echo.get("secret_ref")
        background_secret_ref = (
            target.get("background_secret_ref") if isinstance(target, Mapping) else None
        )
        if background_secret_ref is None and isinstance(echo, Mapping):
            background_secret_ref = echo.get("background_secret_ref")
    return name, aliases, secret_ref, background_secret_ref


def _collect_update_fields(
    effect: Mapping[str, Any], *, include_secret_ref: bool
) -> tuple[Any, Any, Any, Any]:
    preview = effect.get("preview")
    target = preview.get("target") if isinstance(preview, Mapping) else None
    changes = preview.get("changes") if isinstance(preview, Mapping) else None
    echo = effect.get("params_echo")

    name = target.get("name") if isinstance(target, Mapping) else None

    aliases: Any = None
    if isinstance(changes, Mapping) and isinstance(changes.get("aliases"), Mapping):
        aliases = changes["aliases"].get("to")
    elif isinstance(echo, Mapping) and "aliases" in echo:
        aliases = echo.get("aliases")

    secret_ref: Any = None
    background_secret_ref: Any = None
    if include_secret_ref:
        if isinstance(changes, Mapping) and isinstance(changes.get("secret_ref"), Mapping):
            secret_ref = changes["secret_ref"].get("to")
        elif isinstance(echo, Mapping) and "secret_ref" in echo:
            secret_ref = echo.get("secret_ref")
        if isinstance(changes, Mapping) and isinstance(
            changes.get("background_secret_ref"), Mapping
        ):
            background_secret_ref = changes["background_secret_ref"].get("to")
        elif isinstance(echo, Mapping) and "background_secret_ref" in echo:
            background_secret_ref = echo.get("background_secret_ref")

    return name, aliases, secret_ref, background_secret_ref


def _build_quoted_and_warnings(
    *,
    name: Any,
    aliases: Any,
    secret_ref: Any,
    background_secret_ref: Any,
) -> tuple[dict[str, Any], list[str]]:
    quoted: dict[str, Any] = {}
    warnings: list[str] = []

    if isinstance(name, str):
        q_name = format_card_value_quoted(name)
        quoted["name"] = q_name
        if not is_safe_target_name(name):
            warnings.append(f"name {q_name}: {UNSAFE_CARD_VALUE_WARNING}")

    if isinstance(aliases, (list, tuple)):
        q_aliases: list[str] = []
        for item in aliases:
            q_item = format_card_value_quoted(item)
            q_aliases.append(q_item)
            if not is_safe_target_name(item):
                warnings.append(f"alias {q_item}: {UNSAFE_CARD_VALUE_WARNING}")
        quoted["aliases"] = q_aliases

    if isinstance(secret_ref, str):
        q_ref = format_card_value_quoted(secret_ref)
        quoted["secret_ref"] = q_ref
        if not is_safe_secret_ref(secret_ref):
            warnings.append(f"secret_ref {q_ref}: {UNSAFE_CARD_VALUE_WARNING}")

    if isinstance(background_secret_ref, str):
        q_bg_ref = format_card_value_quoted(background_secret_ref)
        quoted["background_secret_ref"] = q_bg_ref
        if not is_safe_secret_ref(background_secret_ref):
            warnings.append(f"background_secret_ref {q_bg_ref}: {UNSAFE_CARD_VALUE_WARNING}")

    return quoted, warnings


def _project_card(
    effect: dict[str, Any],
    *,
    name: Any,
    aliases: Any,
    secret_ref: Any,
    background_secret_ref: Any,
    whole: bool,
) -> dict[str, Any]:
    quoted, warnings = _build_quoted_and_warnings(
        name=name,
        aliases=aliases,
        secret_ref=secret_ref,
        background_secret_ref=background_secret_ref,
    )
    out = dict(effect) if whole else _strip_restricted_secret_refs(effect)
    if quoted:
        preview = out.get("preview")
        if isinstance(preview, Mapping):
            out["preview"] = {**preview, "quoted_values": quoted}
        else:
            out["quoted_values"] = quoted
    return _append_unique_warnings(out, warnings)


def targets_register_card_as_read(effect: dict[str, Any], whole: bool) -> dict[str, Any]:
    """Attach quoted target identity fields and unsafe-char warnings for ``targets.register``.

    ``secret_ref`` and ``background_secret_ref`` are included only on ``whole=True``
    (human Console/REST) views so MCP and non-human/agent readers never receive
    them via ``params_echo``, ``preview.target``, ``quoted_values``, or
    ``target_warnings``.
    """
    name, aliases, secret_ref, background_secret_ref = _collect_register_fields(
        effect, include_secret_ref=whole
    )
    return _project_card(
        effect,
        name=name,
        aliases=aliases,
        secret_ref=secret_ref,
        background_secret_ref=background_secret_ref,
        whole=whole,
    )


def targets_update_card_as_read(effect: dict[str, Any], whole: bool) -> dict[str, Any]:
    """Attach quoted target identity fields and unsafe-char warnings for ``targets.update``.

    ``secret_ref`` and ``background_secret_ref`` are included only on ``whole=True``
    (human Console/REST) views so MCP and non-human/agent readers never receive
    them via ``params_echo``, ``preview.target``, ``preview.changes`` (including
    stored ``from``/``to`` values), ``quoted_values``, or ``target_warnings``.
    """
    name, aliases, secret_ref, background_secret_ref = _collect_update_fields(
        effect, include_secret_ref=whole
    )
    return _project_card(
        effect,
        name=name,
        aliases=aliases,
        secret_ref=secret_ref,
        background_secret_ref=background_secret_ref,
        whole=whole,
    )
