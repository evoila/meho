# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hide in a shown preview what the run form hides while a person types it.

The preview masks a secret it finds in a text, or under a name like
``password``. The schema of an operation can say more: ``writeOnly``,
``format: password``, or the free data of an operation that writes a secret.
:func:`hide_secret_params` hides those values too, in the path, the query, the
body and the text of the preview.

Only the answer for the page changes. The ``preview_hash`` was made before, so
it still stands for the exact call.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, Final
from urllib.parse import quote

from meho_backplane.broadcast.events import (
    HIDDEN_PARAM_MARKER,
    holds_hidden_param_values,
    scrub_secret_named_values,
)
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.op_classes import SECRET_REQUEST_OP_CLASSES
from meho_backplane.operations._branches import (
    _split_ingested_params,
    _substitute_path,
    _unwrap_body,
)
from meho_backplane.operations.op_class_of import descriptor_op_class
from meho_backplane.ui.routes.operations.param_form import field_kind
from meho_backplane.ui.routes.operations.param_schema import (
    entry_schemas,
    item_schemas,
    marked_secret,
    schema_shapes,
)

__all__ = ["hide_secret_params"]

#: A shorter value is too common to look for inside a text.
_MIN_TEXT: Final[int] = 4


def hide_secret_params(
    envelope: Mapping[str, Any], descriptor: EndpointDescriptor, params: Mapping[str, Any]
) -> dict[str, Any]:
    """*envelope* of the preview of *params*, without the values that are secrets.

    *descriptor* is the operation the preview was made for.
    """
    shown = dict(envelope)
    for part in ("query", "redacted_body"):
        if shown.get(part):
            shown[part], _ = scrub_secret_named_values(shown[part], hide_numbers=True)

    schema = descriptor.parameter_schema
    walk = _Walk(schema, masks_json=descriptor_op_class(descriptor) in SECRET_REQUEST_OP_CLASSES)
    hidden = walk.whole(params)
    if not holds_hidden_param_values(hidden):
        return shown

    if shown.get("status") == "ok":
        if descriptor.source_kind == "ingested":
            path, query, _, body = _split_ingested_params(schema, hidden)
            shown["resolved_path"] = _hidden_path(
                str(shown.get("resolved_path") or ""),
                descriptor.path or "",
                _split_ingested_params(schema, dict(params))[0],
                path,
            )
            shown["query"] = _laid_over(shown.get("query"), query)
            shown["redacted_body"] = _laid_over(shown.get("redacted_body"), _unwrap_body(body))
        else:
            shown["redacted_body"] = _laid_over(shown.get("redacted_body"), hidden)
    for part in ("proposed_effect", "plan_note", "error"):
        if shown.get(part):
            shown[part] = _without(shown[part], walk.secrets)
    return shown


class _Walk:
    """Goes through the params next to their schema and hides the secret values."""

    def __init__(self, root: object, *, masks_json: bool) -> None:
        self._root = root
        self._masks_json = masks_json
        #: The hidden values, as text.
        self.secrets: set[str] = set()

    def whole(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """All the params of a call. A mark on the whole object hides each of them."""
        nodes = list(schema_shapes(self._root, self._root))
        if any(marked_secret(node) for node in nodes):
            return {k: None if v is None else self._hide(v) for k, v in params.items()}
        return self._members(params, nodes, depth=0)

    def _members(
        self, value: Mapping[str, Any], nodes: list[Mapping[str, Any]], *, depth: int | None
    ) -> dict[str, Any]:
        """The entries of an object; *nodes* are the schemas it can have.

        *depth* is the depth of the form field, ``None`` below a field that
        takes JSON.
        """
        out = {}
        for name, item in value.items():
            subs = [sub for node in nodes for sub in entry_schemas(node, name)]
            # An entry that no shape knows can be anything, like free JSON.
            out[name] = self._value(name, item, subs or [None], depth)
        return out

    def _value(self, name: str, value: Any, schemas: list[Any], depth: int | None) -> Any:
        nodes = [n for schema in schemas for n in schema_shapes(schema, self._root)]
        kinds = {field_kind(node, self._root, depth) for node in nodes} if depth is not None else {}
        if value is not None and (
            any(marked_secret(node) for node in nodes) or (self._masks_json and "json" in kinds)
        ):
            return self._hide(value)
        scrubbed, named = scrub_secret_named_values({name: value}, hide_numbers=True)
        if named and scrubbed[name] == HIDDEN_PARAM_MARKER:
            return self._hide(value)
        below = depth + 1 if depth is not None and "group" in kinds else None
        if isinstance(value, Mapping):
            return self._members(value, nodes, depth=below)
        if isinstance(value, list):
            return [
                self._value("", item, [s for n in nodes for s in item_schemas(n, index)], None)
                for index, item in enumerate(value)
            ]
        return value

    def _hide(self, value: Any) -> str:
        self.secrets.update(_texts(value))
        return HIDDEN_PARAM_MARKER


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif value is not None and not isinstance(value, bool) and len(str(value)) >= _MIN_TEXT:
        yield str(value)


def _laid_over(shown: Any, hidden: Any) -> Any:
    """*shown*, with every value that *hidden* hides hidden there too."""
    if hidden == HIDDEN_PARAM_MARKER:
        return hidden
    if isinstance(shown, Mapping) and isinstance(hidden, Mapping):
        return {k: _laid_over(v, hidden[k]) if k in hidden else v for k, v in shown.items()}
    if isinstance(shown, list) and isinstance(hidden, list) and len(shown) == len(hidden):
        return [_laid_over(*pair) for pair in zip(shown, hidden, strict=True)]
    # Two shapes that do not fit: hide the whole value rather than miss a part.
    return HIDDEN_PARAM_MARKER if shown and holds_hidden_param_values(hidden) else shown


def _hidden_path(
    shown: str, template: str, given: dict[str, Any], hidden: Mapping[str, Any]
) -> str:
    """The path of the request, with the marker in place of each hidden value."""
    covered = {
        name: HIDDEN_PARAM_MARKER if holds_hidden_param_values(value) else value
        for name, value in hidden.items()
    }
    if covered == given:
        return shown
    path = _substitute_path(template, covered).replace(
        quote(HIDDEN_PARAM_MARKER, safe=""), HIDDEN_PARAM_MARKER
    )
    # The connector may put its own start (``/api``) before the path.
    literal = _substitute_path(template, given)
    return shown.removesuffix(literal) + path if shown.endswith(literal) else path


def _without(node: Any, secrets: set[str]) -> Any:
    """*node* without the texts that hold one of *secrets*."""
    if isinstance(node, Mapping):
        return {key: _without(value, secrets) for key, value in node.items()}
    if isinstance(node, list | tuple):
        return [_without(item, secrets) for item in node]
    text = "" if node is None or isinstance(node, bool) else str(node)
    return HIDDEN_PARAM_MARKER if any(secret in text for secret in secrets) else node
