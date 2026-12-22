# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Free-text fields of an operation, wrapped only when an agent reads them.

A connector declares which fields of an operation's answer hold free text
that somebody else wrote: an event message, a comment, a log line
(:func:`register_untrusted_text_fields`). MEHO then puts each of those
values into the vendor envelope of :mod:`meho_backplane.untrusted_text`.

It does so at the **read boundary**, as the last step before an agent gets
the answer. The redaction, the reducer, the stored result, the audit row
and the REST and CLI answers all keep the plain redacted value. So size
limits, filters, sorting, paging and ids work on the real value, and a
result stored before a declaration existed is wrapped too.

Two builders cover the answers an agent gets:

* :func:`agent_answer` (MCP) and :func:`wrapped_answer` (a hosted agent run)
  -- a ``call_operation`` answer: inline, a summary with its sample rows, an
  error, a finished background run, an approved request;
* :class:`StoredText` -- the rows and values ``result_query`` reads back.

An operation without a declaration keeps its answer as it is. See the
decision ``docs/decisions/2026-12-22-untrusted-vendor-text-fields.md``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from meho_backplane.operations._vendor_text import wrap_vendor_error_text
from meho_backplane.untrusted_text import (
    neutralise_delimiters,
    with_data_notice,
    wrap_text_keys,
    wrap_vendor_strings,
)

__all__ = [
    "NO_NAME_FIELD",
    "StoredText",
    "agent_answer",
    "register_untrusted_text_fields",
    "untrusted_text_fields_of",
    "wrapped_answer",
]

#: The name a text without a field name is declared under: a bare text
#: answer, or a list of texts at the top of the answer. MEHO stores and
#: shows such a text under this name.
NO_NAME_FIELD: Final[str] = "value"

#: Keys MEHO itself writes at the top of a reduced summary. A declared field
#: with the same name does not touch them.
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "source_key",
        "sample_note",
        "result_object_truncations",
        "result_object_note",
        "result_record",
        "root_type",
        "top_level_fields",
        "parts_not_inline",
        "parts_note",
    }
)

#: Summary keys that hold values of the reduced rows under another name.
_ROW_VALUE_KEYS: Final[frozenset[str]] = frozenset({"items", "failed", "in_progress"})

#: The keys of the document MEHO stores for a large vendor error
#: (:mod:`meho_backplane.operations._upstream_error_handle`), and the ones
#: of them that hold the vendor's text.
_ERROR_DOCUMENT_KEYS: Final[frozenset[str]] = frozenset(
    {"http_status", "error_code", "upstream_error", "extracted"}
)
_ERROR_DOCUMENT_TEXT: Final[frozenset[str]] = frozenset({"upstream_error", "extracted"})

_FIELDS: Final[dict[str, frozenset[str]]] = {}


def register_untrusted_text_fields(op_id: str, field_names: Iterable[str]) -> None:
    """Declare the answer fields of *op_id* that hold free text somebody else wrote.

    A name counts at every depth of the answer. Everything under a declared
    field is wrapped, so declare the field that holds the text, not an object
    that also holds ids. An id that a later call needs must stay undeclared.
    A field that mixes an id and prose is declared: the whole value is
    wrapped. Text with no field name is declared as :data:`NO_NAME_FIELD`.
    An operation with a ``result_digest`` whose ``name_field`` is declared
    also declares ``in_progress``, where the digest lists those names.

    Call it at import. Registering again replaces the earlier set. A single
    text instead of a list, or an empty name, is refused: it would declare
    nothing useful and leave the text without its envelope.
    """
    if isinstance(field_names, str):
        raise TypeError(f"{op_id}: untrusted text fields must be a list of names, not one text")
    names = frozenset(field_names)
    if not all(isinstance(name, str) and name for name in names):
        raise ValueError(f"{op_id}: every untrusted text field needs a name")
    _FIELDS[op_id] = names


def untrusted_text_fields_of(op_id: object) -> frozenset[str]:
    """The declared free-text fields of *op_id*; empty when none were declared."""
    return _FIELDS.get(op_id, frozenset()) if isinstance(op_id, str) else frozenset()


def _wrap_named(value: Any, names: frozenset[str]) -> Any:
    """*value* with everything under a field in *names* wrapped, at every depth."""
    if isinstance(value, Mapping):
        return {
            key: wrap_vendor_strings(item) if key in names else _wrap_named(item, names)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_wrap_named(item, names) for item in value]
    return value


def _wrap_rows(rows: Iterable[Any], names: frozenset[str], source_key: object) -> list[Any]:
    """*rows* of a list answer; the whole row when the list itself is declared."""
    if isinstance(source_key, str) and source_key in names:
        return [wrap_vendor_strings(row) for row in rows]
    return [_wrap_named(row, names) for row in rows]


def _wrap_counts(
    counts: Mapping[Any, Any],
    names: frozenset[str],
    *,
    list_declared: bool,
    counts_declared: bool,
) -> dict[Any, Any]:
    """Wrap a rows-summary ``counts`` mapping, keeping tally keys and a declared ``counts`` safe."""
    out: dict[Any, Any] = {}
    for column, tally in counts.items():
        if (list_declared or column in names) and isinstance(tally, Mapping):
            wrapped: Any = wrap_text_keys(tally)
        elif counts_declared or column in names:
            wrapped = wrap_vendor_strings(tally)
        else:
            wrapped = _wrap_named(tally, names)
        key = (
            neutralise_delimiters(column) if counts_declared and isinstance(column, str) else column
        )
        if counts_declared:
            base, number = key, 2
            while key in out:
                key = f"{base} ({number})"
                number += 1
        out[key] = wrapped
    return out


def _wrap_summary(summary: Mapping[str, Any], names: frozenset[str]) -> dict[str, Any]:
    """The inline summary of a reduced answer (:mod:`.jsonflux_reducer`).

    ``counts`` holds row values as dict keys, per column, so there the keys
    are wrapped. When the reduced list itself is declared, its name is only
    left in ``source_key``, and each copy of a row value is wrapped.
    """
    source_key = summary.get("source_key")
    list_declared = isinstance(source_key, str) and source_key in names
    is_rows_summary = "sample_rows_returned" in summary
    out: dict[str, Any] = {}
    for key, value in summary.items():
        if key in _SUMMARY_KEYS:
            out[key] = value
        elif is_rows_summary and key == "counts" and isinstance(value, Mapping):
            out[key] = _wrap_counts(
                value, names, list_declared=list_declared, counts_declared=key in names
            )
        elif (
            is_rows_summary
            and key == "status_counts"
            and list_declared
            and isinstance(value, Mapping)
        ):
            out[key] = wrap_text_keys(value)
        elif key in names or (list_declared and key in _ROW_VALUE_KEYS):
            out[key] = wrap_vendor_strings(value)
        else:
            out[key] = _wrap_named(value, names)
    return out


def _wrap_result(result: Any, names: frozenset[str], *, has_handle: bool) -> Any:
    if isinstance(result, Mapping):
        if has_handle and ("sample_rows_returned" in result or "result_record" in result):
            return _wrap_summary(result, names)
        return _wrap_named(result, names)
    if isinstance(result, list) and NO_NAME_FIELD in names:
        return [
            wrap_vendor_strings(item) if not isinstance(item, Mapping) else _wrap_named(item, names)
            for item in result
        ]
    return _wrap_named(result, names)


def wrapped_answer(answer: Mapping[str, Any]) -> dict[str, Any]:
    """Return a ``call_operation`` answer with the declared free text wrapped.

    *answer* is an ``OperationResult`` dict with plain values. The copy has
    the declared fields of its ``op_id`` wrapped, and the vendor's part of an
    error for such an operation. *answer* itself does not change. Call it
    once, as the last step: a value wrapped twice would show neutralised
    markers. A hosted agent run gets this answer.
    """
    out = dict(answer)
    names = untrusted_text_fields_of(out.get("op_id"))
    if names:
        result, handle = out.get("result"), out.get("handle")
        out["result"] = _wrap_result(result, names, has_handle=handle is not None)
        if isinstance(handle, Mapping) and handle.get("sample_rows"):
            extras = out.get("extras")
            source_key = (
                result.get("source_key")
                if isinstance(result, Mapping)
                else (extras.get("source_key") if isinstance(extras, Mapping) else None)
            )
            out["handle"] = {
                **handle,
                "sample_rows": _wrap_rows(handle["sample_rows"], names, source_key),
            }
        if out.get("status") != "ok":
            out["error"], out["extras"] = wrap_vendor_error_text(
                out.get("error"), out.get("extras") or {}
            )
    return out


def agent_answer(answer: Mapping[str, Any]) -> dict[str, Any]:
    """:func:`wrapped_answer` plus ``data_notice``: what the MCP tool sends."""
    return with_data_notice(wrapped_answer(answer))


@dataclass(frozen=True, slots=True)
class StoredText:
    """Wraps what an agent reads back from one stored result.

    *op_id* and *source_key* come from the stored record: the operation that
    made it, and the name of the list its rows came from.
    """

    op_id: str | None
    source_key: str | None = None

    def rows(self, rows: list[Any], *, renamed: Mapping[str, str] | None = None) -> list[Any]:
        """The rows of a page or a query. *renamed* maps an output column to its stored field."""
        names = untrusted_text_fields_of(self.op_id)
        if not names:
            return rows
        extra = {column for column, field in (renamed or {}).items() if field in names}
        return _wrap_rows(rows, names | extra, self.source_key)

    def no_match(self, block: dict[str, Any]) -> dict[str, Any]:
        """The ``no_match`` block of a query: its ``values`` are stored values per field."""
        names = untrusted_text_fields_of(self.op_id)
        if not names:
            return block
        return {**block, "values": _wrap_rows([block["values"]], names, self.source_key)[0]}

    def at_path(self, value: Any, tokens: list[str], document: Any) -> Any:
        """The *value* a ``path`` read found in *document* under *tokens*.

        The path can end inside a declared field, where the value no longer
        carries the name, so the names on the way there count too.
        """
        names = untrusted_text_fields_of(self.op_id)
        if not names:
            return value
        if isinstance(document, Mapping):
            if document.keys() == _ERROR_DOCUMENT_KEYS:
                names |= _ERROR_DOCUMENT_TEXT
            inside = not names.isdisjoint(tokens)
        else:
            inside = NO_NAME_FIELD in names or not names.isdisjoint(tokens)
        return wrap_vendor_strings(value) if inside else _wrap_named(value, names)
