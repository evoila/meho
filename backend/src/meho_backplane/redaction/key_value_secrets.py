# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hide the value of a secret-named ``key=value`` in a text.

A ``.env``, INI or properties file in an answer, or the sentence of an
error ("could not apply the file: dbPassword=... host=db"), writes a secret
as ``key=value``. That is neither a JSON pair, a YAML entry nor an XML
element, so the other steps of :mod:`.secret_text` do not see it, and the
value-shape rules know only a short list of labels.
:func:`hide_secret_key_values` reads two forms:

* ``key = value`` with a space before or after the ``=``, as the first word
  of a line (an INI or properties setting): the whole rest of the line is
  the value, because such a value may hold spaces.
* ``key=value`` with no space: the value is one word, as a shell reads it,
  so the command words after it stay readable (``PGPASSWORD=... pg_dump
  app``); a ``;``, ``|`` or ``&`` ends the word too. ``\\`` keeps the next
  character, a space too, in the word. Quoted and plain parts glued
  together are one word (``"first"second``). A quoted value runs to its
  closing quote or the end of the line; it never runs over a line break,
  so an unclosed quote cannot take the key of the next line with it. A
  value in escaped quotes (``\\"...\\"``, a text inside a JSON string)
  reads each escape of the JSON string, runs to the closing escaped quote
  and stops at the end of the JSON string or the line; the marker keeps
  the escaped quotes around it. The text step of an answer reads only a
  key that is the first word of its line, so ``?password=`` in a logged
  web address stays as it is. The error path (``in_sentences=True``)
  reads the key anywhere in the text, also with spaces around the ``=``
  (``dbPassword = ...``), but not right after a letter, a digit or one of
  ``_ . ? & / -``: a query of a web address and a command-line option are
  left to their own rules.

The first word of a line may follow spaces, a list dash, a comment mark
(``#`` or ``;``) and ``export``. A key is a letter or ``_``, then letters,
digits, ``_``, ``.`` and ``-``; it is checked with the shared name rule
:func:`~meho_backplane.broadcast.events.is_secret_param_name`, so
``dbPassword``, ``jwtSecret``, ``encryptionKey`` and
``aws_secret_access_key`` count. The value becomes
:data:`~.secret_fields.SECRET_FIELD_MARKER`; the key stays readable. Like
the other steps, an empty value, ``true``, ``false``, ``null`` and a value
an earlier step already masked stay, so the step gives the same text when
run twice. ``==`` is no assignment, and a name with no value
(``password= is missing``) stays.

Each regex reads the text once, so the time grows in line with its length.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from meho_backplane.redaction.secret_fields import SECRET_FIELD_MARKER
from meho_backplane.redaction.secret_markup import _keeps

__all__ = ["hide_secret_key_value_leaves", "hide_secret_key_values"]

_KEY: Final[str] = r"(?P<key>[A-Za-z_][A-Za-z0-9_.\-]{0,127})"

#: The start of a line up to its first word: spaces, a list dash, comment
#: marks and ``export``.
_LINE_START: Final[str] = r"(?m:^)[ \t]*+(?:-[ \t]++)?(?:[#;][ \t]*+)*+(?:export[ \t]++)?"

#: ``key = value`` as the first word of a line: the rest of the line.
_SPACED_LINE: Final[re.Pattern[str]] = re.compile(
    _LINE_START + _KEY + r"(?:[ \t]++=(?!=)[ \t]*+|=[ \t]++)(?P<value>[^\r\n]*)"
)

#: The one-word value after the ``=``. It does not start with a space,
#: ``=``, a shell separator or an escaped line break of a JSON text. As a
#: shell reads it, quoted and plain parts glued together are one word
#: (``"first"second``); a plain part ends at a space, ``;``, ``|`` or
#: ``&``, and a quoted part at its closing quote or the end of the line.
#: A value in escaped quotes (a text inside a JSON string) reads each
#: escape of the JSON string, so ``\\\"`` (an escaped quote of the value)
#: does not end it. It ends at the closing escaped quote, the end of the
#: JSON string or an escaped line break.
_WORD_VALUE: Final[str] = (
    r"(?![=\s;,&|)]|\\[nrt])"
    r"(?P<value>\\\"(?:\\\\(?:\\[^\r\nnr]|[^\\\r\n\"])|\\[^\r\n\"nr]|[^\\\r\n\"])*+(?:\\\")?"
    r"|\\'(?:(?!\\')[^\r\n\"])*+(?:\\')?"
    r"|(?:\"(?:[^\"\\\r\n]|\\.)*+\"?"
    r"|'[^'\r\n]*+'?"
    r"|(?:\\.|[^\s\"'\\;|&])++)++)"
)

_WORD_LINE: Final[re.Pattern[str]] = re.compile(_LINE_START + _KEY + "=" + _WORD_VALUE)

#: In a sentence, the ``=`` may have spaces around it (``dbPassword =
#: value``), but not a space only after it (``password= is missing``).
_WORD_ANYWHERE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_.?&/\-])" + _KEY + r"(?:=|[ \t]++=[ \t]*+)" + _WORD_VALUE
)


def _is_secret_name(name: str) -> bool:
    # Imported here: the broadcast package imports the redaction package.
    from meho_backplane.broadcast.events import is_secret_param_name

    return is_secret_param_name(name)


def _hide(match: re.Match[str]) -> str:
    value = match["value"]
    # A value in escaped quotes keeps them around the marker, so a text
    # inside a JSON string still reads the same on a second pass.
    escaped = value[:2] if value[:2] in ('\\"', "\\'") else ""
    core = value[2:-2] if escaped and len(value) >= 4 and value.endswith(escaped) else value
    if not _is_secret_name(match["key"]) or _keeps(core):
        return match.group(0)
    kept = match.group(0)[: match.start("value") - match.start()]
    return f"{kept}{escaped}{SECRET_FIELD_MARKER}{escaped}"


def hide_secret_key_values(text: str, *, in_sentences: bool = False) -> str:
    """Return *text* with the value of each secret-named ``key=value`` hidden.

    With *in_sentences*, a ``key=value`` with no space is read anywhere in
    the text, not only as the first word of a line.
    """
    if "=" not in text:
        return text
    text = _SPACED_LINE.sub(_hide, text)
    return (_WORD_ANYWHERE if in_sentences else _WORD_LINE).sub(_hide, text)


def hide_secret_key_value_leaves(node: Any, *, in_sentences: bool = False) -> Any:
    """Return a copy of *node* with :func:`hide_secret_key_values` run over every string."""
    if isinstance(node, str):
        return hide_secret_key_values(node, in_sentences=in_sentences)
    if isinstance(node, Mapping):
        return {
            key: hide_secret_key_value_leaves(value, in_sentences=in_sentences)
            for key, value in node.items()
        }
    if isinstance(node, Sequence) and not isinstance(node, (bytes, bytearray)):
        return [hide_secret_key_value_leaves(item, in_sentences=in_sentences) for item in node]
    return node
