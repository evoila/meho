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
import re
import shlex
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


# A quoted string, a comment, or anything else. Strings are matched
# first, so a ``#`` or ``//`` inside quotes is not taken as a comment.
_TOKEN = re.compile(r'"(?:[^"\\\n]|\\.)*"|/\*.*?\*/|//[^\n]*|#[^\n]*|[^"/#]+|[/#"]', re.DOTALL)

# ``acl <name> {`` and ``view <name> [<class>] {`` once every string is
# replaced by ``"<n>"`` (its index). The name is a string or a bare word.
# ``in-view`` and other words that only end in ``view`` do not match.
_BLOCK = re.compile(r'(?<![\w-])(acl|view)\s+(?:"(\d+)"|([^\s{;"]+))(?:\s+[A-Za-z]+)?\s*\{')


def view_and_acl_names(text: str) -> set[str]:
    """Return ``{'view "<name>"', 'acl "<name>"', ...}`` for the blocks in *text*.

    Comments (``#``, ``//``, ``/* */``) are skipped, so a view that is
    commented out does not count, and text inside a string is never
    read as a block.
    """
    strings: list[str] = []
    parts: list[str] = []
    for token in _TOKEN.findall(text):
        if token.startswith(("/*", "//", "#")):
            parts.append(" ")
        elif len(token) >= 2 and token.startswith('"') and token.endswith('"'):
            parts.append(f'"{len(strings)}"')
            strings.append(token[1:-1])
        else:
            parts.append(token)
    return {
        f'{m.group(1)} "{strings[int(m.group(2))] if m.group(2) is not None else m.group(3)}"'
        for m in _BLOCK.finditer("".join(parts))
    }


def _build_read_script(paths: list[str]) -> str:
    """Print one line per path: ``-`` when it does not exist, else ``+<base64>``."""
    lock_step = _build_lock_step(
        lock_path=_LOCK_PATH, lock_wait_seconds=_LOCK_WAIT_SECONDS, shared=True
    )
    quoted = " ".join(shlex.quote(p) for p in paths)
    return (
        "set -e -u -o pipefail\n"
        f"{lock_step}"
        f"for p in {quoted}; do\n"
        '    if [ -e "$p" ]; then\n'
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
    operator: Operator | None,
    sudo_password: str,
) -> list[str | None]:
    proc = await connector._remote_bash_with_sudo(
        target,
        _build_read_script(paths),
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
    try:
        return [
            None if line == "-" else base64.b64decode(line[1:], validate=True).decode("utf-8")
            for line in lines
        ]
    except ValueError as exc:
        raise ViewGuardReadError(
            "the current config files came back in a shape MEHO cannot read; nothing was written"
        ) from exc


async def ensure_no_view_removed(
    connector: Bind9Connector,
    target: Any,
    config_files: dict[str, str],
    *,
    operator: Operator | None,
    sudo_password: str,
) -> None:
    """Raise :class:`ViewRemovalRefusedError` when *config_files* drop a live view or ACL.

    *config_files* maps the absolute path of each staged config file to
    its new content. Zone files are left out by the caller.
    """
    if not config_files:
        return
    paths = sorted(config_files)
    current = await _read_current_files(
        connector, target, paths, operator=operator, sudo_password=sudo_password
    )
    new_names: set[str] = set()
    for content in config_files.values():
        new_names |= view_and_acl_names(content)
    removed: list[str] = []
    for path, text in zip(paths, current, strict=True):
        if text is None:
            continue
        for name in sorted(view_and_acl_names(text) - new_names):
            removed.append(f"{name} in {path}")
    if removed:
        raise ViewRemovalRefusedError(
            "bind9.config.apply_views would remove what the server uses now: "
            + "; ".join(removed)
            + ". Each file in 'files' replaces the whole file at that path. Nothing was "
            "written. Put them in the new files, or set allow_removal to true to remove "
            "them on purpose."
        )
