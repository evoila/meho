# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read a command line into shell words, the way a POSIX shell does.

MEHO has one shell word reader. Two places use it:

* the command text on an approval card (:mod:`.command_line`);
* the rule ``command_line_secret`` of the output filter
  (:mod:`.command_secret`).

This module imports nothing of the redaction package, so
:mod:`.patterns` can use it without an import loop.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = [
    "OPERATOR_CHARS",
    "PASSWORD_P_PROGRAMS",
    "SHELL_SPACE",
    "SHELL_TOKEN",
    "SHELL_WORD",
    "takes_password_after_p",
    "unquote",
]

#: The characters that end a shell word when they are not quoted or escaped:
#: the shell's operators (``;``, ``&&``, ``|``, ``2>&1``, ``( )``).
OPERATOR_CHARS: Final[str] = "|&;()<>"

#: Regex for one shell word, read the way a POSIX shell reads it. A word is
#: bare text up to whitespace or an operator, escaped characters (``\\ ``,
#: ``\\;`` and ``\\"`` are part of the word, not an end of it), single-quoted
#: parts and double-quoted parts in which ``\\"`` does not close the quote, in
#: any mix. So ``"PGPASSWORD=x"suffix`` is one word and ``PGPASSWORD=x;id``
#: is two, as for the shell. A quote that is never closed runs to the end of
#: the string, as in a shell.
SHELL_WORD: Final[str] = (
    rf"""(?:[^\s'"\\{OPERATOR_CHARS}]+|\\(?:[\s\S]|\Z)|'[^']*(?:'|\Z)|"""
    r""""(?:[^"\\]|\\[\s\S])*(?:"|\Z))+"""
)

#: Space between shell words: whitespace and line continuations (a ``\\``
#: right before a new line), which the shell removes. So in ``curl -u \\``
#: and a new line, the next line holds the value of ``-u``.
SHELL_SPACE: Final[str] = r"(?:\s|\\\n)+"

#: One token of a shell command string: space, a run of operator
#: characters, or a shell word in which a quoted or escaped part may hold
#: spaces (``--password 'my phrase'``, ``--password my\\ phrase``). Joined
#: back, the tokens give the string as it was.
SHELL_TOKEN: Final[re.Pattern[str]] = re.compile(
    rf"""{SHELL_SPACE}|[{OPERATOR_CHARS}]+|{SHELL_WORD}|\S+"""
)

#: The programs that take a password after ``-p``, also glued to it:
#: ``sshpass``, ``mysql*`` (``mysqldump``), ``mariadb*``, ``mongo*``
#: (``mongosh``, ``mongodump``), and ``login`` (``docker login``,
#: ``podman login``, ``helm registry login``).
PASSWORD_P_PROGRAMS: Final[re.Pattern[str]] = re.compile(
    r"sshpass|mysql[A-Za-z0-9_-]*|mariadb[A-Za-z0-9_-]*|mongo[A-Za-z0-9_-]*|login"
)


def takes_password_after_p(word: str) -> bool:
    """Whether the program *word* (a path is read by its last part) takes a password after ``-p``.

    The programs of :data:`PASSWORD_P_PROGRAMS`: ``mysql``, ``/usr/bin/sshpass``.
    """
    return PASSWORD_P_PROGRAMS.fullmatch(word.rsplit("/", 1)[-1]) is not None


def unquote(word: str) -> tuple[str, bool]:
    """The word as the shell passes it to the program, and whether that is sure.

    Quotes and the backslash of an escape go; an escaped character stays.
    The caller removes line continuations first. Not sure (the text up to
    there is returned): an expansion (``$``, a backquote, ``*?[{`` outside
    quotes), an end in a quote or an escape.
    """
    text, quote, chars = [], "", iter(word)
    for char in chars:
        if quote == "'" and char != "'":
            text.append(char)
        elif char == "\\":
            escaped = next(chars, None)
            if escaped is None:
                return "".join(text), False
            drops_backslash = not quote or escaped in '$`"\\'
            text.append(("" if drops_backslash else char) + escaped)
        elif char == quote or (not quote and char in "'\""):
            quote = "" if quote else char
        elif char in "$`" or (not quote and char in "*?[{"):
            return "".join(text), False
        else:
            text.append(char)
    return "".join(text), not quote
