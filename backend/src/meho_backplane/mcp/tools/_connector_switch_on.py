# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``meho_connector_edit_op`` and ``meho_connector_enable``: a switch-on waits.

An MCP call always comes with a token, so it is never a person in the web
console. A switch-on from these tools waits until an Admin approves it
(:mod:`meho_backplane.connectors.policy.switch_on`); the answer says so and
names the approval request. The tool writes a call that turns nothing on
itself, and its write checks inside its transaction that it still turns
nothing on (:func:`at_once_from_tool`).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, NoReturn
from uuid import UUID

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.policy.switch_on import (
    SwitchOnChangedError,
    SwitchOnOtherTenantError,
    ask_switch_on,
    is_web_console_person,
    nothing_turns_on,
    switch_on_approver_sentence,
    switch_on_card,
)
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.mcp.tools._connector_shared import (
    raise_invalid_params_for_builtin_write_forbidden,
    raise_invalid_params_for_connector_not_found,
    raise_invalid_params_for_edit_value_error,
    raise_invalid_params_for_legacy_tenant_copy,
)
from meho_backplane.operations.ingest import (
    BuiltinConnectorWriteForbiddenError,
    ConnectorNotFoundError,
    InvalidStateTransitionError,
    LegacyTenantConnectorCopyError,
)

__all__ = [
    "at_once_from_tool",
    "op_switch_on_from_tool",
    "op_switch_on_params",
    "switch_on_from_tool",
]


def _refuse(tool: str, code: str, message: str) -> NoReturn:
    raise McpInvalidParamsError(f"{tool}: {code}: {message}", data={"error_code": code})


async def _card(operator: Operator, params: dict[str, Any], tool: str) -> dict[str, Any] | None:
    try:
        return await switch_on_card(operator, params)
    except BuiltinConnectorWriteForbiddenError as exc:
        raise_invalid_params_for_builtin_write_forbidden(exc)
    except LegacyTenantConnectorCopyError as exc:
        raise_invalid_params_for_legacy_tenant_copy(exc)
    except ConnectorNotFoundError as exc:
        raise_invalid_params_for_connector_not_found(exc)
    except InvalidStateTransitionError as exc:
        _refuse(tool, "invalid_state_transition", str(exc))
    except SwitchOnOtherTenantError as exc:
        _refuse(tool, "switch_on_other_tenant", str(exc))
    except ValueError as exc:
        raise_invalid_params_for_edit_value_error(exc)


async def switch_on_from_tool(
    operator: Operator, params: dict[str, Any], *, tool: str, alone: bool = True
) -> dict[str, Any] | None:
    """Ask for the switch-on in *params*; ``None`` when the tool writes at once.

    ``None`` when the call turns nothing on, also when a person switched it
    on while the request was made: the tool then answers that it is on.
    *alone* is ``False`` when the call also sets other fields: that is
    refused first (``switch_on_alone``), also when the operation is on.
    """
    if not alone and not is_web_console_person(operator):
        _refuse(
            tool,
            "switch_on_alone",
            "switching on waits for an Admin's approval. Send is_enabled=true in a call "
            "of its own.",
        )
    card = await _card(operator, params, tool)
    if card is None:
        return None
    result = await ask_switch_on(operator, params)
    status = str(result.get("status"))
    request_id = (result.get("extras") or {}).get("approval_request_id")
    if status != "awaiting_approval":
        if await _card(operator, params, tool) is None:
            return None
        _refuse(tool, "switch_on_refused", str(result.get("error") or status))
    return {
        "connector_id": params["connector_id"],
        "op_id": params.get("op_id"),
        "status": status,
        "approval_request_id": request_id,
        "message": switch_on_approver_sentence(card, request_id),
    }


def op_switch_on_params(arguments: dict[str, Any], tenant_id: UUID | None) -> dict[str, Any] | None:
    """The params of ``policy.switch_on`` for ``is_enabled: true``; ``None`` for any other call."""
    if arguments.get("is_enabled") is not True:
        return None
    params: dict[str, Any] = {
        "what": "operation",
        "connector_id": arguments["connector_id"],
        "op_id": arguments["op_id"],
        "tenant_id": None if tenant_id is None else str(tenant_id),
    }
    if arguments.get("reason") is not None:
        params["reason"] = arguments["reason"]
    return params


async def op_switch_on_from_tool(
    operator: Operator, arguments: dict[str, Any], params: dict[str, Any] | None
) -> dict[str, Any] | None:
    """``meho_connector_edit_op``: ask for ``is_enabled: true``; ``None`` to write at once.

    A switch-on that waits comes in a call of its own: with another field it
    is refused (``switch_on_alone``), also with ``CUSTOM_POLICY`` on.
    """
    if params is None:
        return None
    return await switch_on_from_tool(
        operator,
        params,
        tool="meho_connector_edit_op",
        alone=all(
            key not in arguments
            for key in ("custom_description", "safety_level", "requires_approval")
        ),
    )


@contextmanager
def at_once_from_tool(
    operator: Operator, params: dict[str, Any] | None, tool: str
) -> Iterator[None]:
    """Around the tool's own write: it runs only when it still turns nothing on.

    *params* ``None`` is a call that switches nothing on, with no check.
    """
    if params is None:
        yield
        return
    try:
        with nothing_turns_on(operator, params):
            yield
    except SwitchOnChangedError as exc:
        _refuse(tool, "switch_on_changed", str(exc))
