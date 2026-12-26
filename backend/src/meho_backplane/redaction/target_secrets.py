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
from functools import partial
from typing import Any, Final

from meho_backplane.broadcast.events import is_secret_param_name
from meho_backplane.connectors._shared.cache_key import target_secret_cache_key
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.redaction.call_secrets import (
    CallSecrets,
    CallSecretsIncompleteError,
    current_call_secrets,
    note_store_secret_data,
)
from meho_backplane.redaction.middleware import normalize_for_audit

__all__ = [
    "LOGIN_SECRET_MARK",
    "MAX_KEPT_READS",
    "MAX_KEPT_TARGETS",
    "MIN_ANYWHERE_LENGTH",
    "call_secrets_complete",
    "forget_all_login_secrets",
    "has_new_login_secrets",
    "kept_login_secrets",
    "known_login_secrets",
    "note_login_secrets",
    "restore_kept_login_secrets",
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
#: Active in-flight call count per target key; pinned against LRU eviction.
_active_keys: dict[tuple[str, str, str], int] = {}


def _key(target: Any) -> tuple[str, str, str] | None:
    """The key of *target*, or ``None`` when it has no tenant or no id."""
    if getattr(target, "tenant_id", None) is None or getattr(target, "id", None) is None:
        return None
    return target_secret_cache_key(target)


def _trim_kept_locked() -> None:
    """Drop the oldest unpinned entries above ``MAX_KEPT_TARGETS``. Caller holds ``_lock``."""
    while len(_kept) > MAX_KEPT_TARGETS:
        victim = next((key for key in _kept if key not in _active_keys), None)
        if victim is None:
            return
        del _kept[victim]


def _unpin_key(key: tuple[str, str, str]) -> None:
    """Release one in-flight pin on *key* and trim unpinned LRU excess."""
    with _lock:
        remaining = _active_keys.get(key, 0) - 1
        if remaining > 0:
            _active_keys[key] = remaining
        else:
            _active_keys.pop(key, None)
        _trim_kept_locked()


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
    # An incomplete read fails its own call closed, but must not poison ``_kept``
    # for later calls after the stored secret is fixed.
    if read.incomplete:
        return
    key = _key(target)
    if key is None:
        return
    with _lock:
        older = tuple(kept for kept in _kept.pop(key, ()) if not kept.same_as(read))
        _kept[key] = (*older, read)[-MAX_KEPT_READS:]
        _trim_kept_locked()


def use_kept_login_secrets(target: Any) -> None:
    """Add the kept login secrets of *target* to the running call and track its key.

    Tracking the target key on the running call keeps *target* pinned against
    LRU eviction while the call runs and lets :func:`scrub_login_secrets` see a
    login secret recorded by a concurrent call that finished logging in after
    this call started.
    """
    call = current_call_secrets()
    key = _key(target)
    if call is None or key is None:
        return
    is_new_key = call.add_target_key(key)
    with _lock:
        if is_new_key:
            _active_keys[key] = _active_keys.get(key, 0) + 1
            call.add_on_exit(partial(_unpin_key, key))
        reads = _kept.get(key, ())
        if reads:
            _kept.move_to_end(key)
    for read in reads:
        call.add_store_read(read)


def kept_login_secrets(target: Any) -> tuple[CallSecrets, ...]:
    """Return the kept login secrets of *target* and mark it recently used."""
    key = _key(target)
    if key is None:
        return ()
    with _lock:
        reads = _kept.get(key, ())
        if reads:
            _kept.move_to_end(key)
        return reads


def restore_kept_login_secrets(target: Any, reads: Sequence[CallSecrets]) -> None:
    """Attach *reads* held by a warm connector cache to the running call and LRU.

    Prevents a warm token, credential, or SSH connection cache from bypassing
    login-secret scrubbing if the process-wide LRU evicted *target* while the
    connector cache stayed alive.
    """
    if not reads:
        return
    call = current_call_secrets()
    if call is not None:
        for read in reads:
            call.add_store_read(read)
    key = _key(target)
    if key is None:
        return
    complete = tuple(read for read in reads if read.complete)
    if not complete:
        return
    with _lock:
        existing = _kept.get(key, ())
        missing: list[CallSecrets] = []
        for read in complete:
            if not any(kept.same_as(read) for kept in existing) and not any(
                kept.same_as(read) for kept in missing
            ):
                missing.append(read)
        if missing:
            _kept[key] = (*missing, *existing)[-MAX_KEPT_READS:]
            _kept.move_to_end(key)
            _trim_kept_locked()
        elif existing:
            _kept.move_to_end(key)


def forget_all_login_secrets() -> None:
    """Forget every kept value (for tests)."""
    with _lock:
        _kept.clear()
        _active_keys.clear()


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


def _reads_for_call(call: CallSecrets) -> tuple[CallSecrets, ...]:
    """Return every login-secret read known for *call*, including concurrent ones."""
    reads: list[CallSecrets] = list(call.store_reads)
    keys = call.target_keys
    if keys:
        with _lock:
            kept_groups: list[tuple[CallSecrets, ...]] = []
            for key in keys:
                kept = _kept.get(key, ())
                if kept:
                    _kept.move_to_end(key)
                    kept_groups.append(kept)
        for group in kept_groups:
            for read in group:
                if not any(known.same_as(read) for known in reads):
                    reads.append(read)
    return tuple(reads)


def known_login_secrets() -> tuple[CallSecrets, ...]:
    """The login secrets known to the running call now; empty outside a call."""
    call = current_call_secrets()
    return () if call is None else _reads_for_call(call)


def has_new_login_secrets(before: Sequence[CallSecrets]) -> bool:
    """True when the running call knows a login secret that is not in *before*."""
    return any(
        not any(read is known or read.same_as(known) for known in before)
        for read in known_login_secrets()
    )


def call_secrets_complete() -> bool:
    """False when any secret of the running call could not be read: a login or a parameter.

    For a stored trace. :func:`scrub_login_secrets` alone does not look at the
    parameters, because an answer is not refused for them.
    """
    call = current_call_secrets()
    return call is None or (call.complete and all(read.complete for read in _reads_for_call(call)))


def scrub_login_secrets(node: Any) -> Any:
    """Return *node* with every login secret known to the running call replaced.

    *node* is an answer or an error text. In an ``OperationResult`` the
    ``result``, ``error`` and ``extras`` change; its status and ids stay.
    Without a known secret, or outside a call, *node* comes back as it is.
    Raises when the secrets of the call could not all be read, so the caller
    fails closed even for empty or non-text answers.
    """
    call = current_call_secrets()
    if call is None:
        return node
    reads = _reads_for_call(call)
    if not reads:
        return node
    if any(read.incomplete for read in reads):
        raise CallSecretsIncompleteError("call secret registry is incomplete")
    if isinstance(node, OperationResult):
        return node.model_copy(
            update={
                "result": _scrub_node(normalize_for_audit(node.result), reads),
                "error": _scrub_node(normalize_for_audit(node.error), reads),
                "extras": _scrub_node(normalize_for_audit(node.extras), reads),
            }
        )
    return _scrub_node(normalize_for_audit(node), reads)
