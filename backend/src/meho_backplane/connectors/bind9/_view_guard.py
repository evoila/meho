# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Stop ``bind9.config.apply_views`` from removing a view or an ACL by accident.

Each key of ``files`` becomes the whole file at that path. A caller who
passes only a generated block as ``named.conf.local`` therefore removes
every view and ACL that lived outside the block, for example the
catch-all ``view "default"``. ``named-checkconf`` still passes and the
reload still works, but the server then refuses most clients.

Before the write, :func:`ensure_no_view_removed` reads the current
version of every staged config file (as root, while it holds the shared
server lock that writes take) and lists the names of its ``view`` and
``acl`` blocks. When a name is in the current files but not in the new
ones, it raises :class:`ViewRemovalRefusedError` and nothing is written.
The caller sets ``allow_removal`` to remove them on purpose.

A view that moves from one staged file to another is not a removal. A
view that moves to a file the call does not stage is, so the caller
sets ``allow_removal`` for that case too.
"""

from __future__ import annotations

import base64
import hashlib
import posixpath
import shlex
from collections import deque
from typing import TYPE_CHECKING, Any

from meho_backplane.connectors.bind9._atomic import (
    _LOCK_PATH,
    _LOCK_WAIT_SECONDS,
    _build_lock_step,
)

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.bind9.connector import Bind9Connector

__all__ = [
    "ViewGuardReadError",
    "ViewRemovalRefusedError",
    "ensure_no_view_removed",
    "view_and_acl_names",
]


class ViewRemovalRefusedError(ValueError):
    """The new files would remove a view or an ACL that the server has now."""


class ViewGuardReadError(RuntimeError):
    """The current config files could not be read, so the removal check cannot run."""


def _scan_tokens(text: str, *, strict: bool) -> list[tuple[str, str]]:
    """Linear O(N) single-pass scanner over BIND9 config text.

    Emits ``('word', text)``, ``('string', content)``, or ``('punct', ch)`` for
    ``{``, ``}``, ``;``. Comments (``/* */``, ``//``, ``#``) are skipped. When
    *strict* is True (live server files), an unclosed block comment or string
    raises :class:`ViewGuardReadError` so MEHO fails closed instead of returning
    a partial view/ACL set.
    """
    tokens: list[tuple[str, str]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "#":
            nl = text.find("\n", i + 1)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                nl = text.find("\n", i + 2)
                i = n if nl == -1 else nl + 1
                continue
            if nxt == "*":
                end = text.find("*/", i + 2)
                if end == -1:
                    if strict:
                        raise ViewGuardReadError(
                            "a live config file has an unclosed block comment, so MEHO cannot "
                            "safely list its views and ACLs; nothing was written"
                        )
                    break
                i = end + 2
                continue
        if ch == '"':
            j = i + 1
            closed = False
            while j < n:
                c = text[j]
                if c == "\\":
                    j += 2
                    continue
                if c == "\n":
                    break
                if c == '"':
                    closed = True
                    break
                j += 1
            if not closed:
                if strict:
                    raise ViewGuardReadError(
                        "a live config file has an unclosed quoted string, so MEHO cannot "
                        "safely list its views and ACLs; nothing was written"
                    )
                i = j + 1 if j < n else n
                continue
            tokens.append(("string", text[i + 1 : j]))
            i = j + 1
            continue
        if ch in "{};":
            tokens.append(("punct", ch))
            i += 1
            continue
        j = i + 1
        while j < n:
            c = text[j]
            if c.isspace() or c in '{};"#' or (c == "/" and j + 1 < n and text[j + 1] in "/*"):
                break
            j += 1
        tokens.append(("word", text[i:j]))
        i = j
    return tokens


def view_and_acl_names(text: str, *, strict: bool = False) -> set[str]:
    """Return ``{'view "<name>"', 'acl "<name>"', ...}`` for top-level blocks in *text*.

    Comments (``#``, ``//``, ``/* */``) are skipped, keywords are matched
    case-insensitively at top-level brace depth 0, and text inside a string is
    never read as a block. When *strict* is True, unclosed comments or strings,
    unbalanced braces, or incomplete top-level ``view``/``acl`` declarations
    raise :class:`ViewGuardReadError`.
    """
    tokens = _scan_tokens(text, strict=strict)
    found: set[str] = set()
    depth = 0
    stmt_start = True
    idx = 0
    total = len(tokens)
    while idx < total:
        kind, val = tokens[idx]
        if kind == "punct":
            if val == "{":
                depth += 1
                stmt_start = False
            elif val == "}":
                if depth == 0:
                    if strict:
                        raise ViewGuardReadError(
                            "a live config file has an unmatched closing brace, so MEHO cannot "
                            "safely list its views and ACLs; nothing was written"
                        )
                else:
                    depth -= 1
                if depth == 0:
                    stmt_start = True
            elif val == ";" and depth == 0:
                stmt_start = True
            idx += 1
            continue
        if depth == 0 and stmt_start and kind == "word" and val.lower() in ("acl", "view"):
            kw = val.lower()
            pos = idx + 1
            matched = False
            if pos < total and tokens[pos][0] in ("string", "word"):
                name = tokens[pos][1]
                pos += 1
                if (
                    kw == "view"
                    and pos < total
                    and tokens[pos][0] == "word"
                    and tokens[pos][1].isalpha()
                ):
                    pos += 1
                if pos < total and tokens[pos] == ("punct", "{"):
                    found.add(f'{kw} "{name}"')
                    depth = 1
                    stmt_start = False
                    idx = pos + 1
                    matched = True
            if matched:
                continue
            if strict:
                raise ViewGuardReadError(
                    "a live config file has an incomplete view or ACL block, so MEHO cannot "
                    "safely list its views and ACLs; nothing was written"
                )
        if depth == 0:
            stmt_start = False
        idx += 1
    if strict and depth != 0:
        raise ViewGuardReadError(
            "a live config file has an unclosed brace, so MEHO cannot "
            "safely list its views and ACLs; nothing was written"
        )
    return found


def _included_config_paths(text: str, *, bind_root: str) -> set[str]:
    """Return normalized target paths of top-level ``include "..."`` statements in *text*."""
    tokens = _scan_tokens(text, strict=False)
    included: set[str] = set()
    depth = 0
    stmt_start = True
    idx = 0
    total = len(tokens)
    while idx < total:
        kind, val = tokens[idx]
        if kind == "punct":
            if val == "{":
                depth += 1
                stmt_start = False
            elif val == "}":
                if depth > 0:
                    depth -= 1
                if depth == 0:
                    stmt_start = True
            elif val == ";" and depth == 0:
                stmt_start = True
            idx += 1
            continue
        if (
            depth == 0
            and stmt_start
            and kind == "word"
            and val.lower() == "include"
            and idx + 1 < total
            and tokens[idx + 1][0] == "string"
        ):
            raw_target = tokens[idx + 1][1]
            if raw_target:
                resolved = (
                    posixpath.normpath(raw_target)
                    if raw_target.startswith("/")
                    else posixpath.normpath(posixpath.join(bind_root, raw_target))
                )
                included.add(resolved)
            stmt_start = False
            idx += 2
            continue
        if depth == 0:
            stmt_start = False
        idx += 1
    return included


def _build_read_script(paths: list[str], *, bind_root: str) -> str:
    """Print one line per path: ``-`` when it does not exist, else ``+<base64>``.

    Verifies under the shared server lock that every resolved path stays inside
    ``realpath -e -- <bind_root>`` and is a regular file when present.
    """
    lock_step = _build_lock_step(
        lock_path=_LOCK_PATH, lock_wait_seconds=_LOCK_WAIT_SECONDS, shared=True
    )
    quoted_root = shlex.quote(bind_root)
    quoted = " ".join(shlex.quote(p) for p in paths)
    return (
        "set -e -u -o pipefail\n"
        f"{lock_step}"
        f"REAL_ROOT=$(realpath -e -- {quoted_root})\n"
        f"for p in {quoted}; do\n"
        '    REAL_P=$(realpath -m -- "$p")\n'
        '    case "$REAL_P" in\n'
        '        "$REAL_ROOT"/*) ;;\n'
        "        *) exit 7 ;;\n"
        "    esac\n"
        '    if [ -e "$p" ]; then\n'
        '        [ -f "$p" ] || exit 7\n'
        '        b=$(base64 -w0 -- "$p")\n'
        "        printf '+%s\\n' \"$b\"\n"
        "    else\n"
        "        echo -\n"
        "    fi\n"
        "done\n"
    )


async def _read_current_files(
    connector: Bind9Connector,
    target: Any,
    paths: list[str],
    *,
    bind_root: str,
    operator: Operator | None,
    sudo_password: str,
) -> list[tuple[str | None, str]]:
    proc = await connector._remote_bash_with_sudo(
        target,
        _build_read_script(paths, bind_root=bind_root),
        operator=operator,
        sudo_password=sudo_password,
        timeout=90.0,
    )
    stdout = getattr(proc, "stdout", None)
    lines = [
        line
        for line in (stdout.splitlines() if isinstance(stdout, str) else [])
        if line == "-" or line.startswith("+")
    ]
    if getattr(proc, "exit_status", None) != 0 or len(lines) != len(paths):
        raise ViewGuardReadError(
            "could not read the current config files to check for removed views "
            "and ACLs; nothing was written"
        )
    results: list[tuple[str | None, str]] = []
    try:
        for line in lines:
            if line == "-":
                results.append((None, "missing"))
            else:
                raw = base64.b64decode(line[1:], validate=True)
                results.append((raw.decode("utf-8"), hashlib.sha256(raw).hexdigest()))
    except ValueError as exc:
        raise ViewGuardReadError(
            "the current config files came back in a shape MEHO cannot read; nothing was written"
        ) from exc
    return results


async def ensure_no_view_removed(
    connector: Bind9Connector,
    target: Any,
    config_files: dict[str, str],
    *,
    bind_root: str,
    operator: Operator | None,
    sudo_password: str,
) -> dict[str, str]:
    """Raise :class:`ViewRemovalRefusedError` when *config_files* drop a live view or ACL.

    *config_files* maps the absolute path of each staged config file to
    its new content. Zone files are left out by the caller.

    Returns a mapping from each guarded path to its observed raw-byte
    SHA-256 hex digest (or ``"missing"`` when absent) so the subsequent
    exclusive-lock apply can verify none of the guarded files changed
    between the read and the write.
    """
    if not config_files:
        return {}
    paths = sorted(config_files)
    current = await _read_current_files(
        connector,
        target,
        paths,
        bind_root=bind_root,
        operator=operator,
        sudo_password=sudo_password,
    )
    observed_hashes = {path: digest for path, (_, digest) in zip(paths, current, strict=True)}
    staged_set = set(config_files)
    existing_paths = {
        path for path, (text, _) in zip(paths, current, strict=True) if text is not None
    }
    includes_by_path = {
        path: (_included_config_paths(content, bind_root=bind_root) & staged_set) - {path}
        for path, content in config_files.items()
    }
    reachable: set[str] = set(existing_paths)
    queue: deque[str] = deque(existing_paths)
    while queue:
        src = queue.popleft()
        for dest in includes_by_path.get(src, ()):
            if dest not in reachable:
                reachable.add(dest)
                queue.append(dest)

    new_names_by_path = {
        path: view_and_acl_names(content) for path, content in config_files.items()
    }
    reachable_new_names: set[str] = set()
    for dest in reachable:
        reachable_new_names |= new_names_by_path[dest]

    removed: list[str] = []
    for path, (text, _) in zip(paths, current, strict=True):
        if text is None:
            continue
        allowed_names = new_names_by_path[path] | reachable_new_names
        for name in sorted(view_and_acl_names(text, strict=True) - allowed_names):
            removed.append(f"{name} in {path}")
    if removed:
        raise ViewRemovalRefusedError(
            "bind9.config.apply_views would remove what the server uses now: "
            + "; ".join(removed)
            + ". Each file in 'files' replaces the whole file at that path. Nothing was "
            "written. Put them in the new files, or set allow_removal to true to remove "
            "them on purpose."
        )
    return observed_hashes
