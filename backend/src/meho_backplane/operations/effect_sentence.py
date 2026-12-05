# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A plain sentence that says what a write does, on its approval request and its preview.

An operation registers its sentence next to its handler with
:func:`register_effect_sentence`. Its approval request and its agent preview
(``preview_operation``) then show a card with two keys:

* ``what_it_does``: one or two plain sentences, built from the params, that
  say what the call does on the target and whether it can be undone.
* ``params_echo``: the params, with each default that the call will use and
  that the caller did not send.

Both are built from the params after the same secret rule as the generic
params echo (:func:`~meho_backplane.operations._preview._redact_echoed_params`),
so a secret value shows in neither. The card reads nothing from the target.

The agent gets the card only while ``PREVIEW_TYPED_WRITES`` is on. While it
is off, the agent's preview is the one it got before (the generic params
echo); the approval request a person reads always holds the card.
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

__all__ = ["SENTENCE_KEY", "register_effect_sentence"]

#: The key of the sentence in the card.
SENTENCE_KEY = "what_it_does"

#: Builds the sentence from the params (defaults filled in, secrets hidden).
Sentence = Callable[[Mapping[str, Any]], str]
#: Gives the defaults the call will use for these params.
Defaults = Callable[[Mapping[str, Any]], Mapping[str, Any]]


def _no_defaults(_params: Mapping[str, Any]) -> Mapping[str, Any]:
    return {}


def _agent_card_on() -> bool:
    return get_settings().preview_typed_writes


def register_effect_sentence(
    op_id: str, sentence: Sentence, *, defaults: Defaults = _no_defaults
) -> None:
    """Show *sentence* on the approval request and the agent preview of *op_id*.

    *defaults* gives, for the params of a call, each default the handler
    uses when the caller leaves the param out. A param the caller sent wins.
    """

    async def _card(ctx: PreviewContext) -> dict[str, Any]:
        params = {**defaults(ctx.params), **ctx.params}
        tenant = str(ctx.operator.tenant_id) if ctx.operator.tenant_id is not None else None
        shown = _redact_echoed_params(
            params, connector_id=ctx.connector_id, tenant=tenant, op_id=op_id
        )
        card: dict[str, Any] = {SENTENCE_KEY: sentence(shown)}
        if shown:
            card["params_echo"] = shown
        return card

    register_preview_builder(op_id, _card)
    register_preview_builder_switch(op_id, _agent_card_on)
