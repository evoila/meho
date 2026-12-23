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
  key that is the first word of its line, or a ``KEY=value`` word right
  after such a word, so ``?password=`` in a logged web address stays as
  it is. The error path (``in_sentences=True``)
  reads the key anywhere in the text, also with spaces around the ``=``
  (``dbPassword = ...``), but not right after a letter, a digit, a ``\\``
  or one of ``_ . ? & / -``: a query of a web address and a command-line
  option are left to their own rules. After an escaped line break or tab
  of a JSON text (``\\n``, ``\\r``, ``\\t``) the key is read. The value of a
  key that is not secret-named is never read, so a secret key inside or
  after it (``msg="... dbPassword=..."``) is still found.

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

#: The shell's names for the working folder (always upper case in ``env``).
_FOLDER_NAMES: Final[frozenset[str]] = frozenset({"PWD", "OLDPWD"})

_KEY: Final[str] = r"(?P<key>[A-Za-z_][A-Za-z0-9_.\-]{0,127})"

#: The start of a line up to its first word: spaces, a list dash, comment
#: marks and ``export``. A line starts after ``\\n`` and after a bare ``\\r``.
_LINE_START: Final[str] = (
    r"(?:(?m:^)|(?<=\r))[ \t]*+(?:-[ \t]++)?(?:[#;][ \t]*+)*+(?:export[ \t]++)?"
)

#: ``key = value`` as the first word of a line: the rest of the line.
_SPACED_LINE: Final[re.Pattern[str]] = re.compile(
    _LINE_START + _KEY + r"(?:[ \t]++=(?!=)[ \t]*+|=[ \t]++)(?P<value>[^\r\n]*)"
)

#: One part of a one-word value. A value in escaped quotes (a text inside
#: a JSON string) reads each escape of the JSON string, so ``\\\"`` (an
#: escaped quote of the value) does not end it. It ends at the closing
#: escaped quote, the end of the JSON string or the end of the line. A
#: quoted part ends at its closing quote or the end of the line. A plain
#: part ends at a space, a quote, ``;``, ``|`` or ``&``. ``\\`` keeps the
#: next character, but never a line break.
_ESCAPED_QUOTED: Final[str] = (
    r"\\\"(?:\\\\(?:\\[^\r\nnr]|[^\\\r\n\"])|\\[^\r\n\"nr]|[^\\\r\n\"])*+(?:\\\")?"
    r"|\\'(?:(?!\\')[^\r\n\"])*+(?:\\')?"
)
_PLAIN: Final[str] = r"\\[^\r\n]|[^\s\"'\\;|&]"

#: The one-word value after the ``=``. It does not start with a space,
#: ``=``, a shell separator or an escaped line break of a JSON text (an
#: empty value); a ``,`` or an escaped tab may start it. As a shell reads
#: it, quoted and plain parts glued together are one word
#: (``"first"second``). After the first part, a quote followed by a space,
#: ``,``, ``:``, ``}``, ``]`` or the end of the line ends a JSON or Python
#: string around the value, and an escaped line break or tab (``\\n``,
#: ``\\r``, ``\\t``) ends a word of a JSON text, so they stay.
_WORD_VALUE: Final[str] = (
    r"(?![=\s;&|)]|\\[nr])"
    r"(?P<value>(?:" + _ESCAPED_QUOTED + r"|\"(?:[^\"\\\r\n]|\\[^\r\n])*+\"?"
    r"|'[^'\r\n]*+'?|" + _PLAIN + r")"
    r"(?:" + _ESCAPED_QUOTED + r"|\"(?![\s,:}\]]|$)(?:[^\"\\\r\n]|\\[^\r\n])*+\"?"
    r"|'(?![\s,:}\]]|$)[^'\r\n]*+'?|\\[^\r\nnrt]|[^\s\"'\\;|&])*+)"
)

#: A marker of an earlier rule that stands for a ``KEY=value`` word: the
#: rule may keep the first words of the key (``DB_[REDACTED:api_key]``).
_MARKED_WORD: Final[str] = r"(?:[A-Za-z_][A-Za-z0-9_.\-]{0,127})?\[REDACTED:[^\]\s]++\](?=[ \t])"

#: A ``KEY=value`` word as the first word of a line. A marker there stands
#: for such a word, so the words after it are read too.
_WORD_LINE: Final[re.Pattern[str]] = re.compile(
    _LINE_START + r"(?:" + _KEY + "=" + _WORD_VALUE + r"|" + _MARKED_WORD + r")"
)

#: The next ``KEY=value`` word (or marker) of a line that starts with one,
#: as a shell writes several (``PGUSER=app PGPASSWORD=... psql``).
_NEXT_WORD: Final[re.Pattern[str]] = re.compile(
    r"[ \t]++(?:" + _KEY + "=" + _WORD_VALUE + r"|" + _MARKED_WORD + r")"
)

#: In a sentence, the ``=`` may have spaces around it (``dbPassword =
#: value``), but not a space only after it (``password= is missing``). An
#: escaped line break or tab of a JSON text (``\\n``, ``\\r``, ``\\t``) comes
#: before a key; its letter is not the first letter of the key. This
#: matches only the key and the ``=``: the value of a key that is not
#: secret-named is never read, so ``msg="... dbPassword=..."`` or
#: ``host=db\\tencryptionKey=...`` cannot hide a secret key inside it.
_KEY_ANYWHERE: Final[re.Pattern[str]] = re.compile(
    r"(?:(?<![A-Za-z0-9_.?&/\\\-])|(?<=\\[nrt]))" + _KEY + r"(?:=|[ \t]++=[ \t]*+)"
)
_VALUE: Final[re.Pattern[str]] = re.compile(_WORD_VALUE)


def _is_secret_name(name: str) -> bool:
    # Imported here: the broadcast package imports the redaction package.
    from meho_backplane.broadcast.events import is_secret_param_name

    return is_secret_param_name(name)


def _marker(
    key: str,
    value: str | None,
    *,
    spaced: bool = False,
    commented: bool = False,
) -> str | None:
    """Return what stands for *value* of *key*, or ``None`` when it stays."""
    if value is None or not _is_secret_name(key):
        return None
    # A value in escaped quotes keeps them around the marker, so a text
    # inside a JSON string still reads the same on a second pass.
    escaped = value[:2] if value[:2] in ('\\"', "\\'") else ""
    core = value[2:-2] if escaped and len(value) >= 4 and value.endswith(escaped) else value
    if not spaced and not commented and key in _FOLDER_NAMES and core.startswith("/"):
        return None
    if _keeps(core):
        return None
    return f"{escaped}{SECRET_FIELD_MARKER}{escaped}"


def _has_comment_prefix(match: re.Match[str]) -> bool:
    prefix = match.group(0)[: match.start("key") - match.start()] if match["key"] else ""
    return "#" in prefix or ";" in prefix


def _hide(match: re.Match[str], *, spaced: bool = False, commented: bool = False) -> str:
    marker = _marker(match["key"], match["value"], spaced=spaced, commented=commented)
    if marker is None:
        return match.group(0)
    return match.group(0)[: match.start("value") - match.start()] + marker


def _hide_in_sentences(text: str) -> str:
    parts: list[str] = []
    done = 0
    scan_pos = 0
    line_commented = False
    for key in _KEY_ANYWHERE.finditer(text):
        if key.start() < done or not _is_secret_name(key["key"]):
            continue
        value = _VALUE.match(text, key.end())
        if value is None:
            continue
        commented = False
        if key["key"] in _FOLDER_NAMES:
            chunk = text[scan_pos : key.start()]
            nl = max(chunk.rfind("\n"), chunk.rfind("\r"))
            if nl != -1:
                chunk = chunk[nl + 1 :]
                line_commented = False
            enl = max(chunk.rfind("\\n"), chunk.rfind("\\r"))
            if enl != -1:
                chunk = chunk[enl + 2 :]
                line_commented = False
            if not line_commented and ("#" in chunk or ";" in chunk):
                line_commented = True
            scan_pos = key.start()
            commented = line_commented
        # A kept value is passed over too, so each part is read once.
        spaced = " " in key.group(0) or "\t" in key.group(0)
        marker = _marker(key["key"], value["value"], spaced=spaced, commented=commented)
        parts += (text[done : key.end()], value.group(0) if marker is None else marker)
        done = value.end()
    parts.append(text[done:])
    return "".join(parts)


def hide_secret_key_values(text: str, *, in_sentences: bool = False) -> str:
    """Return *text* with the value of each secret-named ``key=value`` hidden.

    With *in_sentences*, a ``key=value`` with no space is read anywhere in
    the text, not only as the first word of a line.
    """
    if "=" not in text:
        return text
    text = _SPACED_LINE.sub(lambda match: _hide(match, spaced=True), text)
    if in_sentences:
        return _hide_in_sentences(text)
    parts: list[str] = []
    done = 0
    for match in _WORD_LINE.finditer(text):
        if match.start() < done:
            continue
        commented = _has_comment_prefix(match)
        parts += (text[done : match.start()], _hide(match, commented=commented))
        done = match.end()
        while following := _NEXT_WORD.match(text, done):
            parts.append(_hide(following, commented=commented))
            done = following.end()
    parts.append(text[done:])
    return "".join(parts)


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
