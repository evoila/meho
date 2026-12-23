# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The extra settings and the default port a connector declares, in the target form.

A connector class can declare ``summary``, ``default_port`` and ``target_fields``
(:mod:`meho_backplane.connectors.target_form`). When a person picks a product,
the console target form shows what the class declares:

* the one-line summary under the product;
* one input for each extra setting, with its label, help text and a
  "required" mark;
* the declared port, filled in when the person has not typed one.

The values go into the target's ``extras``. A product whose classes declare
nothing shows the form as before. When the classes of one product declare
different settings, the form asks which class the target uses and stores the
answer as ``preferred_impl_id``.

This module only reads the declarations. It reads no secret and writes
nothing: the target is saved by ``create_target`` and ``update_target`` like
before. The Keycloak realm keeps its own input
(:mod:`meho_backplane.ui.routes.connectors.forms_realm`), so a declared field
named ``managed_realm`` is not shown for a Keycloak target.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from meho_backplane.api.v1.connectors_target_form import _classes_for
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.target_form import TargetField
from meho_backplane.ui.routes.connectors.forms_realm import is_keycloak

__all__ = [
    "EXTRA_PREFIX",
    "DeclaredForm",
    "check_declared",
    "check_declared_changes",
    "declared_view",
    "extra_values_from",
    "load_declared",
    "port_after_product_change",
]

#: Every declared setting is posted as ``extra__<key>``.
EXTRA_PREFIX = "extra__"

_REQUIRED = "This setting is required."


@dataclass(frozen=True)
class DeclaredForm:
    """What the connector classes of one product declare for the form."""

    classes: tuple[type[Connector], ...]
    chosen: type[Connector]
    fields: tuple[TargetField, ...]
    #: True when the classes of the product declare different settings.
    needs_choice: bool


def _signature(cls: type[Connector]) -> tuple[object, object]:
    return (cls.default_port, cls.target_fields)


def _versioned_id(cls: type[Connector]) -> str:
    return f"{cls.impl_id}-{cls.version}"


def _is_class(cls: type[Connector], impl_id: str | None) -> bool:
    """True when *impl_id* names *cls*, in the bare or the versioned form.

    The connector resolver accepts the same two forms.
    """
    return impl_id is not None and impl_id in {cls.impl_id, _versioned_id(cls)}


def _fields_of(cls: type[Connector], product: str) -> tuple[TargetField, ...]:
    return tuple(
        f
        for f in (cls.target_fields or ())
        if not (f.key == "managed_realm" and is_keycloak(product))
    )


async def load_declared(
    operator: Operator, product: str, impl_id: str | None = None
) -> DeclaredForm | None:
    """The declarations for *product*, or ``None`` when no class declares anything."""
    wanted = product.strip().lower()
    if not wanted:
        return None
    classes = tuple(await _classes_for(operator, wanted))
    if not classes:
        return None
    needs_choice = len({_signature(c) for c in classes}) > 1
    chosen = next((c for c in classes if needs_choice and _is_class(c, impl_id)), classes[0])
    fields = _fields_of(chosen, wanted)
    if not (needs_choice or fields or chosen.summary or chosen.default_port):
        return None
    return DeclaredForm(classes=classes, chosen=chosen, fields=fields, needs_choice=needs_choice)


def extra_values_from(items: Mapping[str, str]) -> dict[str, str]:
    """The posted ``extra__<key>`` values, by field name."""
    return {k: v for k, v in items.items() if k.startswith(EXTRA_PREFIX)}


def _raw_value(
    field: TargetField, values: Mapping[str, object], stored: Mapping[str, Any]
) -> object:
    name = EXTRA_PREFIX + field.key
    if name in values:
        return values[name]
    if field.key in stored:
        return stored[field.key]
    return field.default


def _bool_checked(raw: object, *, from_posted: bool) -> bool:
    """True when an optional boolean checkbox renders checked.

    A stored value (or default) checks the box only when it is the Python
    boolean ``True``, never a string like ``"true"`` or an integer like ``1``.
    A posted form value is always a string (``"true"`` / ``"false"``).
    """
    if from_posted:
        return raw is True or (isinstance(raw, str) and raw.strip().lower() == "true")
    return raw is True


def _required_bool_value(raw: object, *, from_posted: bool) -> str:
    """The selected value (``"true"``, ``"false"``, or ``""``) for a required boolean."""
    if from_posted:
        if isinstance(raw, bool):
            return "true" if raw else "false"
        if raw is None:
            return ""
        return str(raw).strip().lower()
    if raw is True:
        return "true"
    if raw is False:
        return "false"
    return ""


def _stored_extra_choice(field: TargetField, stored: Mapping[str, Any]) -> str | None:
    """An unrecognized non-empty stored choice value, kept selectable on edit."""
    if field.kind != "choice" or field.key not in stored:
        return None
    raw = stored[field.key]
    if raw is None:
        return None
    text = str(raw)
    return text if text and text not in field.choices else None


def declared_view(
    declared: DeclaredForm,
    *,
    values: Mapping[str, object],
    stored: Mapping[str, Any] | None = None,
    errors: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The template context of the declared part of the form.

    A typed value wins over a stored value, and a stored value over the
    declared default.
    """
    stored = stored or {}
    errors = errors or {}
    fields = []
    for f in declared.fields:
        name = EXTRA_PREFIX + f.key
        from_posted = name in values
        raw = _raw_value(f, values, stored)
        choices = list(f.choices)
        extra_choice = _stored_extra_choice(f, stored)
        if extra_choice is not None:
            choices.append(extra_choice)
        if f.kind == "boolean" and f.required:
            value = _required_bool_value(raw, from_posted=from_posted)
            checked = value == "true"
        elif f.kind == "boolean":
            checked = _bool_checked(raw, from_posted=from_posted)
            value = "true" if checked else "false"
        else:
            value = "" if raw is None else str(raw)
            checked = False
        fields.append(
            {
                "name": name,
                "label": f.label,
                "help": f.help,
                "required": f.required,
                "kind": f.kind,
                "choices": choices,
                "value": value,
                "checked": checked,
                "error": errors.get(name),
            }
        )
    return {
        "summary": declared.chosen.summary,
        "default_port": declared.chosen.default_port,
        "fields": fields,
        "impl_choices": (
            [
                {"value": _versioned_id(c), "impl_id": c.impl_id, "version": c.version}
                for c in declared.classes
            ]
            if declared.needs_choice
            else None
        ),
        "chosen_impl_id": _versioned_id(declared.chosen),
        "impl_error": errors.get("preferred_impl_id"),
    }


def _read_field(f: TargetField, raw: str | None) -> tuple[Any, str | None]:
    """The value to store for one field, or ``None`` and an error text."""
    text = (raw or "").strip()
    if f.kind == "boolean":
        lowered = text.lower()
        if f.required:
            if not lowered:
                return None, _REQUIRED
            if lowered == "true":
                return True, None
            if lowered == "false":
                return False, None
            return None, "Pick one of the listed values."
        return lowered == "true", None
    if not text:
        return None, (_REQUIRED if f.required else None)
    if f.kind == "number":
        try:
            return int(text), None
        except ValueError:
            return None, "Enter a whole number."
    if f.kind == "choice" and text not in f.choices:
        return None, "Pick one of the listed values."
    return text, None


def _is_untouched(f: TargetField, posted: Mapping[str, str], stored: Mapping[str, Any]) -> bool:
    """True when the submitted edit value matches what the form rendered for *f*."""
    name = EXTRA_PREFIX + f.key
    has_stored = f.key in stored
    if f.kind == "boolean":
        if f.required:
            if not has_stored:
                return False
            rendered = _required_bool_value(stored[f.key], from_posted=False)
            if not rendered:
                return False
            return (
                name in posted and _required_bool_value(posted[name], from_posted=True) == rendered
            )
        initial = stored[f.key] if has_stored else f.default
        return _bool_checked(initial, from_posted=False) == _bool_checked(
            posted.get(name, ""), from_posted=True
        )
    posted_raw = posted.get(name)
    if has_stored:
        stored_raw = stored[f.key]
        rendered_text = "" if stored_raw is None else str(stored_raw)
        if f.required and not rendered_text.strip():
            return False
        return (posted_raw or "") == rendered_text
    if f.required:
        return False
    rendered_default = "" if f.default is None else str(f.default)
    return (posted_raw or "") == rendered_default


def _check_impl_choice(
    declared: DeclaredForm, impl_choice: str | None, errors: dict[str, str]
) -> str | None:
    if not declared.needs_choice:
        return None
    if any(_is_class(c, impl_choice) for c in declared.classes):
        return impl_choice
    errors["preferred_impl_id"] = "Pick one of the listed connectors."
    return None


def check_declared(
    declared: DeclaredForm, posted: Mapping[str, str], impl_choice: str | None
) -> tuple[dict[str, Any], str | None, dict[str, str]]:
    """Read the declared settings from the posted create form.

    Returns ``(extras, preferred_impl_id, errors)``. ``extras`` holds the fields
    that have a value (an empty optional field is left out); ``errors`` is keyed
    by the form field name.
    """
    extras: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for f in declared.fields:
        name = EXTRA_PREFIX + f.key
        value, error = _read_field(f, posted.get(name))
        if error is not None:
            errors[name] = error
        elif value is not None:
            extras[f.key] = value
    impl = _check_impl_choice(declared, impl_choice, errors)
    return extras, impl, errors


def check_declared_changes(
    declared: DeclaredForm,
    posted: Mapping[str, str],
    impl_choice: str | None,
    stored: Mapping[str, Any],
) -> tuple[dict[str, Any], str | None, dict[str, str]]:
    """Read only the changed declared settings from the posted edit form.

    Returns ``(extras_changes, preferred_impl_id, errors)``. A field whose
    submitted value matches what the form rendered from *stored* is left out
    of ``extras_changes`` so untouched settings (including whitespace-padded
    strings, empty strings, unrecognized choice values, or non-boolean flags)
    are never clobbered. A cleared optional field that was stored gets ``None``
    so ``extras_changes`` removes it under the row lock.
    """
    changes: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for f in declared.fields:
        if _is_untouched(f, posted, stored):
            continue
        name = EXTRA_PREFIX + f.key
        value, error = _read_field(f, posted.get(name))
        if error is not None:
            errors[name] = error
        elif value is not None:
            changes[f.key] = value
        elif f.key in stored:
            changes[f.key] = None
    impl = _check_impl_choice(declared, impl_choice, errors)
    return changes, impl, errors


def port_after_product_change(
    typed: str | None, previous_default: str | None, new: int | None
) -> str:
    """The port to show after the product (or class) changed.

    The declared port replaces an empty port and a port that was only the
    earlier declared one. A port the person typed stays: typing in the port
    input clears ``declared_port`` in the browser, so a typed port never
    counts as the earlier declared one.
    """
    text = (typed or "").strip()
    if text and text != (previous_default or "").strip():
        return text
    return "" if new is None else str(new)
