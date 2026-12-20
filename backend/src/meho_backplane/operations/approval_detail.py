# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Allowlisted approval details for credential-class operations (#7878).

An operation whose class is ``credential_read``, ``credential_mint``,
``credential_write``, or ``credential_use`` suppresses the generic
``params_echo`` default when it has no bespoke preview builder, because
a credential operation may carry secret values under non-secret parameter
names (such as ``data``, ``body``, or ``payload``).

A connector author can opt specific non-secret inputs into the approval
card (and agent preview) by setting ``x-meho-approval-detail: true`` on
those individual scalar (or scalar-list) fields in ``parameter_schema``.

Safety rules (enforced at registration and again fail-closed at call time):

* The value of ``x-meho-approval-detail`` must be ``true`` or ``false``.
* The mark may appear only on properties under ``properties`` (including
  nested object or array-of-objects ``properties``), never at the schema
  root or inside ``oneOf``/``anyOf``/``allOf``/``additionalProperties``.
* Secret-named fields (``is_secret_param_name`` / SNMP ``community``) may
  never carry ``x-meho-approval-detail: true``.
* Object-typed inputs may not carry ``x-meho-approval-detail: true`` on
  the object itself — mark only the specific non-secret child fields so
  free-form dicts can never sneak arbitrary secret keys onto a card.
* At call time, only explicitly marked scalar leaves (``str``, ``int``,
  ``float``, ``bool``, ``None``) are extracted, and the result still goes
  through the full connector-boundary redaction pipeline before storage.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final

from meho_backplane.broadcast.events import (
    has_snmp_word,
    is_secret_param_name,
    is_snmp_community_key,
)

if TYPE_CHECKING:
    from meho_backplane.db.models import EndpointDescriptor

__all__ = [
    "APPROVAL_DETAIL_MARKER",
    "extract_approval_details",
    "validate_approval_detail_inputs",
]

APPROVAL_DETAIL_MARKER: Final[str] = "x-meho-approval-detail"
"""Schema keyword marking a non-secret input safe to show on credential-op approval cards."""

_SCALAR_TYPES: Final[tuple[type, ...]] = (str, int, float, bool, type(None))


def _schema_is_object_like(schema: Mapping[str, Any]) -> bool:
    if "properties" in schema or "additionalProperties" in schema or "patternProperties" in schema:
        return True
    schema_type = schema.get("type")
    if schema_type == "object":
        return True
    return isinstance(schema_type, list) and "object" in schema_type


def _schema_is_array_of_objects(schema: Mapping[str, Any]) -> bool:
    items = schema.get("items")
    if isinstance(items, Mapping):
        return _schema_is_object_like(items)
    if isinstance(items, list):
        return any(isinstance(item, Mapping) and _schema_is_object_like(item) for item in items)
    return False


def _has_any_mark(schema: object) -> bool:
    """Return True if *schema* contains ``APPROVAL_DETAIL_MARKER`` anywhere; raise on non-bool."""
    if isinstance(schema, Mapping):
        mark = schema.get(APPROVAL_DETAIL_MARKER, False)
        if not isinstance(mark, bool):
            raise ValueError(f"{APPROVAL_DETAIL_MARKER} must be true or false, not {mark!r}")
        inside = [_has_any_mark(value) for value in schema.values()]
        return mark or any(inside)
    if isinstance(schema, list):
        return any([_has_any_mark(item) for item in schema])  # noqa: C419 - validate every item
    return False


def _validate_property_schema(
    op_id: str,
    name: str,
    prop_schema: object,
    siblings: Mapping[str, Any],
    *,
    in_snmp: bool,
) -> bool:
    """Validate one property sub-schema and return True if it carries any ``true`` mark."""
    if not isinstance(prop_schema, Mapping):
        if _has_any_mark(prop_schema):
            raise ValueError(f"op {op_id!r} has invalid {APPROVAL_DETAIL_MARKER} on {name!r}")
        return False

    mark = prop_schema.get(APPROVAL_DETAIL_MARKER, False)
    if not isinstance(mark, bool):
        raise ValueError(
            f"op {op_id!r} input {name!r}: {APPROVAL_DETAIL_MARKER} must be true or false, "
            f"not {mark!r}"
        )

    field_snmp = in_snmp or has_snmp_word(name)
    secret_named = is_secret_param_name(name) or is_snmp_community_key(
        siblings, name, in_snmp=in_snmp
    )

    if mark:
        if secret_named:
            raise ValueError(
                f"op {op_id!r} cannot set {APPROVAL_DETAIL_MARKER}: true on secret-named "
                f"input {name!r}"
            )
        if _schema_is_object_like(prop_schema):
            raise ValueError(
                f"op {op_id!r} cannot set {APPROVAL_DETAIL_MARKER}: true on object input "
                f"{name!r}; mark individual non-secret child properties instead"
            )
        if _schema_is_array_of_objects(prop_schema):
            raise ValueError(
                f"op {op_id!r} cannot set {APPROVAL_DETAIL_MARKER}: true on object-list input "
                f"{name!r}; mark individual non-secret child properties under items.properties"
            )

    found = mark
    nested_props = prop_schema.get("properties")
    if isinstance(nested_props, Mapping):
        for child_name, child_schema in nested_props.items():
            if not isinstance(child_name, str):
                continue
            if _validate_property_schema(
                op_id, child_name, child_schema, nested_props, in_snmp=field_snmp
            ):
                found = True

    items = prop_schema.get("items")
    if isinstance(items, Mapping):
        item_mark = items.get(APPROVAL_DETAIL_MARKER, False)
        if not isinstance(item_mark, bool):
            raise ValueError(
                f"op {op_id!r} input {name!r}.items: {APPROVAL_DETAIL_MARKER} must be true "
                f"or false, not {item_mark!r}"
            )
        if item_mark:
            if secret_named:
                raise ValueError(
                    f"op {op_id!r} cannot set {APPROVAL_DETAIL_MARKER}: true on secret-named "
                    f"input {name!r}"
                )
            if _schema_is_object_like(items):
                raise ValueError(
                    f"op {op_id!r} cannot set {APPROVAL_DETAIL_MARKER}: true on object items of "
                    f"{name!r}; mark individual non-secret child properties instead"
                )
            found = True
        item_props = items.get("properties")
        if isinstance(item_props, Mapping):
            for child_name, child_schema in item_props.items():
                if not isinstance(child_name, str):
                    continue
                if _validate_property_schema(
                    op_id, child_name, child_schema, item_props, in_snmp=field_snmp
                ):
                    found = True
        rest_items = {
            k: v for k, v in items.items() if k not in (APPROVAL_DETAIL_MARKER, "properties")
        }
        if _has_any_mark(rest_items):
            raise ValueError(
                f"op {op_id!r} has {APPROVAL_DETAIL_MARKER} in an unsupported schema position "
                f"under {name!r}.items"
            )
    elif _has_any_mark(items):
        raise ValueError(
            f"op {op_id!r} has {APPROVAL_DETAIL_MARKER} in an unsupported items schema under "
            f"{name!r}"
        )

    rest_prop = {
        k: v
        for k, v in prop_schema.items()
        if k not in (APPROVAL_DETAIL_MARKER, "properties", "items")
    }
    if _has_any_mark(rest_prop):
        raise ValueError(
            f"op {op_id!r} has {APPROVAL_DETAIL_MARKER} in an unsupported schema position "
            f"under {name!r}"
        )
    return found


def validate_approval_detail_inputs(op_id: str, parameter_schema: object) -> frozenset[str]:
    """Validate ``x-meho-approval-detail`` marks in *parameter_schema*.

    Returns the set of top-level input names that carry at least one valid
    ``x-meho-approval-detail: true`` mark (directly or on a nested property).
    Raises :class:`ValueError` on any invalid mark so broken schemas fail
    fast at registration.
    """
    if not _has_any_mark(parameter_schema):
        return frozenset()
    if not isinstance(parameter_schema, Mapping):
        raise ValueError(f"op {op_id!r} has {APPROVAL_DETAIL_MARKER} outside a schema object")
    properties = parameter_schema.get("properties")
    if not isinstance(properties, Mapping):
        raise ValueError(
            f"op {op_id!r} has {APPROVAL_DETAIL_MARKER} outside top-level properties; "
            "put the mark on non-secret properties under properties"
        )
    rest = {k: v for k, v in parameter_schema.items() if k != "properties"}
    if _has_any_mark(rest):
        raise ValueError(
            f"op {op_id!r} has {APPROVAL_DETAIL_MARKER} outside properties; "
            "put the mark on individual non-secret properties"
        )
    marked: set[str] = set()
    for name, prop_schema in properties.items():
        if not isinstance(name, str):
            continue
        if _validate_property_schema(op_id, name, prop_schema, properties, in_snmp=False):
            marked.add(name)
    if not marked:
        raise ValueError(
            f"op {op_id!r} has {APPROVAL_DETAIL_MARKER} with no valid marked input under properties"
        )
    return frozenset(marked)


@lru_cache(maxsize=1024)
def _validated_inputs_for_schema_text(op_id: str, schema_text: str) -> frozenset[str] | None:
    try:
        return validate_approval_detail_inputs(op_id, json.loads(schema_text))
    except ValueError:
        return None


class _MalformedValueError(Exception):
    """Raised when a runtime value violates the marked schema shape (fail closed)."""


def _has_visible_detail(value: Any) -> bool:
    """Return True when *value* contains at least one concrete non-placeholder detail."""
    if isinstance(value, dict):
        return any(_has_visible_detail(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_visible_detail(item) for item in value)
    return True


def _extract_value(
    prop_schema: Mapping[str, Any],
    value: Any,
    *,
    in_snmp: bool,
) -> tuple[bool, Any]:
    """Extract only marked scalar/nested values from *value*; return ``(present, extracted)``.

    Raises :class:`_MalformedValueError` whenever a value violates the marked
    schema shape so callers fail closed instead of silently dropping entries.
    """
    mark = prop_schema.get(APPROVAL_DETAIL_MARKER) is True
    if mark:
        if isinstance(value, _SCALAR_TYPES):
            return True, value
        if isinstance(value, list):
            scalars = [item for item in value if isinstance(item, _SCALAR_TYPES)]
            if len(scalars) == len(value):
                return True, scalars
            raise _MalformedValueError
        raise _MalformedValueError

    nested_props = prop_schema.get("properties")
    if isinstance(nested_props, Mapping):
        if not isinstance(value, Mapping):
            raise _MalformedValueError
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _MalformedValueError
            child_schema = nested_props.get(key)
            if not isinstance(child_schema, Mapping):
                continue
            if is_secret_param_name(key) or is_snmp_community_key(value, key, in_snmp=in_snmp):
                continue
            ok, extracted = _extract_value(
                child_schema, item, in_snmp=in_snmp or has_snmp_word(key)
            )
            if ok:
                out[key] = extracted
        return (bool(out), out) if out else (False, None)

    items_schema = prop_schema.get("items")
    if isinstance(items_schema, Mapping):
        if not isinstance(value, list):
            raise _MalformedValueError
        if items_schema.get(APPROVAL_DETAIL_MARKER) is True:
            scalars = [item for item in value if isinstance(item, _SCALAR_TYPES)]
            if len(scalars) == len(value):
                return True, scalars
            raise _MalformedValueError
        item_props = items_schema.get("properties")
        if isinstance(item_props, Mapping):
            rows: list[dict[str, Any]] = []
            for elem in value:
                if not isinstance(elem, Mapping):
                    raise _MalformedValueError
                ok, extracted = _extract_value(items_schema, elem, in_snmp=in_snmp)
                if ok and isinstance(extracted, dict):
                    rows.append(extracted)
                else:
                    # Preserve every valid row's position even when only unmarked
                    # fields were supplied so the approver sees the true count.
                    rows.append({})
            return (True, rows) if rows else (False, None)
    return False, None


def extract_approval_details(
    descriptor: EndpointDescriptor,
    params: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return the allowlisted non-secret subset of *params* for *descriptor*, or ``{}``.

    Fails closed to ``{}`` when *descriptor* has no ``parameter_schema``,
    has no valid ``x-meho-approval-detail: true`` marks, or has a broken
    mark in its stored schema.
    """
    if not isinstance(params, Mapping) or not params:
        return {}
    schema: Any = getattr(descriptor, "parameter_schema", None)
    if not isinstance(schema, Mapping) or not schema:
        return {}
    try:
        text = json.dumps(schema, sort_keys=True)
    except (TypeError, ValueError):
        return {}
    marked = _validated_inputs_for_schema_text(descriptor.op_id, text)
    if not marked:
        return {}
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return {}
    out: dict[str, Any] = {}
    try:
        for name in sorted(marked):
            if name not in params:
                continue
            if is_secret_param_name(name) or is_snmp_community_key(params, name, in_snmp=False):
                continue
            prop_schema = properties.get(name)
            if not isinstance(prop_schema, Mapping):
                continue
            ok, extracted = _extract_value(prop_schema, params[name], in_snmp=has_snmp_word(name))
            if ok:
                out[name] = extracted
    except _MalformedValueError:
        return {}
    return out if _has_visible_detail(out) else {}
