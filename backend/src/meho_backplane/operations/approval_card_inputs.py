# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The card of a stored approval request shows no secret input.

MEHO stores the card of a waiting call next to the call. Before it is
stored, :func:`card_without_secret_inputs` replaces three things:

* in the params echo of the card (``params_echo``, and the one inside
  its ``preview``): each secret part of an address
  (:func:`~meho_backplane.redaction.address_secret.hide_address_secrets`);
* in the same echo: the input that the operation hides in a stored
  request (:func:`~meho_backplane.op_classes.declare_hidden_stored_param`);
* in every other text of the card: an input text that the card repeats
  and that holds a secret part of an address with a scheme. The card
  shows that text with the secret part replaced.

The other fields of a ``preview`` keep their value. The approved run
reads them (:func:`~meho_backplane.operations._preview.approved_preview`)
and acts on the ids they hold.

The call itself is not changed: the approved run gets the inputs as the
caller sent them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from meho_backplane.broadcast.events import HIDDEN_PARAM_MARKER
from meho_backplane.op_classes import hidden_stored_param
from meho_backplane.redaction.address_secret import hide_address_secrets
from meho_backplane.redaction.url_secret import URL_SECRET

__all__ = ["card_without_secret_inputs"]

_ECHO_KEY: Final = "params_echo"


def _echo_shown(echo: Any, hidden_name: str | None) -> Any:
    """The params echo *echo* as the stored card shows it."""
    if hidden_name is not None and isinstance(echo, Mapping) and hidden_name in echo:
        echo = {**echo, hidden_name: HIDDEN_PARAM_MARKER}
    shown, _ = hide_address_secrets(echo)
    return shown


def _collect_address_texts(node: Any, found: dict[str, str]) -> None:
    """Add to *found* each text of *node* that holds a secret part of an address with a scheme.

    The value of each entry is the text with the secret parts replaced.
    """
    if isinstance(node, str):
        if node not in found and URL_SECRET.secret_spans(node):
            found[node] = hide_address_secrets(node)[0]
    elif isinstance(node, Mapping):
        for key, value in node.items():
            _collect_address_texts(key, found)
            _collect_address_texts(value, found)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_address_texts(item, found)


def _without_repeats(node: Any, repeats: Mapping[str, str]) -> Any:
    """*node* with each text of *repeats* replaced by its shown form, at any depth."""
    if isinstance(node, str):
        for text, shown in repeats.items():
            if text in node:
                node = node.replace(text, shown)
        return node
    if isinstance(node, Mapping):
        return {
            _without_repeats(key, repeats): _without_repeats(value, repeats)
            for key, value in node.items()
        }
    if isinstance(node, (list, tuple)):
        return [_without_repeats(item, repeats) for item in node]
    return node


def card_without_secret_inputs(
    card: dict[str, Any],
    *,
    op_id: str,
    params: Mapping[str, Any] | None,
    resume_parent: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """*card* as MEHO stores it for a call of *op_id* with *params*.

    *resume_parent* is the parent of a step of a multi-step operation; its
    texts count as inputs too. *card* is never changed.
    """
    hidden_name = hidden_stored_param(op_id, params) if params is not None else None
    shown = dict(card)
    if _ECHO_KEY in shown:
        shown[_ECHO_KEY] = _echo_shown(shown[_ECHO_KEY], hidden_name)
    preview = shown.get("preview")
    if isinstance(preview, Mapping) and _ECHO_KEY in preview:
        shown["preview"] = {**preview, _ECHO_KEY: _echo_shown(preview[_ECHO_KEY], hidden_name)}
    repeats: dict[str, str] = {}
    _collect_address_texts(params, repeats)
    _collect_address_texts(resume_parent, repeats)
    if repeats:
        # The longest text first: a short input may be a part of a long one.
        ordered = dict(sorted(repeats.items(), key=lambda item: -len(item[0])))
        shown = _without_repeats(shown, ordered)
    return shown
