# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""MEHO shows secret values only in the web console.

A call with ``reveal_secret: true`` gets the values only from a console
value page (the Operations page, the Vault page, the value page), by a
person (:func:`gets_console_link`). Every other such call does not run,
also after an approval. The call gets
one fixed sentence and a link to the console's Operations page, with the
connector, the operation and the target of the call filled in. A person
opens the link, runs the read there and sees the value after a fresh
sign-in (:mod:`meho_backplane.ui.routes.secret_values`).

The link holds no parameter value. It starts with ``BACKPLANE_URL`` when
that is set; without it, the link is the path alone.

The dispatcher writes the audit row of the refusal
(:func:`~meho_backplane.operations.dispatcher._reveal_in_console_only`).
This module holds only the parts that need no database.
"""

from __future__ import annotations

from typing import Any, Final
from urllib.parse import urlencode

from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.operations._errors import result_denied
from meho_backplane.operations.deny_reasons import REVEAL_CONSOLE_ONLY
from meho_backplane.settings import get_settings

__all__ = [
    "CONSOLE_ONLY",
    "REVEAL_IN_CONSOLE_TEXT",
    "console_link",
    "gets_console_link",
    "operations_page_path",
    "result_reveal_in_console",
    "value_page_link",
]

#: The value of ``extras.reveal`` on the answer: a stable code for programs.
CONSOLE_ONLY: Final[str] = "console_only"

#: The fixed sentence. The link follows it.
REVEAL_IN_CONSOLE_TEXT: Final[str] = (
    "MEHO shows secret values only in the web console. A person opens this "
    "link, runs the read there and sees the value:"
)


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
    return f"/ui/operations?{urlencode(query)}"


def _target_name(target: Any) -> str | None:
    """The name of *target*: a bare name, a ``{"name": ...}`` dict, or an object."""
    name = target.get("name") if isinstance(target, dict) else getattr(target, "name", target)
    return name if isinstance(name, str) and name else None


def console_link(connector_id: str, op_id: str, target: Any) -> str:
    """The console link for a ``reveal_secret`` call of *op_id* on *target*."""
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
