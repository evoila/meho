# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared quoting helper for remediation hints that print a ``meho`` CLI command.

Every hint that puts a stored value (target name, secret path, agent id,
connector id) into a ``meho`` command goes through this module so values
outside the safe character set can never be pasted into a shell command:

* Safe values (ASCII letters, digits, ``-``, ``_``, ``.``, ``/``, never
  starting with ``-``; plus an explicit ``agent:<safe-name>`` form when
  ``allow_agent_prefix=True``) are quoted with :func:`shlex.quote` (with
  ``--`` before a positional name when requested).
* Values outside the safe set (including non-``str`` inputs) fail closed:
  they are escaped with :func:`escape_hint_value` so control characters,
  newlines, and ANSI escape sequences are printed visibly on a single line,
  and no ready-to-paste command is shown.
"""

from __future__ import annotations

import re
import shlex
import unicodedata
from typing import Final

__all__ = [
    "SAFE_HINT_VALUE_RE",
    "escape_hint_value",
    "format_meho_command",
    "format_meho_command_bare",
    "is_safe_hint_value",
    "shell_safe_arg",
    "value_on_own_line",
]

#: ASCII characters a stored value may hold to appear in a pasteable CLI hint.
SAFE_HINT_VALUE_RE: Final = re.compile(r"[A-Za-z0-9_./-]+", re.ASCII)

_AGENT_PREFIX: Final = "agent:"

_SIMPLE_CONTROL_ESCAPES: Final[dict[str, str]] = {
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def is_safe_hint_value(value: object, *, allow_agent_prefix: bool = False) -> bool:
    """Return whether *value* is a string in the shell-safe character set.

    Non-string values fail closed and return ``False``. When
    *allow_agent_prefix* is true, a value starting with ``agent:`` is accepted
    only when the remainder after ``agent:`` is non-empty, does not start with
    ``-``, and matches :data:`SAFE_HINT_VALUE_RE`.
    """
    if not isinstance(value, str) or not value:
        return False
    candidate = value
    if allow_agent_prefix and value.startswith(_AGENT_PREFIX):
        candidate = value[len(_AGENT_PREFIX) :]
        if not candidate:
            return False
    return not candidate.startswith("-") and SAFE_HINT_VALUE_RE.fullmatch(candidate) is not None


def shell_safe_arg(value: object, *, allow_agent_prefix: bool = False) -> str | None:
    """Return *value* quoted as one shell argument, or ``None`` if unsafe."""
    if not is_safe_hint_value(value, allow_agent_prefix=allow_agent_prefix):
        return None
    assert isinstance(value, str)
    return shlex.quote(value)


def escape_hint_value(value: object) -> str:
    """Render *value* on one visible line with control characters escaped.

    Printable characters stay readable while newlines, carriage returns, tabs,
    ANSI escapes, NUL bytes, and Unicode control/format characters (``Cc`` /
    ``Cf``) are replaced with visible backslash escapes so an untrusted value
    can never split a line or send terminal escape sequences.
    """
    text = value if isinstance(value, str) else repr(value)
    out: list[str] = []
    for ch in text:
        simple = _SIMPLE_CONTROL_ESCAPES.get(ch)
        if simple is not None:
            out.append(simple)
        elif ch.isprintable() and unicodedata.category(ch) not in ("Cc", "Cf"):
            out.append(ch)
        elif ord(ch) < 0x100:
            out.append(f"\\x{ord(ch):02x}")
        elif ord(ch) < 0x10000:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(f"\\U{ord(ch):08x}")
    return "".join(out)


def value_on_own_line(what: str, value: object) -> str:
    """Show an unsafe stored *value* on its own line with no pasteable command."""
    shown = escape_hint_value(value)
    return (
        f" The {what} holds characters a shell reads in its own way, so no "
        f"ready-to-paste command is shown. The {what} is on the next line:\n{shown}\n"
    )


def format_meho_command_bare(
    subcommand: str,
    *,
    value_label: str,
    value: object,
    flag: str | None = None,
    suffix: str = "",
    positional_sep: bool = False,
    allow_agent_prefix: bool = False,
) -> tuple[str, str | None]:
    """Build a bare ``meho ...`` command hint (no backticks) or an own-line notice.

    Returns ``("", "meho ...")`` when *value* is safe, or
    ``(own_line_text, None)`` when *value* contains characters outside the
    safe set (so the caller omits the ready-to-paste command).
    """
    quoted = shell_safe_arg(value, allow_agent_prefix=allow_agent_prefix)
    if quoted is None:
        return value_on_own_line(value_label, value), None
    if flag is not None:
        arg_part = f"{flag} {quoted}"
    elif positional_sep:
        arg_part = f"-- {quoted}"
    else:
        arg_part = quoted
    tail = f" {suffix}" if suffix else ""
    return "", f"meho {subcommand} {arg_part}{tail}"


def format_meho_command(
    subcommand: str,
    *,
    value_label: str,
    value: object,
    flag: str | None = None,
    suffix: str = "",
    positional_sep: bool = False,
    allow_agent_prefix: bool = False,
) -> tuple[str, str | None]:
    """Build a backtick-wrapped ``meho`` command hint or an own-line notice.

    Returns ``("", "`meho ...`")`` when *value* is safe, or
    ``(own_line_text, None)`` when *value* contains characters outside the
    safe set (so the caller omits the ready-to-paste command).
    """
    own_line, bare = format_meho_command_bare(
        subcommand,
        value_label=value_label,
        value=value,
        flag=flag,
        suffix=suffix,
        positional_sep=positional_sep,
        allow_agent_prefix=allow_agent_prefix,
    )
    if bare is None:
        return own_line, None
    return "", f"`{bare}`"
