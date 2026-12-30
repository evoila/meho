# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``params`` of a submitted run or preview form.

One reader for every place that needs them: the call, the preview, and the
role check that runs before the call
(:func:`~meho_backplane.ui.auth.middleware.require_ui_call_role`). So the role
check decides on the same params as the call, whichever view was open.
"""

from __future__ import annotations

import json
from typing import Any, Final

from starlette.datastructures import FormData

from meho_backplane.auth.operator import Operator
from meho_backplane.operations._lookup import lookup_descriptor, parse_connector_id
from meho_backplane.operations.switch_params import visible_parameter_schema
from meho_backplane.ui.routes.operations.param_form import (
    FIELD_PREFIX,
    param_form,
    params_from_form,
)

__all__ = ["MAX_PARAMS_LENGTH", "submitted_params"]

#: Maximum raw ``params`` JSON length accepted on the preview / call form.
#: The fields of the form count together against the same limit. 64 KiB is a
#: comfortable ceiling for a real op's arguments while bounding the body parse against
#: an oversized paste. The CSRF middleware already caps the buffered body
#: at 256 KiB; this is the surface-specific, friendlier-error bound.
MAX_PARAMS_LENGTH: Final[int] = 64 * 1024

#: Objects and lists inside each other. More is no call a system takes, and the
#: checks and the preview could not walk through it.
_MAX_LEVELS: Final[int] = 100

_TOO_DEEP: Final[str] = "MEHO did not send the call: the parameters are nested too deep."
_NOT_COMPLETE: Final[str] = "MEHO did not send the call: the form is not complete."


async def submitted_params(form: FormData, operator: Operator) -> dict[str, Any]:
    """The ``params`` that *form* stands for: from its fields, or from its JSON text.

    ``params_mode`` says which view was open. The fields are read against the
    operation as the caller's tenant sees it now, never against what the page
    sent. A file in place of a text stops the call: nothing is dropped without
    a word. Raises :class:`ValueError` with a sentence for the person.
    """
    entries = form.multi_items()
    if any(
        not isinstance(value, str)
        for name, value in entries
        if name.startswith(FIELD_PREFIX) or name in ("params", "params_mode")
    ):
        raise ValueError(_NOT_COMPLETE)
    mode = form.get("params_mode", "json")
    if mode == "json":
        return _not_too_deep(_params_from_json(str(form.get("params") or "")))
    connector_id, op_id = form.get("connector_id"), form.get("op_id")
    if mode != "form" or not isinstance(connector_id, str) or not isinstance(op_id, str):
        raise ValueError(_NOT_COMPLETE)
    answers = [(name, value) for name, value in entries if isinstance(value, str)]
    if sum(len(name) + len(value) for name, value in answers) > MAX_PARAMS_LENGTH:
        raise ValueError("MEHO did not send the call: the parameters are too long.")
    product, version, impl_id = parse_connector_id(connector_id)
    row = await lookup_descriptor(
        tenant_id=operator.tenant_id,
        product=product,
        version=version,
        impl_id=impl_id,
        op_id=op_id,
    )
    if row is None:
        raise ValueError("MEHO did not send the call: this operation is not available any more.")
    fields = param_form(visible_parameter_schema(row.parameter_schema)).fields
    return _not_too_deep(params_from_form(fields, answers))


def _not_too_deep(params: dict[str, Any]) -> dict[str, Any]:
    level: list[Any] = [params]
    for _ in range(_MAX_LEVELS):
        level = [
            item
            for node in level
            for item in (node.values() if isinstance(node, dict) else node)
            if isinstance(item, dict | list)
        ]
        if not level:
            return params
    raise ValueError(_TOO_DEEP)


def _params_from_json(params: str) -> dict[str, Any]:
    """Parse the free-form ``params`` JSON text into a dict.

    A blank field is the empty-params case (``{}``). A non-blank field must
    be a JSON **object**; a malformed body or a non-object JSON value
    (a list, a bare scalar) raises :class:`ValueError` with an operator-
    legible message the caller renders inline -- the meta-tool's
    ``params`` contract is a dict.
    """
    text = params.strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"params is not valid JSON: {exc.msg} (line {exc.lineno})") from exc
    except RecursionError:
        raise ValueError(_TOO_DEEP) from None
    if not isinstance(value, dict):
        raise ValueError('params must be a JSON object (e.g. {"path": "secret/data/app"}).')
    return value
