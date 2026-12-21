# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The secret check that every uploaded file passes before MEHO stores it.

Two steps for each file part:

1. **Known secrets are replaced.** The shapes of the one list of secret
   shapes (:func:`~meho_backplane.redaction.secret_shapes.listed_patterns`)
   -- a bearer token, a JWT, a vendor access token, a private key, a
   ``password=...`` pair and so on -- are replaced with
   ``[REDACTED:<pattern>]``.
2. **Unclear content goes to quarantine.** The check is not sure when:

   * the bytes are not UTF-8 text, so the patterns cannot read them; or
   * a secret-like name still has a value after step 1, for example
     ``"password": "..."`` in JSON or in escaped JSON, which the
     ``api_key`` pattern does not cover because of the quote after the
     name; or
   * a private key block in plain text starts in one upload and ends in
     another.

   Such a part is still stored, with step 1 applied, but its upload goes
   to the quarantine prefix of the bucket. Only an admin can open it.

A private key block in plain text spans many lines. The whole block, from
its ``BEGIN`` line to the ``END`` line that closes the last open key,
becomes one marker (:func:`_key_spans` has the rule). A block can start in
an earlier upload: :func:`open_private_keys` reads the stored part of the
file (an upload always sends the whole file) and says which keys are open
where the new part starts.

The check is pure: no I/O and no logging. The result never holds a found
value, only counts and pattern names.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from meho_backplane.broadcast.events import (
    has_snmp_word,
    is_secret_name_value_pair,
    is_secret_param_name,
    is_snmp_community_key,
)
from meho_backplane.redaction.patterns import MASK_CHARS, get_pattern, secret_spans
from meho_backplane.redaction.secret_fields import iter_quoted_secret_fields
from meho_backplane.redaction.secret_shapes import listed_patterns

__all__ = [
    "CheckedPart",
    "check_part",
    "is_secret_key_name",
    "key_start_before",
    "open_private_keys",
]

#: The patterns that are replaced: the one list of secret shapes, in its
#: order, without the shapes named here.
KNOWN_SECRET_PATTERNS: Final[tuple[str, ...]] = listed_patterns(
    {
        "pem_private_key_tail": (
            "an upload sends the whole file, and this check follows the BEGIN and END"
            " lines of a key over its parts itself (open_private_keys)"
        ),
        "command_line_secret": (
            "the command line client has a Go copy of this check, and this finder has no Go copy"
        ),
    }
)

# A secret-like name, maybe quoted or escaped, then ``:`` or ``=``, then a
# value of at least 6 characters. The value stops at whitespace, a quote, a
# backslash, a comma or a closing brace.
_UNCLEAR_SECRET: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9])(?:password|passwd|pwd|passphrase|secret|client[_-]?secret"
    r"|api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|token)"
    r"(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?"
    r"(?P<value>[^\s\"'\\,}]{6,})",
    re.IGNORECASE,
)

#: Values that are not a secret: a marker, a variable, a placeholder, or
#: only mask characters (``password=\u2022\u2022\u2022\u2022\u2022\u2022``).
_NOT_A_VALUE: Final[re.Pattern[str]] = re.compile(
    r"^(?:\[REDACTED|\$|<|\{|\*{3}|[" + MASK_CHARS + r"]+$)"
)


@dataclass(frozen=True)
class CheckedPart:
    """The checked bytes of one file part and what the check found."""

    content: bytes
    redactions: dict[str, int] = field(default_factory=dict)
    unclear_reasons: tuple[str, ...] = ()
    key_before: bool = False
    """Whether a key of this part can start in the part stored before it."""

    @property
    def unclear(self) -> bool:
        """Whether this part must go to quarantine."""
        return bool(self.unclear_reasons)


def _replace_known(text: str) -> tuple[str, dict[str, int]]:
    counts: dict[str, int] = {}
    for name in KNOWN_SECRET_PATTERNS:
        spans = secret_spans(get_pattern(name), text)
        if not spans:
            continue
        counts[name] = len(spans)
        marker = f"[REDACTED:{name}]"
        pieces: list[str] = []
        last = 0
        for start, end in spans:
            pieces.append(text[last:start])
            pieces.append(marker)
            last = end
        pieces.append(text[last:])
        text = "".join(pieces)
    return text, counts


def _is_a_value(value: str) -> bool:
    return len(value) >= 6 and not _NOT_A_VALUE.match(value)


def _holds_a_value(node: object) -> bool:
    """Whether *node*, or any string inside a list or object of it, is a value."""
    if isinstance(node, str):
        return _is_a_value(node)
    if isinstance(node, list):
        return any(_holds_a_value(item) for item in node)
    if isinstance(node, dict):
        return any(_holds_a_value(item) for item in node.values())
    return False


def _has_unclear_secret(text: str) -> bool:
    """A ``name=value`` pair of :data:`_UNCLEAR_SECRET`, or a quoted pair whose
    name the shared name rule hides (:func:`iter_quoted_secret_fields`)."""
    return any(
        not _NOT_A_VALUE.match(match.group("value")) for match in _UNCLEAR_SECRET.finditer(text)
    ) or any(_is_a_value(found.value) for found in iter_quoted_secret_fields(text))


#: One line with its ``\n``, or the last line without one.
_LINE: Final[re.Pattern[str]] = re.compile(r"[^\n]*\n|[^\n]+")

_SECRET_NAME: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[_-])(?:password|passwd|pwd|passphrase|secret|client[_-]?secret|api[_-]?key"
    r"|access[_-]?key|secret[_-]?key|private[_-]?key|token)$",
    re.IGNORECASE,
)


def is_secret_key_name(name: str) -> bool:
    """Whether the JSON key *name* of an uploaded session line names a secret.

    It is :data:`_SECRET_NAME` or the shared name rule
    (``is_secret_param_name``). The check of ``meho sessions push`` on the
    laptop (``isSecretKeyName`` in ``cli/internal/cmd/sessions/secretname.go``)
    gives the same answer for every name. One table of names with their
    answers, ``cli/internal/cmd/sessions/testdata/secret_names.json``, is read
    by the tests of both.
    """
    return bool(_SECRET_NAME.search(name)) or is_secret_param_name(name)


class _JsonWalk:
    """Check every string of one parsed JSON value, and every name with its value."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.unclear = False
        self.key_before = False

    def text(self, value: str) -> str:
        if _KEY_MARK.search(value) is not None and _key_spans(value, {}).from_start:
            self.key_before = True
        cleaned, counts = _replace_known(value)
        for name, count in counts.items():
            self.counts[name] = self.counts.get(name, 0) + count
        if _has_unclear_secret(cleaned):
            self.unclear = True
        return cleaned

    def walk(self, node: object, *, in_snmp: bool = False) -> object:
        """Check *node*. A name counts as secret by :func:`is_secret_key_name`,
        as a bare ``community`` in an SNMP place, or as the ``value`` of a
        name/value pair with a secret name."""
        if isinstance(node, str):
            return self.text(node)
        if isinstance(node, list):
            return [self.walk(item, in_snmp=in_snmp) for item in node]
        if isinstance(node, dict):
            result: dict[str, object] = {}
            secret_pair = is_secret_name_value_pair(node)
            for key, value in node.items():
                checked_key = self.text(key)
                if checked_key in result:
                    self.unclear = True
                checked = self.walk(value, in_snmp=in_snmp or has_snmp_word(key))
                secret_name = (
                    is_secret_key_name(key)
                    or is_snmp_community_key(node, key, in_snmp=in_snmp)
                    or (secret_pair and key == "value")
                )
                if secret_name and _holds_a_value(checked):
                    self.unclear = True
                result[checked_key] = checked
            return result
        return node


#: The ``BEGIN`` or ``END`` line of a private key block, with its label. The
#: label takes the same forms as the ``pem_private_key`` pattern, also more
#: than one space between the words.
_KEY_MARK: Final[re.Pattern[str]] = re.compile(
    r"-----(BEGIN|END) ((?:[A-Z0-9]+ +)*)PRIVATE KEY-----"
)
_KEY_MARK_BYTES: Final[re.Pattern[bytes]] = re.compile(_KEY_MARK.pattern.encode("ascii"))
_KEY_MARKER: Final[str] = "[REDACTED:pem_private_key]"


def _json_value(body: str) -> object | None:
    """Return the parsed JSON object or array of one line, or ``None``."""
    if not body.lstrip().startswith(("{", "[")):
        return None
    try:
        parsed: object = json.loads(body)
    except ValueError:
        return None
    return parsed


@dataclass(frozen=True)
class _KeySpans:
    """The private key spans of one text, found by :func:`_key_spans`."""

    spans: list[tuple[int, int]]
    open_keys: dict[str, int]
    """The open keys per label at the end of the text."""
    from_start: bool
    """Whether an ``END`` line with no open key of its label hid the text from its start."""


def _in_json_line(text: str, pos: int) -> bool:
    start = text.rfind("\n", 0, pos) + 1
    stop = text.find("\n", pos)
    return _json_value(text[start : stop if stop != -1 else len(text)]) is not None


def _key_spans(text: str, open_keys: Mapping[str, int]) -> _KeySpans:
    """Find the private key blocks in plain text, in one pass over the marks.

    The same rule as the ``pem_private_key`` and ``pem_private_key_tail``
    rules of the log reads (:mod:`meho_backplane.redaction.patterns`):

    * The pass counts the open keys per label. A block starts at a
      ``BEGIN`` line while no key is open, and ends at the ``END`` line
      that closes the last open key. So keys whose lines are mixed are one
      block.
    * An ``END`` line with no open key of its label shows that the text
      before it is inside a key: the hidden span runs from the start of the
      text.
    * A key that stays open runs the block to the end of the text. The
      last line break stays, so the next part starts on a new line.

    *open_keys* are the keys open before the text: then the text starts
    inside a block. While no key is open, the marks in a JSON line do not
    count: each string of that line is checked on its own.
    """
    labels = dict(open_keys)
    count = sum(labels.values())
    block_start = 0
    spans: list[tuple[int, int]] = []
    from_start = False
    for mark in _KEY_MARK.finditer(text):
        if not count and _in_json_line(text, mark.start()):
            continue
        kind, label = mark.group(1, 2)
        if kind == "BEGIN":
            if not count:
                block_start = mark.start()
            labels[label] = labels.get(label, 0) + 1
            count += 1
        elif labels.get(label):
            labels[label] -= 1
            if not labels[label]:
                del labels[label]
            count -= 1
            if not count:
                spans.append((block_start, mark.end()))
        else:
            from_start = True
            spans = []
            if count:
                block_start = 0
            else:
                spans.append((0, mark.end()))
    if count:
        spans.append((block_start, len(text) - 1 if text.endswith("\n") else len(text)))
    return _KeySpans(spans, labels, from_start)


def open_private_keys(data: bytes, end: int) -> dict[str, int]:
    """The private keys in plain text that are open at the end of ``data[:end]``.

    Returns the number of open keys per label, by the rule of
    :func:`check_part`. An upload always sends the whole file, so the part
    stored before a new part shows whether the new part starts inside a key.
    """
    return _key_spans(data[:end].decode("utf-8", errors="replace"), {}).open_keys


def key_start_before(data: bytes, end: int) -> int:
    """Return the earliest offset of *data[:end]* that must be quarantined.

    A split or interleaved private key can span earlier uploads across plain
    text or JSON lines, so MEHO fails closed and quarantines from offset 0.
    """
    del data, end
    return 0


def _check_line(line: str, counts: dict[str, int]) -> tuple[str, bool, bool]:
    body = line.rstrip("\r\n")
    ending = line[len(body) :]
    parsed = _json_value(body)
    key_before = False
    if parsed is None:
        cleaned, found = _replace_known(body)
        unclear = _has_unclear_secret(cleaned)
    else:
        walker = _JsonWalk()
        checked = walker.walk(parsed)
        found, unclear, key_before = walker.counts, walker.unclear, walker.key_before
        cleaned = (
            body if not found else json.dumps(checked, ensure_ascii=False, separators=(",", ":"))
        )
    for name, count in found.items():
        counts[name] = counts.get(name, 0) + count
    return cleaned + ending, unclear, key_before


def _check_lines(text: str, counts: dict[str, int]) -> tuple[str, bool, bool]:
    """Check each line of *text*; the first and the last line can be parts of a line."""
    unclear = False
    key_before = False
    pieces: list[str] = []
    for line in _LINE.findall(text):
        cleaned, line_unclear, line_key_before = _check_line(line, counts)
        pieces.append(cleaned)
        unclear = unclear or line_unclear
        key_before = key_before or line_key_before
    return "".join(pieces), unclear, key_before


def check_part(
    raw: bytes, *, open_keys: Mapping[str, int] | None = None, stored_before: bool = False
) -> CheckedPart:
    """Check one file part line by line: replace known secrets, say when it is unclear.

    A line that is a JSON object or array (a JSON Lines transcript) is
    parsed, and each string in it is checked. So a replacement never breaks
    the JSON, and a ``"password": "..."`` pair is seen as a name and a
    value. A line that changed is written back as compact JSON; a line with
    no finding keeps its bytes. Any other line is checked as plain text.

    A private key block in plain text becomes one marker (:func:`_key_spans`).
    *open_keys* are the keys of an earlier upload that are open where this
    part starts (:func:`open_private_keys`): then the part starts inside a
    block. *stored_before* says that an earlier upload stored the start of
    the file. A block that starts or ends outside this part sends the part
    to quarantine. So does an ``END`` line with no ``BEGIN`` line (in plain
    text, in a decoded JSON string, or in non-UTF-8 bytes) when the start of
    the file is stored before: *key_before* of the result is set so every
    earlier upload of the file moves to quarantine too.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        non_utf8_key_before = stored_before and (
            bool(open_keys) or _KEY_MARK_BYTES.search(raw) is not None
        )
        reasons_raw: tuple[str, ...] = ("not_utf8_text",)
        if non_utf8_key_before:
            reasons_raw += ("split_private_key",)
        return CheckedPart(content=raw, unclear_reasons=reasons_raw, key_before=non_utf8_key_before)
    found = _key_spans(text, open_keys or {})
    counts: dict[str, int] = {}
    unclear = False
    json_key_before = False
    pieces: list[str] = []
    last = 0
    for start, end in found.spans:
        cleaned, piece_unclear, piece_key_before = _check_lines(text[last:start], counts)
        pieces += [cleaned, _KEY_MARKER]
        unclear = unclear or piece_unclear
        json_key_before = json_key_before or piece_key_before
        last = end
    cleaned, piece_unclear, piece_key_before = _check_lines(text[last:], counts)
    pieces.append(cleaned)
    unclear = unclear or piece_unclear
    json_key_before = json_key_before or piece_key_before
    if found.spans:
        counts["pem_private_key"] = counts.get("pem_private_key", 0) + len(found.spans)
    reasons: tuple[str, ...] = ()
    if unclear:
        reasons += ("possible_secret",)
    key_before = (found.from_start or json_key_before) and stored_before
    if open_keys or found.open_keys or key_before:
        reasons += ("split_private_key",)
    return CheckedPart(
        content="".join(pieces).encode("utf-8"),
        redactions=counts,
        unclear_reasons=reasons,
        key_before=key_before,
    )
