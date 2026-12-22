# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Remove a target's own login secret from what a call gives back.

A connector logs in with the secret MEHO read from the secret store. The
system can repeat that secret: in a debug field, a login URL, or an error
that quotes the ``Authorization: Basic ...`` header. This module is the net
under every connector:

* The secret-store loaders (``connectors/_shared/vault_creds.py``) call
  :func:`note_login_secrets` with the fields they read. The secret values join
  the running call, and are kept in memory for the target.
* The dispatcher calls :func:`use_kept_login_secrets` when a call starts, so a
  call on a cached login, which reads no secret itself, is covered too.
* :func:`scrub_login_secrets` replaces each secret with
  :data:`LOGIN_SECRET_MARK`. It runs on every answer before the redaction,
  the audit row and the caller see it, and on every error text.

Only values read from the secret store count here, not secrets in the call's
parameters. Which forms of a value are found is the closed list of
:func:`~meho_backplane.redaction.call_secrets.forms_of`.

Values are kept per tenant, target and secret reference, so a call never uses
(and so never shows) a value of another tenant's target. Each entry holds the
last :data:`MAX_KEPT_READS` different reads, so a password that was just
changed is still removed. At most :data:`MAX_KEPT_TARGETS` entries are kept;
the one used longest ago goes first.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from typing import Any, Final

from meho_backplane.broadcast.events import is_secret_param_name
from meho_backplane.connectors._shared.cache_key import target_secret_cache_key
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.redaction.call_secrets import (
    CallSecrets,
    current_call_secrets,
    note_store_secret_data,
)
from meho_backplane.redaction.middleware import normalize_for_audit

__all__ = [
    "LOGIN_SECRET_MARK",
    "MAX_KEPT_READS",
    "MAX_KEPT_TARGETS",
    "MIN_ANYWHERE_LENGTH",
    "forget_all_login_secrets",
    "note_login_secrets",
    "scrub_login_secrets",
    "use_kept_login_secrets",
]

#: What a target's login secret is replaced with.
LOGIN_SECRET_MARK: Final[str] = "[REDACTED:target_secret]"

#: A match this long or longer is replaced anywhere in a text. A shorter one
#: only where no letter, digit or ``_`` stands next to it, so the password
#: ``admin`` does not cut ``administrator``.
MIN_ANYWHERE_LENGTH: Final[int] = 8

MAX_KEPT_READS: Final[int] = 4
MAX_KEPT_TARGETS: Final[int] = 4096

_lock = threading.Lock()
#: ``(tenant_id, target_id, secret_ref)`` -> the last reads, newest last.
_kept: OrderedDict[tuple[str, str, str], tuple[CallSecrets, ...]] = OrderedDict()


def _key(target: Any) -> tuple[str, str, str] | None:
    """The key of *target*, or ``None`` when it has no tenant or no id."""
    if getattr(target, "tenant_id", None) is None or getattr(target, "id", None) is None:
        return None
    return target_secret_cache_key(target)


def note_login_secrets(target: Any, data: Mapping[str, object]) -> None:
    """Keep the secret-named fields of *data*, just read from the store for *target*."""
    note_store_secret_data(data)
    read = CallSecrets()
    read.add_store_data(data)
    if not read:
        return
    call = current_call_secrets()
    if call is not None:
        call.add_store_read(read)
    key = _key(target)
    if key is None:
        return
    with _lock:
        older = tuple(kept for kept in _kept.pop(key, ()) if not kept.same_as(read))
        _kept[key] = (*older, read)[-MAX_KEPT_READS:]
        while len(_kept) > MAX_KEPT_TARGETS:
            _kept.popitem(last=False)


def use_kept_login_secrets(target: Any) -> None:
    """Add the kept login secrets of *target* to the running call."""
    call = current_call_secrets()
    key = _key(target)
    if call is None or key is None:
        return
    with _lock:
        reads = _kept.get(key, ())
        if reads:
            _kept.move_to_end(key)
    for read in reads:
        call.add_store_read(read)


def forget_all_login_secrets() -> None:
    """Forget every kept value (for tests)."""
    with _lock:
        _kept.clear()


def _is_word_char(text: str, index: int) -> bool:
    return 0 <= index < len(text) and (text[index].isalnum() or text[index] == "_")


def _scrub_text(text: str, reads: Sequence[CallSecrets]) -> str:
    """*text* with one mark for each place a secret stands; places that overlap are one."""
    spans = sorted(
        (start, end)
        for read in reads
        for start, end in read.find_spans(text)
        if end - start >= MIN_ANYWHERE_LENGTH
        or not (_is_word_char(text, start - 1) or _is_word_char(text, end))
    )
    out: list[str] = []
    done = 0
    for start, end in spans:
        if start >= done:
            out.extend((text[done:start], LOGIN_SECRET_MARK))
        done = max(done, end)
    out.append(text[done:])
    return "".join(out)


def _scrub_node(node: Any, reads: Sequence[CallSecrets]) -> Any:
    if isinstance(node, str):
        return _scrub_text(node, reads)
    if isinstance(node, list):
        return [_scrub_node(item, reads) for item in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        new_key = _scrub_text(key, reads)
        if new_key == key:
            out[key] = _scrub_node(value, reads)
            continue
        base, number = new_key, 2
        while new_key in out or new_key in node:
            new_key, number = f"{base} ({number})", number + 1
        # The later redaction hides a value by its key name. The name is gone
        # here, so the value of a secret-named key is hidden now.
        hide = is_secret_param_name(key)
        out[new_key] = LOGIN_SECRET_MARK if hide else _scrub_node(value, reads)
    return out


def scrub_login_secrets(node: Any) -> Any:
    """Return *node* with every login secret known to the running call replaced.

    *node* is an answer or an error text. In an ``OperationResult`` the
    ``result``, ``error`` and ``extras`` change; its status and ids stay.
    Without a known secret, or outside a call, *node* comes back as it is.
    Raises when the secrets of the call could not all be read, so the caller
    fails closed.
    """
    call = current_call_secrets()
    reads = call.store_reads if call is not None else ()
    if not reads:
        return node
    if isinstance(node, OperationResult):
        return node.model_copy(
            update={
                field: _scrub_node(normalize_for_audit(getattr(node, field)), reads)
                for field in ("result", "error", "extras")
            }
        )
    return _scrub_node(normalize_for_audit(node), reads)
