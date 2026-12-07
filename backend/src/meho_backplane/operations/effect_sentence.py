# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A short plain text that says what a write does, on its approval request and its preview.

An operation registers its text next to its handler with
:func:`register_effect_sentence`. Its approval request and its agent preview
(``preview_operation``) then show a card with two keys:

* ``what_it_does``: a short text, built from the params, that says what the
  call sends, what MEHO checks before it sends, and "MEHO cannot undo this
  change." when the operation declares ``cannot_be_undone``.
* ``params_echo``: the params, with each default that the call will use and
  that the caller did not send (``{}`` for a call with no params).

The params go through the same secret rule and the tenant's redaction rule
as the generic params echo
(:func:`~meho_backplane.operations._preview._redact_echoed_params`) first.
The defaults are built from that result, and the rules run again over the
params with the defaults, so a hidden value shows in neither key. The card
reads nothing from the target.

The agent gets the card only while ``PREVIEW_TYPED_WRITES`` is on. While it
is off, the agent's preview and its read of the approval request are the
generic params echo (:func:`~meho_backplane.operations._preview.proposed_effect_for_agent`);
the approval request a person reads always holds the card.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from meho_backplane.operations._preview import (
    PreviewContext,
    _redact_echoed_params,
    register_preview_builder,
    register_preview_builder_switch,
)
from meho_backplane.settings import get_settings

__all__ = ["SENTENCE_KEY", "has_effect_sentence", "register_effect_sentence"]

#: The key of the sentence in the card.
SENTENCE_KEY = "what_it_does"

#: The ops that registered a text.
_OPS: set[str] = set()

#: Builds the sentence from the params (defaults filled in, secrets hidden).
Sentence = Callable[[Mapping[str, Any]], str]
#: Gives the defaults the call will use for these params (after the redaction).
Defaults = Callable[[Mapping[str, Any]], Mapping[str, Any]]


def _no_defaults(_params: Mapping[str, Any]) -> Mapping[str, Any]:
    return {}


def _agent_card_on() -> bool:
    return get_settings().preview_typed_writes


def has_effect_sentence(op_id: str) -> bool:
    """True when *op_id* registered a text with :func:`register_effect_sentence`."""
    return op_id in _OPS


def register_effect_sentence(
    op_id: str, sentence: Sentence, *, defaults: Defaults = _no_defaults
) -> None:
    """Show *sentence* on the approval request and the agent preview of *op_id*.

    *defaults* gives, for the params of a call after the redaction, each
    default the handler uses when the caller leaves the param out. A param
    the caller sent wins.
    """

    async def _card(ctx: PreviewContext) -> dict[str, Any]:
        tenant = str(ctx.operator.tenant_id) if ctx.operator.tenant_id is not None else None

        def _hidden(params: dict[str, Any]) -> dict[str, Any]:
            return _redact_echoed_params(
                params, connector_id=ctx.connector_id, tenant=tenant, op_id=op_id
            )

        sent = _hidden(dict(ctx.params))
        shown = _hidden({**defaults(sent), **sent})
        return {SENTENCE_KEY: sentence(shown), "params_echo": shown}

    _OPS.add(op_id)
    register_preview_builder(op_id, _card)
    register_preview_builder_switch(op_id, _agent_card_on)
