# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hide secret-named values in ``key = value`` lines (INI, ``.env``, properties).

A vendor config export or a ConfigMap value often holds an INI file sent
as one string. A ``password = ...`` line in it is neither a JSON pair, a
YAML entry nor an XML element, so the steps of
:mod:`.secret_text` do not see it. :func:`hide_secret_assignments` reads
each line that starts with a key and an ``=``:

* The key is one or more words split by spaces (``db password = ...``)
  and may follow ``export`` (``export DB_PASSWORD=...``). Each word starts
  with a letter, a digit or ``_``, so a command-line option
  (``--password=...``, ``cmd --password=...``) is no key: the command-line
  steps read those. The spaces are read as ``_`` and the key is checked
  with the shared name rule
  :func:`~meho_backplane.broadcast.events.is_secret_param_name`, so
  ``API Key`` counts as ``API_Key``.
* ``PWD`` and ``OLDPWD`` (upper case, no spaces around ``=`` and not
  commented out) with a value that starts with ``/`` are the shell's
  working folder (as ``env`` prints it), not a password, and stay. Lower-
  or mixed-case ``pwd=/...`` and spaced ``PWD = /...`` are hidden.
* A commented-out line (``# password = ...`` or ``; password = ...``) is
  read too, including deeper-indented continuation lines starting with the
  same comment mark.
* A JSON-encoded string literal inside *text* (including nested JSON up to
  :data:`_MAX_JSON_DEPTH` levels) is decoded, scrubbed by the same rules,
  and re-encoded when a secret was hidden; nesting past the depth limit
  fails closed when the text may still hold a secret assignment.
* The whole rest of the line is the value, quotes and a note after it
  included: an INI value may hold ``#`` or ``;``, so a note is not split
  off. The value goes on, and is hidden with it, over:

  * the lines up to the closing quote of a quoted value (a ``.env`` value
    over more lines; a quote after ``\\`` does not close it, and a value
    with no closing quote runs to the end of the text);
  * the next line after a line that ends in ``\\``;
  * the lines below that are indented deeper than the key (an INI value
    over more lines), also after blank lines and comment lines between
    them. A commented-out key takes no lines after blank or comment lines.
* A UTF-8 byte order mark before the first line is no part of the key.
* ``==`` is no assignment.

A hidden value becomes :data:`~.secret_fields.SECRET_FIELD_MARKER`. Like
the other steps, an empty value, ``true``, ``false``, ``null`` and a value
an earlier step already masked stay, so the step gives the same text when
run twice. A value with a comment line inside it is hidden even then.

The scan reads each line a fixed number of times, so the time it takes
grows in line with the size of the text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from meho_backplane.redaction.secret_fields import SECRET_FIELD_MARKER
from meho_backplane.redaction.secret_markup import _keeps, _line_end
from meho_backplane.redaction.secret_text import _MAY_HOLD_SECRET_NAME

__all__ = ["hide_secret_assignment_leaves", "hide_secret_assignments"]

#: One ``key = value`` line: an indent, an optional comment mark, the key
#: (words split by spaces, each starting with a letter, a digit or ``_``)
#: and one ``=`` that is not ``==``.
_ASSIGNMENT_LINE: Final[re.Pattern[str]] = re.compile(
    r"^(?:\A\ufeff)?(?P<indent>[ \t]*+)(?:[#;][ \t#;]*+)?"
    r"(?P<key>[A-Za-z0-9_][A-Za-z0-9_.\-]*+(?:[ \t]++[A-Za-z0-9_][A-Za-z0-9_.\-]*+)*+)"
    r"[ \t]*+=(?!=)[ \t]*+(?P<value>[^\r\n]*)",
    re.MULTILINE,
)

#: The rest of a quoted value after its opening quote, up to the closing
#: quote (one after ``\\`` does not close it) or the end of the text.
_QUOTED_REST: Final[dict[str, re.Pattern[str]]] = {
    '"': re.compile(r'(?:[^"\\]|\\.?)*+"?', re.DOTALL),
    "'": re.compile(r"(?:[^'\\]|\\.?)*+'?", re.DOTALL),
}

#: The shell's names for the working folder (always upper case in ``env``).
_FOLDER_NAMES: Final[frozenset[str]] = frozenset({"PWD", "OLDPWD"})

#: A single-line JSON string literal. The lookahead closing quote lets a
#: closing quote also start the next scan (so one stray quote earlier on the
#: line never hides a real JSON string), and making it optional ensures an
#: unclosed quote followed by many escaped quotes is consumed in one linear
#: scan without quadratic rescanning.
_JSON_STRING: Final[re.Pattern[str]] = re.compile(r'"(?:[^"\\\r\n]|\\[^\r\n])*+(?P<close>(?="))?')

#: Maximum nesting depth for JSON-encoded strings inside strings.
_MAX_JSON_DEPTH: Final[int] = 4

#: ``export`` in front of a shell-style key.
_EXPORT: Final[re.Pattern[str]] = re.compile(r"export[ \t]++")

#: The spaces between the words of a key.
_SPACES: Final[re.Pattern[str]] = re.compile(r"[ \t]++")


def _is_secret_name(name: str) -> bool:
    # Imported here: the broadcast package imports the redaction package.
    from meho_backplane.broadcast.events import is_secret_param_name

    return is_secret_param_name(name)


def _key_name(raw: str) -> str:
    key = raw.strip(" \t")
    export = _EXPORT.match(key)
    return _SPACES.sub("_", key[export.end() :] if export else key)


def _is_secret_assignment(match: re.Match[str]) -> bool:
    name = _key_name(match["key"])
    commented = match.group(0).lstrip("\ufeff \t").startswith(("#", ";"))
    if (
        not commented
        and name in _FOLDER_NAMES
        and match.start("value") == match.end("key") + 1
        and match["value"].startswith("/")
    ):
        return False
    return _is_secret_name(name)


def _value_end(text: str, match: re.Match[str]) -> tuple[int, list[str], bool]:
    """The end of the value, its parts, and whether a comment line lies inside it.

    The parts are the value's own lines and the lines that go on with it.
    A quoted value runs to its closing quote. After that, a line that ends
    in ``\\`` takes the next line, and a line indented deeper than the key
    goes on with the value. Blank lines and comment lines between are
    skipped (not for a commented-out key, which still consumes deeper-indented
    continuation lines starting with the same comment mark); any other line
    ends the value.
    """
    raw_column = len(match["indent"])
    column = len(match["indent"].expandtabs())
    stripped = match.group(0).lstrip("\ufeff \t")
    comment_mark = stripped[0] if stripped[:1] in ("#", ";") else ""
    key_raw_column = match.start("key") - match.start("indent")
    key_column = len(text[match.start("indent") : match.start("key")].expandtabs())
    start = match.start("value")
    line_end = _line_end(text, match.end())
    quote = text[start : start + 1]
    if quote in _QUOTED_REST:
        closed = _QUOTED_REST[quote].match(text, start + 1)
        if closed is not None and closed.end() > line_end:
            line_end = _line_end(text, closed.end())
    parts = [text[start:line_end].rstrip(" \t\r")]
    end = start + len(parts[0])
    joined = parts[0].endswith("\\")
    cursor = line_end
    skipped_comment = saw_comment = False
    while cursor < len(text):
        start = cursor + 1
        cursor = _line_end(text, start)
        line = text[start:cursor].rstrip(" \t\r")
        content = line.lstrip(" \t")
        if not joined:
            if not content:
                if comment_mark:
                    break
                continue
            if content.startswith(("#", ";")):
                if comment_mark:
                    if not content.startswith(comment_mark):
                        break
                    comment_body = line.lstrip(" \t" + comment_mark)
                    comment_prefix = line[: len(line) - len(comment_body)]
                    if not comment_body or (
                        len(comment_prefix) <= key_raw_column
                        and len(comment_prefix.expandtabs()) <= key_column
                    ):
                        break
                    parts.append(comment_body)
                    end = start + len(line)
                    joined = line.endswith("\\")
                    continue
                skipped_comment = True
                continue
            indent_prefix = line[: len(line) - len(content)]
            if len(indent_prefix) <= raw_column and len(indent_prefix.expandtabs()) <= column:
                break
        parts.append(content)
        saw_comment = skipped_comment
        end = start + len(line)
        joined = line.endswith("\\")
    return end, parts, saw_comment


def _may_hold_assignment(text: str) -> bool:
    return "=" in text or "u003d" in text or "u003D" in text


def _hide_assignments_in_lines(text: str) -> str:
    if "=" not in text:
        return text
    pieces: list[str] = []
    cursor = 0
    for match in _ASSIGNMENT_LINE.finditer(text):
        if match.start() < cursor or not _is_secret_assignment(match):
            continue
        end, parts, saw_comment = _value_end(text, match)
        if not saw_comment and _keeps(" ".join(parts)):
            # The value stays; its lines are not read again as keys. So a
            # value with a comment line inside is always hidden.
            pieces.append(text[cursor:end])
            cursor = end
            continue
        pieces.append(text[cursor : match.start("value")])
        pieces.append(SECRET_FIELD_MARKER)
        cursor = end
    if not pieces:
        return text
    pieces.append(text[cursor:])
    return "".join(pieces)


def _decode_json_token(raw: str, *, closed: bool) -> tuple[str | None, str, bool]:
    """Decode *raw* (a matched JSON string token without its closing quote) to
    ``(text, trimmed_tail, failed)``.

    Any JSON decode error returns ``failed=True`` so the caller fails closed
    whenever the token may hold a secret name.
    """
    if closed:
        try:
            decoded = json.loads(raw + '"', strict=False)
        except ValueError:
            return None, "", True
        return (decoded if isinstance(decoded, str) else None), "", False
    trailing_slashes = len(raw) - len(raw.rstrip("\\"))
    trimmed_tail = "\\" if trailing_slashes % 2 == 1 else ""
    candidate = raw[:-1] if trimmed_tail else raw
    try:
        decoded = json.loads(candidate + '"', strict=False)
    except ValueError:
        return None, "", True
    return (decoded if isinstance(decoded, str) else None), trimmed_tail, False


def _hide_assignments(text: str, depth: int) -> str:
    if not _may_hold_assignment(text):
        return text
    if depth > _MAX_JSON_DEPTH:
        return SECRET_FIELD_MARKER if _MAY_HOLD_SECRET_NAME.search(text) else text
    text = _hide_assignments_in_lines(text)
    if '"' not in text or not _may_hold_assignment(text):
        return text
    pieces: list[str] = []
    cursor = 0
    for token in _JSON_STRING.finditer(text):
        raw = token.group(0)
        if not _may_hold_assignment(raw):
            continue
        closed = token["close"] is not None
        decoded, trimmed_tail, failed = _decode_json_token(raw, closed=closed)
        if failed:
            if _MAY_HOLD_SECRET_NAME.search(raw):
                pieces.append(text[cursor : token.start()])
                pieces.append(f'"{SECRET_FIELD_MARKER}')
                cursor = token.end()
            continue
        if decoded is None:
            continue
        scrubbed = _hide_assignments(decoded, depth + 1)
        if scrubbed != decoded:
            pieces.append(text[cursor : token.start()])
            encoded = json.dumps(scrubbed, ensure_ascii=False)[:-1]
            if not closed and trimmed_tail and not scrubbed.endswith(SECRET_FIELD_MARKER):
                encoded += trimmed_tail
            pieces.append(encoded)
            cursor = token.end()
    if not pieces:
        return text
    pieces.append(text[cursor:])
    return "".join(pieces)


def hide_secret_assignments(text: str) -> str:
    """Return *text* with the value of each secret-named ``key = value`` line hidden."""
    return _hide_assignments(text, 0)


def hide_secret_assignment_leaves(node: Any) -> Any:
    """Return a copy of *node* with :func:`hide_secret_assignments` run over every string."""
    if isinstance(node, str):
        return hide_secret_assignments(node)
    if isinstance(node, Mapping):
        return {key: hide_secret_assignment_leaves(value) for key, value in node.items()}
    if isinstance(node, Sequence) and not isinstance(node, (bytes, bytearray)):
        return [hide_secret_assignment_leaves(item) for item in node]
    return node
