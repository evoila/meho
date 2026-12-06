# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Only a person in the web console switches an operation, a group or a connector on.

The kind of caller (:func:`~meho_backplane.auth.caller_kind.caller_kind`)
decides. A ``person`` (a person in the web console) switches on at once.
MEHO's own code (``system``: steps at start and at import) is not a caller
and is not changed. Every other kind is refused: a person's token used by a
tool (the command line, REST, MCP), an agent or service login, a hosted
agent run and a runner.

The paths that can switch something on pass :func:`may_switch_on` to the
write, and the write checks it inside its own transaction, after it read
the rows: it raises :class:`SwitchOnNeedsPersonError` only when the call
would turn something from off to on. It raises before anything is stored,
so the whole call is refused (also the other fields of the same call). A
call that turns nothing on, and every switch-off, runs as before.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from uuid import UUID

from meho_backplane.auth.caller_kind import caller_kind
from meho_backplane.auth.delegation import resolve_actor_sub

if TYPE_CHECKING:
    from meho_backplane.auth.operator import CallerKind, Operator

__all__ = [
    "SWITCH_ON_NEEDS_PERSON",
    "SwitchOnNeedsPersonError",
    "may_switch_on",
    "refuse_op_switch_on",
    "switch_on_connector",
    "switch_on_operation",
    "switch_on_tenant_group",
    "switch_on_tenant_operation",
]

#: The error code of the refusal, the same on every path.
SWITCH_ON_NEEDS_PERSON: Final[str] = "switch_on_needs_person"

#: The kinds of caller that may switch on.
_MAY_SWITCH_ON: Final[frozenset[CallerKind]] = frozenset({"person", "system"})


class SwitchOnNeedsPersonError(PermissionError):
    """The caller is not a person in the web console, and the call would switch something on."""

    code: Final[str] = SWITCH_ON_NEEDS_PERSON

    def __init__(self, what: str) -> None:
        self.what = what
        self.message = (
            f"Only a person in the web console can switch on {what}. Switch it on in "
            "the web console, or ask an Admin to do it there. Nothing was changed."
        )
        super().__init__(self.message)

    def __str__(self) -> str:
        return f"{SWITCH_ON_NEEDS_PERSON}: {self.message}"


def may_switch_on(operator: Operator) -> bool:
    """Whether *operator* may switch something on: a person in the web console, or MEHO itself."""
    return caller_kind(operator, resolve_actor_sub()) in _MAY_SWITCH_ON


def refuse_op_switch_on(
    connector_id: str,
    op_id: str,
    now_enabled: bool,
    is_enabled: bool | None,
    *,
    may_switch_on: bool,
) -> None:
    """Raise :class:`SwitchOnNeedsPersonError` when an edit would turn an operation that is off on.

    *now_enabled* is the operation's flag as read in the write's transaction,
    *is_enabled* the value the edit sets (``None``: the edit leaves it).
    """
    if is_enabled is True and not now_enabled and not may_switch_on:
        raise SwitchOnNeedsPersonError(switch_on_operation(connector_id, op_id))


def switch_on_operation(connector_id: str, op_id: str) -> str:
    """The words for one operation of a connector."""
    return f"the operation {op_id!r} of the connector {connector_id!r}"


def switch_on_connector(connector_id: str) -> str:
    """The words for a whole connector."""
    return f"the connector {connector_id!r}"


def switch_on_tenant_operation(connector_id: str, op_id: str, tenant_id: UUID) -> str:
    """The words for a tenant's own setting of one operation."""
    return f"{switch_on_operation(connector_id, op_id)} for the tenant {tenant_id}"


def switch_on_tenant_group(connector_id: str, group_key: str, tenant_id: UUID) -> str:
    """The words for a tenant's own setting of one group."""
    return f"the group {group_key!r} of the connector {connector_id!r} for the tenant {tenant_id}"
