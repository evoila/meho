# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The one way MEHO words a refused input: the field and the kind of error.

Every refusal of an input that reaches an answer, a stored result, an audit
row or a log line is built here. A refusal names:

* the **field path**, each part cut to :data:`PATH_PART_CAP` characters and
  the whole path to :data:`PATH_CAP` characters, because a part can be a map
  key the caller sent;
* the **kind** of error (the pydantic error type or the JSON Schema keyword);
* a message only when the library builds it from the schema alone, for a
  kind on a list that a person wrote (:data:`_KINDS_WITH_SAFE_MESSAGE`).

It never holds the input, a message that a custom validator built (a
``value_error`` can quote the value), or a part of the input that the
library quotes (a tagged-union tag, a JSON Schema message).

* :func:`refusal_text` — one line for an exception message.
* :func:`refusal_lines` — the same, one line per error, for a list answer.
* :func:`refusal_entries` — the error list of a pydantic or FastAPI
  refusal, for a structured answer such as the REST 422 body.
* :func:`refusal_path` / :func:`cut_key` — the path rule alone.
* :func:`placed_path` — the path rule for a text that MEHO stores: a map
  key that the caller sent is named by its place (``<key 2>``), not by its
  text. :func:`key_place` names one such key.
* :func:`error_text` — the text of any caught error, with this rule for a
  refused input.

A check whose message never holds the input raises a subclass of
:class:`FixedMessageError`; its message then stays in the refusal.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

import jsonschema
from pydantic import ValidationError

__all__ = [
    "PATH_CAP",
    "PATH_PART_CAP",
    "FixedMessageError",
    "cut_key",
    "error_text",
    "key_place",
    "placed_path",
    "refusal_entries",
    "refusal_lines",
    "refusal_path",
    "refusal_text",
]

#: Most characters one part of a field path keeps.
PATH_PART_CAP: Final[int] = 40
#: Most characters a whole field path keeps.
PATH_CAP: Final[int] = 120
#: Most characters one refusal line keeps.
_TEXT_CAP: Final[int] = 2000
_CUT_MARK: Final[str] = "…"

#: The message shown for a kind whose own message can hold input.
_NO_MESSAGE: Final[str] = "the value is not valid"

#: Pydantic kinds whose message is built from the schema alone. A person wrote
#: this list: a kind that is not on it (also one that a later pydantic version
#: adds) gets :data:`_NO_MESSAGE`. Left out on purpose, because the message or
#: ``ctx`` can hold the input or text built from it: ``assertion_error``,
#: ``bytes_invalid_encoding``, ``datetime_object_invalid``,
#: ``get_attribute_error``, ``iteration_error``, ``json_invalid``,
#: ``mapping_type``, ``no_such_attribute``, ``timezone_offset``,
#: ``union_tag_invalid``, ``uuid_parsing`` and ``value_error``.
_KINDS_WITH_SAFE_MESSAGE: Final[frozenset[str]] = frozenset(
    {
        "arguments_type",
        "bool_parsing",
        "bool_type",
        "bytes_too_long",
        "bytes_too_short",
        "bytes_type",
        "callable_type",
        "complex_str_parsing",
        "complex_type",
        "dataclass_exact_type",
        "dataclass_type",
        "date_from_datetime_inexact",
        "date_from_datetime_parsing",
        "date_future",
        "date_parsing",
        "date_past",
        "date_type",
        "datetime_from_date_parsing",
        "datetime_future",
        "datetime_parsing",
        "datetime_past",
        "datetime_type",
        "decimal_max_digits",
        "decimal_max_places",
        "decimal_parsing",
        "decimal_type",
        "decimal_whole_digits",
        "default_factory_not_called",
        "dict_type",
        "enum",
        "extra_forbidden",
        "finite_number",
        "float_parsing",
        "float_type",
        "frozen_field",
        "frozen_instance",
        "frozen_set_type",
        "greater_than",
        "greater_than_equal",
        "int_from_float",
        "int_parsing",
        "int_parsing_size",
        "int_type",
        "invalid_key",
        "is_instance_of",
        "is_subclass_of",
        "iterable_type",
        "json_type",
        "less_than",
        "less_than_equal",
        "list_type",
        "literal_error",
        "missing",
        "missing_argument",
        "missing_keyword_only_argument",
        "missing_positional_only_argument",
        "missing_sentinel_error",
        "model_attributes_type",
        "model_type",
        "multiple_argument_values",
        "multiple_of",
        "needs_python_object",
        "none_required",
        "recursion_loop",
        "set_item_not_hashable",
        "set_type",
        "string_not_ascii",
        "string_pattern_mismatch",
        "string_sub_type",
        "string_too_long",
        "string_too_short",
        "string_type",
        "string_unicode",
        "time_delta_parsing",
        "time_delta_type",
        "time_parsing",
        "time_type",
        "timezone_aware",
        "timezone_naive",
        "too_long",
        "too_short",
        "tuple_type",
        "unexpected_keyword_argument",
        "unexpected_positional_argument",
        "union_tag_not_found",
        "url_parsing",
        "url_scheme",
        "url_syntax_violation",
        "url_too_long",
        "url_type",
        "uuid_type",
        "uuid_version",
    }
)


class FixedMessageError(ValueError):
    """A refusal whose message is fixed text: it never holds the input.

    A pydantic ``value_error`` raised with a subclass of this keeps its
    message in :func:`refusal_text` and :func:`refusal_entries`.
    """


def _cut(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[: cap - 1] + _CUT_MARK


def cut_key(part: object) -> str:
    """One part of a field path, cut to :data:`PATH_PART_CAP` characters.

    A character that cannot be encoded as UTF-8 (a lone surrogate from a
    JSON escape) is written as a backslash escape, so the answer can be sent.
    """
    text = str(part).encode("utf-8", "backslashreplace").decode("utf-8")
    return _cut(text, PATH_PART_CAP)


def refusal_path(parts: Iterable[object], *, empty: str = "params") -> str:
    """The field path ``a.b[0].c``, each part and the whole path cut; *empty* when none."""
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            key = cut_key(part)
            path += f".{key}" if path else key
    return _cut(path, PATH_CAP) if path else empty


def _message_is_safe(error: Mapping[str, Any]) -> bool:
    if str(error.get("type", "")) in _KINDS_WITH_SAFE_MESSAGE:
        return True
    ctx = error.get("ctx")
    return isinstance(ctx, Mapping) and isinstance(ctx.get("error"), FixedMessageError)


def _safe_message(error: Mapping[str, Any]) -> str:
    return str(error.get("msg") or _NO_MESSAGE) if _message_is_safe(error) else _NO_MESSAGE


def refusal_entries(errors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The errors of a pydantic or FastAPI refusal, with no input in them.

    Each entry keeps the keys it had (``loc``, ``msg``, ``type``, and
    ``ctx`` / ``url`` when present) except ``input``. ``loc`` holds cut
    parts. ``msg`` and ``ctx`` stay only for a kind whose message comes
    from the schema, or a :class:`FixedMessageError`; any other kind gets
    a fixed message and no ``ctx``.
    """
    entries: list[dict[str, Any]] = []
    for error in errors:
        safe = _message_is_safe(error)
        entry: dict[str, Any] = {}
        for key, value in error.items():
            if key == "input" or (key == "ctx" and not safe):
                continue
            if key == "loc":
                entry[key] = [part if isinstance(part, int) else cut_key(part) for part in value]
            elif key == "msg":
                entry[key] = _safe_message(error)
            else:
                entry[key] = value
        entries.append(entry)
    return entries


def key_place(node: Mapping[Any, Any], key: object) -> str:
    """Name *key* of the map *node* by its place (``<key 2>``), not by its text."""
    return f"<key {list(node).index(key) + 1}>"


def placed_path(loc: Sequence[object], sent: Mapping[str, Any], *, kind: str = "") -> str:
    """:func:`refusal_path`, with each map key that the caller sent named by its place.

    *sent* is the input that was checked. A part of *loc* that is a key of a
    map in *sent* is written as ``<key N>`` (N counted from 1, in the order
    the caller sent the keys), not as its text. A key of *sent* itself stays
    as it is, because it is a field name, except for an ``extra_forbidden``
    *kind*: then it is a name the schema does not know. Any other part comes
    from the schema (a field name, or a pydantic mark such as ``[key]``).
    """
    parts: list[object] = []
    node: object = sent
    for depth, part in enumerate(loc):
        if isinstance(part, int):
            parts.append(part)
            listed = isinstance(node, list | tuple) and -len(node) <= part < len(node)
            node = node[part] if isinstance(node, list | tuple) and listed else None
        elif isinstance(node, Mapping) and part in node:
            field = depth == 0 and kind != "extra_forbidden"
            parts.append(part if field else key_place(node, part))
            node = node[part]
        else:
            parts.append(part)
            node = None
    return refusal_path(parts)


def refusal_lines(exc: ValidationError, *, sent: Mapping[str, Any] | None = None) -> list[str]:
    """One line per error of a pydantic refusal: ``<path>: <message> (<kind>)``.

    With *sent* (the checked input), a map key the caller sent is named by
    its place (:func:`placed_path`): use it for a text that MEHO stores.
    """
    lines = []
    for error in exc.errors(include_input=False, include_url=False):
        kind = str(error["type"])
        path = (
            refusal_path(error["loc"])
            if sent is None
            else placed_path(error["loc"], sent, kind=kind)
        )
        lines.append(f"{path}: {_safe_message(error)} ({kind})")
    return lines


def _schema_text(exc: jsonschema.ValidationError) -> str:
    # The import is here: ``_param_errors`` imports ``_errors``, which imports this module.
    from meho_backplane.operations._param_errors import describe_violation

    entry = describe_violation(exc)
    return f"{refusal_path(exc.absolute_path)}: {entry['expected']} ({entry['validator']})"


def refusal_text(
    exc: ValidationError | jsonschema.ValidationError,
    *,
    sent: Mapping[str, Any] | None = None,
) -> str:
    """One line for a refused input: each field path and kind of error, never the input.

    A pydantic refusal lists every error; a JSON Schema refusal is the one
    error the validator raised. ``str()`` of either holds the input. With
    *sent*, a pydantic path names a sent map key by its place
    (:func:`placed_path`).
    """
    if isinstance(exc, ValidationError):
        return _cut("; ".join(refusal_lines(exc, sent=sent)), _TEXT_CAP)
    return _cut(_schema_text(exc), _TEXT_CAP)


def error_text(exc: BaseException) -> str:
    """:func:`refusal_text` for a refused input, ``str(exc)`` for any other error."""
    if isinstance(exc, ValidationError | jsonschema.ValidationError):
        return refusal_text(exc)
    return str(exc)
