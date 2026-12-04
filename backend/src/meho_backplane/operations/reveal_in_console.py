# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""MEHO shows secret values only in the web console.

A call with ``reveal_secret: true`` gets the values only from a console
value page (the Operations page, the Vault page, the value page), by a
person (:func:`gets_console_link`). Every other such call does not run,
also after an approval. The call gets
one fixed sentence (:data:`REVEAL_IN_CONSOLE_TEXT`) and a link to the
console's Operations page, with the connector, the operation and the
target of the call filled in. A person opens the link and goes on there,
after a fresh sign-in (:mod:`meho_backplane.ui.routes.secret_values`).

The link never leads to another system than the call named. The console
form carries only the target name. So when the call changed its target
for this one call (such as a per-call ``fqdn``), the link is the plain
address of the Operations page, with no operation and no target.

The link holds no parameter value. It starts with ``BACKPLANE_URL`` when
that is set; without it, the link is the path alone.

The dispatcher writes the audit row of the refusal
(:func:`~meho_backplane.operations.dispatcher._reveal_in_console_only`).
This module holds only the parts that need no database.
"""

from __future__ import annotations

from typing import Any, Final
from urllib.parse import urlencode

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import NO_VALUE, InstanceState

from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.operations._errors import result_denied
from meho_backplane.operations.deny_reasons import REVEAL_CONSOLE_ONLY
from meho_backplane.settings import get_settings

__all__ = [
    "CONSOLE_ONLY",
    "OPERATIONS_PAGE_PATH",
    "REVEAL_IN_CONSOLE_TEXT",
    "console_link",
    "gets_console_link",
    "operations_page_path",
    "result_reveal_in_console",
    "value_page_link",
]

#: The value of ``extras.reveal`` on the answer: a stable code for programs.
CONSOLE_ONLY: Final[str] = "console_only"

#: The fixed sentence, true for every operation. The link follows it.
#: Every answer and text that gives the console link uses this constant.
REVEAL_IN_CONSOLE_TEXT: Final[str] = (
    "MEHO shows secret values only in the web console. A person opens this link and goes on there:"
)

#: The plain address of the Operations page: no operation and no target.
OPERATIONS_PAGE_PATH: Final[str] = "/ui/operations"


def gets_console_link(operator: Operator, *, reveal_secret: bool, console_value_page: bool) -> bool:
    """True when a ``reveal_secret`` call gets the console link: it lacks the mark or a person."""
    if not reveal_secret:
        return False
    from_console_page = (
        console_value_page
        and operator.web_session
        and is_human_principal(operator)
        and resolve_actor_sub() is None
    )
    return not from_console_page


def value_page_link(request_id: object) -> str:
    """The link to the console's value page of the approved request *request_id*."""
    return f"{get_settings().backplane_url.rstrip('/')}/ui/secret-values/{request_id}"


def operations_page_path(connector_id: str, op_id: str, target: str | None = None) -> str:
    """The Operations page address that opens the run window of *op_id*.

    It names the connector, the operation and the target. It never holds a
    parameter value: the person types the params in the run window.
    """
    query = {"connector_id": connector_id, "op": op_id}
    if target:
        query["target"] = target
    return f"{OPERATIONS_PAGE_PATH}?{urlencode(query)}"


def _target_name(target: Any) -> str | None:
    """The name of *target*: a bare name, a ``{"name": ...}`` dict, or an object."""
    name = target.get("name") if isinstance(target, dict) else getattr(target, "name", target)
    return name if isinstance(name, str) and name else None


def _changed_in_call(target: Any) -> bool:
    """True when the call changed *target* from its stored row.

    A per-call override (such as ``fqdn``, see
    :func:`~meho_backplane.operations.meta_tools.apply_target_fqdn_override`)
    changes the loaded row in memory only. The row keeps the stored value
    of each changed field, so a value that differs from it is an override.
    A value set to the stored value is no change. A target that is not a
    loaded row (a name, a dict, ``None``) has no override.
    """
    state = sa_inspect(target, raiseerr=False)
    if not isinstance(state, InstanceState):
        return False
    return any(
        stored is not NO_VALUE and stored != state.dict.get(key)
        for key, stored in state.committed_state.items()
    )


def console_link(connector_id: str, op_id: str, target: Any) -> str:
    """The console link for a ``reveal_secret`` call of *op_id* on *target*.

    When the call changed its target for this one call, the console form
    cannot carry that change. Then the link is the plain address of the
    Operations page (:data:`OPERATIONS_PAGE_PATH`), so it never leads to
    another system than the call named.
    """
    if _changed_in_call(target):
        path = OPERATIONS_PAGE_PATH
    else:
        path = operations_page_path(connector_id, op_id, _target_name(target))
    return f"{get_settings().backplane_url.rstrip('/')}{path}"


def result_reveal_in_console(
    *, op_id: str, connector_id: str, target: Any, duration_ms: float
) -> OperationResult:
    """The answer to a ``reveal_secret`` call that does not come from the console.

    ``status`` is ``denied``, as for every refused call, so the HTTP status
    and the exit code of the command line stay the same. ``extras.reveal``
    is :data:`CONSOLE_ONLY` and ``extras.console_link`` is the link.
    """
    link = console_link(connector_id, op_id, target)
    result = result_denied(
        op_id,
        f"{REVEAL_IN_CONSOLE_TEXT} {link}",
        duration_ms,
        reason_code=REVEAL_CONSOLE_ONLY,
    )
    extras = {**result.extras, "reveal": CONSOLE_ONLY, "console_link": link}
    return result.model_copy(update={"extras": extras})
