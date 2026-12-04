# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""MEHO returns secret values only on a value page of the web console.

A call with ``reveal_secret: true`` gets the hidden values of its answer
only when it comes from one of the three value pages of the web console
(the Operations page, the Vault page, and the value page of an approved
request), from a person who is signed in there. :func:`may_return_secret_values`
decides this. The dispatcher asks it in two places: where a refused call
stops, and where the values are put back into an answer.

A page says "this call comes from a value page" with the keyword argument
``console_value_page``. It is ``False`` by default, it is never a field of
the caller and never a context variable, so a copied caller, a hosted
agent run and a step of a multi-step operation never carry it. Only the
three pages set it to ``True``.

Every other such call does not run and makes no approval request. It gets
:func:`reveal_refusal_text`: one fixed sentence and the plain address of
the console.
"""

from __future__ import annotations

from typing import Final

from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.operations._preview_steps import agent_acts
from meho_backplane.settings import get_settings

__all__ = [
    "REVEAL_CONSOLE_ONLY_TEXT",
    "console_address",
    "may_return_secret_values",
    "reveal_refusal_text",
]

#: The fixed sentence of the refusal. The console address follows it.
REVEAL_CONSOLE_ONLY_TEXT: Final[str] = (
    "MEHO shows secret values only in the web console, to a signed-in person. "
    "Nothing ran. Read the value in the console:"
)

#: The path of the web console.
_CONSOLE_PATH: Final[str] = "/ui/"


def may_return_secret_values(operator: Operator, *, console_value_page: bool) -> bool:
    """True when this call may get the hidden values of its answer back.

    All four must hold: the call comes from a console value page
    (*console_value_page*), through a signed-in console session, from a
    person, and no agent acts for that person.
    """
    return (
        console_value_page
        and operator.web_session
        and is_human_principal(operator)
        and not agent_acts(operator)
    )


def console_address() -> str:
    """The plain address of the web console: ``BACKPLANE_URL`` with ``/ui/``, or the path alone."""
    return f"{get_settings().backplane_url.rstrip('/')}{_CONSOLE_PATH}"


def reveal_refusal_text() -> str:
    """The text of every refused ``reveal_secret`` call: the sentence and the console address."""
    return f"{REVEAL_CONSOLE_ONLY_TEXT} {console_address()}"
