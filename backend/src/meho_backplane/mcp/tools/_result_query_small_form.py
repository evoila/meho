# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The small form of the ``result_query`` MCP tool (#4174).

Small models call ``result_query`` and MEHO accepts the calls, but they
often ask the wrong thing: a field that is not on the handle, or a value
that is not in the data. The small form helps them fix the call:

* an error in ``query`` starts with the path of the wrong input, for
  example ``query.filter[0].field: unknown field 'state' ...``. The
  ``tools/call`` input check names the path too
  (:func:`~meho_backplane.input_refusal.refusal_text`);
* a filter that matches no stored row adds ``no_match`` to the answer, with
  a few values each filter field really has
  (:mod:`meho_backplane.operations.result_query_no_match`);
* ``query.filter`` takes one more operator, ``contains``: the text holds
  the value, in any case.

There is no new parameter. The REST route keeps its own body and does not
change.
"""

from __future__ import annotations

import copy
from typing import Any, Final

from pydantic import ValidationError

from meho_backplane.jsonflux.query.contract import QueryContractError
from meho_backplane.mcp.field_path import field_path
from meho_backplane.mcp.registry import ToolDefinition

__all__ = [
    "contract_error_text",
    "spec_error_text",
    "with_small_form",
]

#: The description of ``query.filter[].op``.
_OP_DESCRIPTION: Final = "`contains`: the text holds `value`, in any case."

#: The ``no_match`` part of the answer.
_NO_MATCH_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "description": (
        "Only when the filter matched no row: `values` has values each filter "
        "field really has. Fix the filter and query again."
    ),
    "properties": {
        "note": {"type": "string"},
        "values": {"type": "object"},
    },
}


def with_small_form(definition: ToolDefinition) -> ToolDefinition:
    """Return ``result_query`` with ``contains`` and ``no_match`` in its schemas."""
    schema = copy.deepcopy(definition.inputSchema)
    op = schema["properties"]["query"]["properties"]["filter"]["items"]["properties"]["op"]
    op["enum"] = [*op["enum"], "contains"]
    op["description"] = _OP_DESCRIPTION
    output = copy.deepcopy(definition.outputSchema or {})
    output.setdefault("properties", {})["no_match"] = _NO_MATCH_SCHEMA
    return definition.model_copy(update={"inputSchema": schema, "outputSchema": output})


def spec_error_text(exc: ValidationError) -> str:
    """The error text for a ``query`` that is not a valid query, with its path."""
    first = exc.errors()[0]
    path = field_path(("query", *first.get("loc", ())))
    return (
        f"invalid query spec: {exc.error_count()} validation error(s); "
        f"first: {path}: {first.get('msg', 'invalid')}"
    )


def contract_error_text(exc: QueryContractError) -> str:
    """The error text for a query the handle cannot run, with its path when known."""
    if exc.loc is None:
        return str(exc)
    return f"query.{exc.loc}: {exc}"
