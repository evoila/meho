# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tier-1 named-pattern library for the connector-boundary redactor.

Initiative #805 (G11.4 Safety, C1), Task #1070 (T1). This module ships
the **deterministic, hot-path** half of the tiered redaction design
sketched in #805 §Approach: a small, fixed set of regexes targeting
infra-leak shapes (authorization headers, bearer/JWT/API tokens,
kubeconfig, network identifiers). Free-text NER is out of scope here --
that is Tier-2 Microsoft Presidio in C1-c (#1072).

Why named (vs raw inline regex)? Three reasons:

1. **Policy YAML stays readable.** A policy author references
   ``bearer_token`` by name; the regex itself is owned, version-pinned,
   and unit-tested in this module.
2. **Audit manifests carry semantic types**, not opaque match indices.
   Downstream consumers (C1-b audit row, C1-d round-trip CI gate) bin
   by ``pattern.name`` -- which would be brittle if the name were the
   regex source.
3. **Calibration without a YAML rev.** A false-positive against e.g.
   ``fqdn`` is fixed by editing :data:`NAMED_PATTERNS` in this file
   plus a regression test; every policy that references the name picks
   up the fix on the next process boot.

**Pattern contract.** Every entry in :data:`NAMED_PATTERNS` is a
pre-compiled :class:`re.Pattern` with the ``re.IGNORECASE`` flag where
casing varies in the wild (HTTP header names; hex tokens). Patterns are
**anchored to a boundary** (word boundary or punctuation) wherever
possible so they do not over-match in the middle of unrelated text;
the engine then redacts the full match span (group 0). Patterns capture
the *value* shape, not the surrounding context, except for
``authorization_header`` where the redacted span is the whole
``Authorization: ...`` line because the header name itself is the
operator-facing signal. Seven named patterns, ``api_key``, ``bind_key_secret``,
``kubeconfig``, ``url_secret``, ``pem_private_key``, ``pem_private_key_tail`` and
``command_line_secret``, are not a regex: each is a :class:`SecretFinder`.
``bind_key_secret`` (see :mod:`.bind_secret`)
reads BIND config text the way BIND does and reports only the value
spans, so the keyword and the comments around them stay readable.

**False-positive posture.** Tier-1 is the cheap layer. It will
*occasionally* over-redact a benign UUID-shaped or FQDN-shaped string,
and an operator who needs to surface those can scope the rule with
``connector_id`` / ``op`` (see :mod:`.policy`). The opposite mistake
(under-redaction of a real secret) is the one we cannot afford -- the
trust boundary is the API surface, per the parent goal (#800).
"""

from __future__ import annotations

import re
from typing import Final, Protocol

from meho_backplane.redaction.bind_secret import BIND_KEY_SECRET
from meho_backplane.redaction.command_secret import COMMAND_SECRET, MASK_CHARS
from meho_backplane.redaction.url_secret import URL_SECRET

__all__ = [
    "MASK_CHARS",
    "NAMED_PATTERNS",
    "PATTERN_NAMES",
    "VENDOR_TOKEN_SHAPES",
    "SecretFinder",
    "ends_with_key_end",
    "get_pattern",
    "secret_spans",
]


class SecretFinder(Protocol):
    """A named pattern that is code, not a regex.

    The engine replaces every span the finder reports and leaves the
    rest of the text as it is.
    """

    def secret_spans(self, text: str) -> list[tuple[int, int]]:
        """Return ``(start, end)`` of every secret in *text*, left to right."""


# Secret-*value* character class shared by the labelled-secret patterns
# below. The previous class (alphanumerics plus ``. _ - + / =`` only)
# stopped at the first punctuation byte, so a value like
# ``P@ssw0rd!withMore`` was captured only partially -- or not at all
# when the leading run of in-class bytes was shorter than the
# pattern's minimum -- leaving the
# secret (or its tail) in cleartext past the redaction span. A value is
# now consumed to its *natural delimiter*: whitespace or a quote
# (quotes bound the ``key: 'value'`` shape and terminate JSON string
# leaves). A single negated character class keeps matching linear (no
# nested quantifiers, so no catastrophic backtracking); the explicit
# upper bound keeps a pathological unbroken blob from being swallowed
# wholesale. Opaque-ID false positives (Git SHAs, build hashes) stay
# out because every pattern using this class still requires labelled
# context (``Authorization:`` / ``Bearer`` / ``password=``-style).
_VALUE_CHARS: Final[str] = r"[^\s'\"]"

#: Upper bound on one secret-value run. Generous enough that real
#: credentials (JWTs, PATs, DSNs) are consumed whole -- a cap a secret
#: routinely exceeded would reintroduce the tail-leak the widened class
#: exists to close -- while still bounding the redacted span on
#: degenerate multi-kilobyte unbroken blobs.
_VALUE_MAX: Final[int] = 4096


# -- Authorization-style headers --------------------------------------------
#
# ``Authorization: Bearer <jwt>`` and ``Authorization: Basic
# <base64>`` are the two RFC 7235 shapes operators paste into ticket
# bodies and log lines. We match the whole header line so the audit
# manifest carries the type label ``authorization_header`` rather than
# the inner-token type -- the operator-facing signal is the header
# itself. ``re.IGNORECASE`` covers ``authorization`` / ``Authorization``
# / ``AUTHORIZATION`` (HTTP header names are case-insensitive per
# RFC 7230). The credential part consumes :data:`_VALUE_CHARS` to its
# natural delimiter so schemes carrying punctuation-rich parameters
# (``Digest``, proxy DSNs) are redacted whole.
_AUTHORIZATION_HEADER = re.compile(
    r"Authorization\s*:\s*[A-Za-z]+\s+" + _VALUE_CHARS + "{1," + str(_VALUE_MAX) + "}",
    re.IGNORECASE,
)

# Bare bearer tokens: ``Bearer <opaque>``. Separate from
# authorization_header because operators paste ``Bearer eyJ...`` into
# Slack snippets without the surrounding header name (curl ``-H "Bearer
# ..."`` is wrong but common). The token body consumes
# :data:`_VALUE_CHARS` to whitespace / quote / end so opaque tokens
# carrying punctuation are captured whole; the leading ``\b`` anchor
# prevents matching ``foobarBearer ...`` mid-word.
_BEARER_TOKEN = re.compile(
    r"\bBearer\s+" + _VALUE_CHARS + "{8," + str(_VALUE_MAX) + "}",
    re.IGNORECASE,
)

# JWTs: three base64url segments separated by dots, header starts with
# ``ey`` (the base64 of ``{"``). The 16-char minimum on header/payload
# segments avoids matching arbitrary ``a.b.c`` strings while still
# catching the smallest real JWTs (which run ~80+ chars total).
_JWT = re.compile(
    r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
)

# Generic API keys / secret tokens. This is intentionally narrow: we
# only match labelled secrets followed by ``=`` / ``:`` and a
# non-trivial value. Covered labels:
#
#   ``api[_-]?key``, ``access[_-]?token``, ``refresh[_-]?token``,
#   ``auth[_-]?token``, ``session[_-]?token``, ``token`` (bare),
#   ``secret(?:[_-]?(?:key|id))?``, ``private[_-]?key``,
#   ``password``, ``passwd``, ``pwd``, ``pw`` (``pw: ...``, ``DB_PW=...``),
#   ``client[_-]?secret``,
#   and ``bindpw`` / ``rootpw`` / ``olcRootPW:`` and the netrc
#   ``password`` as the first word of a line (see below)
#
# More-specific ``*_token`` / ``secret[_-]?id`` / ``private[_-]?key``
# members are listed before the broad bare ``token`` member so that the
# leftmost-first alternation rule does not shadow them (both orders
# match identically here since the value tail is group 0, but the
# ordering makes the intent readable).
#
# A naked 40-char base64 string in a paragraph is **not** matched
# because the false-positive rate against opaque IDs (Git SHAs,
# build hashes, CSP nonces) would be intolerable; downstream Tier-2 NER
# can take a second pass on free text.
#
# The value tail consumes :data:`_VALUE_CHARS` to its natural delimiter
# (whitespace / quote / end of blob), so a punctuated value like
# ``password: 'hunter2$plus#tail'`` is redacted whole instead of being
# truncated at the first out-of-class byte -- the label requirement is
# what keeps the false-positive posture, not the value alphabet.
#
# A value that already is a ``[REDACTED:<name>]`` placeholder is not a
# secret: an earlier pass (the engine itself, or a read that checks a
# file before it returns it) wrote it. Matching it again would take the
# label away with it (``password: [REDACTED:param_name]`` would become
# ``[REDACTED:api_key]``), so the look-ahead leaves it alone. Only a
# complete placeholder is skipped: ``[REDACTED:``, a name, ``]`` and
# then the end of the value (whitespace, a quote or the end of the
# blob). A value that only starts like one (``[REDACTED:made-up``) or
# that goes on after the ``]`` (``[REDACTED:x]made-up``) is a value
# like any other and is redacted whole.
#
# The label may follow ``_`` or ``-`` (``DB_PASSWORD=...``,
# ``GITHUB_TOKEN=...``, ``x-api-key: ...``), so the start is "no letter or
# digit before the label" instead of ``\b``: ``_`` is a word character,
# and ``\b`` would see no boundary between ``DB_`` and ``PASSWORD``. A
# label glued to letters (``mypassword=``) still does not match.
_NOT_A_PLACEHOLDER: Final[str] = r"(?!\[REDACTED:[^\]\s'\"]+\](?!" + _VALUE_CHARS + "))"
# ``MASK_CHARS`` (the characters a tool prints in place of a typed password)
# is defined in :mod:`.command_secret`, which this module imports.
# A value made only of mask characters is not a secret either. A tool that
# reads a password prints just ``*`` for each key, and the label ends the
# line before it (``Enter SYS user password:`` then ``*****``). The match
# crosses that line break, so the prompt line was hidden. Only a value
# that is mask characters to its end is skipped: ``****abc123`` goes on
# after the masks and is redacted whole.
_NOT_A_MASK: Final[str] = r"(?![" + MASK_CHARS + "]+(?!" + _VALUE_CHARS + "))"
# A second form is read by line. The nslcd ``bindpw`` and the slapd
# ``rootpw`` settings write the label, a space and the value; the slapd
# LDIF config writes ``olcRootPW:`` (``olcRootPW::`` for a base64 value)
# and the value. Only a line whose first word (after spaces) is one of
# these labels matches, and the rest of the line is the value, so a value
# with a space is hidden whole. An ``olcRootPW`` value goes on over the
# lines after it that start with one space (an LDIF line that is too long
# is folded that way). A line starts at the start of the text, after a
# byte order mark there, and after a new line or a carriage return alone.
# The label in the middle of a sentence does not match. A value that is a
# placeholder or only mask characters to the end of the line is left
# alone, like above.
#
# A netrc file (``machine <host> login <user> password <value>``, also
# over more lines) writes the label ``password``, a space and the value.
# A line that starts with ``machine``, ``default``, ``login``, ``account``
# or ``password`` and holds the word ``password`` hides the word after it,
# or the quoted text after it, also right after the first word
# (``default password ...``). These netrc words are lower case.
_LINE_START: Final[str] = r"(?<![^\n\r\ufeff])[ \t]*"
_LINE_END: Final[str] = r"[ \t]*(?=[\r\n]|\Z)"
_NOT_HIDDEN_YET: Final[str] = (
    r"(?!\[REDACTED:[^\]\s'\"]+\]" + _LINE_END + ")"
    r"(?![" + MASK_CHARS + r"]+" + _LINE_END + ")"
)
_LINE_LABEL_SECRET: Final[str] = (
    _LINE_START
    + r"(?:(?:bindpw|rootpw)[ \t]+"
    + _NOT_HIDDEN_YET
    + r"\S[^\r\n]*"
    + r"|olcRootPW::?[ \t]*"
    + _NOT_HIDDEN_YET
    + r"\S[^\r\n]*(?:\r?\n [^\r\n]*)*"
    + r"|(?-i:(?:(?:machine|default|login|account)[ \t](?:[^\r\n]*?[ \t])?password[ \t]+"
    + r"|password[ \t]+(?![=:])))"
    + _NOT_HIDDEN_YET
    + r"""(?:"[^"\r\n]*"?|[^\s"]\S*))"""
)
# A YAML nested mapping key on the next line (for example cert-manager's
# ``privateKey:\n  algorithm: ECDSA``) is a sub-block header, not a scalar
# secret value. Same-line values still match freely; a value on the following
# line matches only when it is not itself a ``key:`` YAML mapping entry (so
# ``password:\nhunter2-made-up`` still redacts, while a real secret inside a
# nested block such as ``privateKey:\n  token: <secret>`` is redacted on its
# own line rather than leaving its value exposed after swallowing ``token:``).
_API_KEY_SEP: Final[str] = (
    r"(?:[ \t]*[=:][ \t]*"
    r"|[ \t]*[=:](?:[ \t]*\r?\n)+[ \t]*(?![A-Za-z_][A-Za-z0-9_.-]*:(?:[ \t\r\n]|$)))"
)
_API_KEY = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"api[_-]?key"
    r"|access[_-]?token"
    r"|refresh[_-]?token"
    r"|auth[_-]?token"
    r"|session[_-]?token"
    r"|secret(?:[_-]?(?:key|id))?"
    r"|private[_-]?key"
    r"|password|passwd|pwd|pw"
    r"|client[_-]?secret"
    r"|token"
    r")"
    + r"(?P<sep>"
    + _API_KEY_SEP
    + r")(?P<quote>['\"]?)"
    + _NOT_A_PLACEHOLDER
    + _NOT_A_MASK
    + _VALUE_CHARS
    + r"{8,}['\"]?"
    + "|"
    + _LINE_LABEL_SECRET,
    re.IGNORECASE,
)

#: The text in front of a label that is the key of its line: an indent,
#: a list dash, comment marks, ``export``, an opening quote and the first
#: words of a longer key (``DB_`` of ``DB_PASSWORD``).
_LINE_KEY_START: Final = re.compile(
    r"[ \t]*+(?:-[ \t]++)?(?:[#;][ \t]*+)*+(?:export[ \t]++)?['\"]?"
    r"(?:[A-Za-z0-9_][A-Za-z0-9_.\-]*+)?",
    re.IGNORECASE,
)

#: A line break.
_LINE_BREAK: Final = re.compile(r"[\r\n]")

#: The rest of a quoted value up to its closing quote. In double quotes,
#: ``\\`` keeps the next character, so an escaped quote (``\\"``) does not
#: close it. In single quotes a ``\\`` is a plain character, as in a shell
#: and in YAML, so ``'...\\'`` closes at the ``'``.
_CLOSING_QUOTE: Final = {
    '"': re.compile(r'(?:[^"\\]|\\.)*+"'),
    "'": re.compile(r"[^']*+'"),
}

#: A quoted part glued to a value. A quote followed by a space, ``,``,
#: ``:``, ``}``, ``]`` or the end of the line ends a JSON or Python string
#: around the value; it is not the start of a part. A part with no closing
#: quote runs to the end of the line.
_GLUED_QUOTE: Final[str] = r"""(?:"(?![\s,:}\]]|$)(?:[^"\\]|\\.)*+"?|'(?![\s,:}\]]|$)[^']*+'?)"""

#: The value as one shell word: plain, escaped and quoted parts glued
#: together (``"first"second``, ``first\\ second``, ``first'second'``). A
#: space, ``;``, ``|`` or ``&`` ends it, and so does an escaped line break
#: (``\\n``, ``\\r``) of a JSON text after the first part.
_SHELL_WORD: Final = re.compile(
    r"""(?:"(?:[^"\\]|\\.)*+"|'[^']*+'|\\.|[^\s"'\\;|&])"""
    + r"""(?:"""
    + _GLUED_QUOTE
    + r"""|\\[^nr]|[^\s"'\\;|&])*+"""
)


class _LabelledSecret:
    """Rule ``api_key``: a secret-like label, ``=`` or ``:``, and its value.

    The value ends at white space or a quote, with two wider cases:

    * When the label is the key of its line and a ``:`` or a space stands
      between it and the value (a YAML field, an INI setting), the rest of
      the line is the value. So ``password: longishvalue123 4567 tail`` is
      hidden whole, not only up to its first space.
    * A value in quotes runs to its closing quote on the same line, or to
      the end of the line when the quote is not closed. An escaped quote
      (``\\"``) does not close a double-quoted value.

    Else the value is one shell word: quoted, escaped and plain parts glued
    together are one value (``"first"second``), so no part of it is left
    after the marker. ``KEY=value`` with no space keeps the one-word value
    of a shell, so the command words after it stay readable
    (``PGPASSWORD=... pg_dump app``), and so does the label later in a
    sentence.
    """

    def secret_spans(self, text: str) -> list[tuple[int, int]]:
        """Return the span of each labelled value, widened as the class says."""
        spans: list[tuple[int, int]] = []
        # The start of the line at *searched*; each part of the text is
        # searched for a line break once. *stop* is the first line break
        # after *searched*, and *checked* the line whose start was read:
        # only the first label of a line can be its key, because a later
        # label has the ``=`` or ``:`` of the first in front of it. So a
        # line with many labels is read once, not once per label.
        line_start = searched = 0
        stop = checked = -1
        for match in _API_KEY.finditer(text):
            start, end = match.span()
            if start < searched:
                continue
            line_start = _line_start(text, line_start, searched, start)
            sep, quote = match["sep"], match["quote"]
            if sep is not None:
                if stop < end:
                    line_end = _LINE_BREAK.search(text, end)
                    stop = line_end.start() if line_end else len(text)
                key_of_line = (
                    sep != "="
                    and checked != line_start
                    and bool(_LINE_KEY_START.fullmatch(text, line_start, start))
                )
                checked = line_start
                closed = not quote or _CLOSING_QUOTE[quote].match(text, match.end("quote"), stop)
                if key_of_line or not closed:
                    end = stop
                else:
                    word = _SHELL_WORD.match(text, match.start("quote"), stop)
                    end = max(end, word.end()) if word else end
            spans.append((start, end))
            line_start, searched = _line_start(text, line_start, start, end), end
        return spans


def _line_start(text: str, line_start: int, start: int, end: int) -> int:
    """The start of the line at *end*, when *line_start* is the one at *start*."""
    return max(line_start, text.rfind("\n", start, end) + 1, text.rfind("\r", start, end) + 1)


_LABELLED_SECRET = _LabelledSecret()

# Vendor access tokens with a clear prefix. The prefix says what the text
# is, so the token is hidden alone and inside a sentence, with no label in
# front of it. Each entry of :data:`VENDOR_TOKEN_SHAPES` is one vendor form:
#
#   * GitHub tokens: ``ghp_``, ``gho_``, ``ghu_``, ``ghs_``, ``ghr_`` and 20
#     or more letters or digits, and ``github_pat_`` + 22 letters or digits +
#     ``_`` + 59 letters or digits;
#   * GitLab personal tokens: ``glpat-`` and 20 or more letters, digits,
#     ``_`` or ``-``;
#   * cloud access key ids: ``AKIA`` / ``ASIA`` and 16 capitals or digits;
#   * chat tokens: ``xox`` + one letter + ``-``, then a number, up to three
#     more numbers and a last part of 20 or more letters or digits, all
#     joined by ``-``; the same after ``xoxe.``; the older bot form
#     ``xoxb-`` + 8 to 14 digits + ``-`` + 18 to 26 letters or digits; and
#     the cookie ``xoxd-`` + 40 to 1000 letters, digits or ``%`` codes. A
#     name of the same shape (``xoxb-1-releasenotes2026``) is hidden too;
#   * payment secret keys: ``sk_live_`` and ``rk_live_`` and 24 or more
#     letters or digits.
#
# A letter, a digit or ``_`` right before the prefix makes it part of a
# longer name (``x_ghp_...``, ``my_sk_live_...``), so it is not matched, and
# neither is a token between two ``_``. Every repeat has an upper bound, so
# the scan time grows in step with the length of the text. No repeat holds
# another repeat, because the Go regexps of the command line client refuse
# such an entry (``%[0-9A-Fa-f][0-9A-Fa-f]`` writes the two hex digits out). A text longer
# than the bound is not matched; real tokens of these vendors are much
# shorter.
#
# A text with no clear prefix stays visible unless a secret-like label
# (``api_key``) or a secret-named key stands in front of it: a long hex
# text, plain base64, three random parts with two dots. A long hex text is
# also a commit id or a checksum, and a result shows those whole. A new
# prefix of the same clear kind goes here, with its row in
# ``tests/test_secret_shapes_table.py``. The command line client keeps the
# same entries for its own upload check (``cli/internal/cmd/sessions/
# secretcheck.go``); ``tests/test_secret_shapes_go_list.py`` checks that the
# two lists are the same.
VENDOR_TOKEN_SHAPES: Final[tuple[str, ...]] = (
    r"gh[pousr]_[A-Za-z0-9]{20,255}",
    r"github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}",
    r"glpat-[A-Za-z0-9_-]{20,255}",
    r"(?:AKIA|ASIA)[A-Z0-9]{16}",
    r"(?:xoxe\.)?xox[a-z]-[0-9]{1,20}(?:-[0-9]{1,20}){0,3}-[A-Za-z0-9]{20,255}",
    r"xoxb-[0-9]{8,14}-[A-Za-z0-9]{18,26}",
    r"xoxd-(?:[A-Za-z0-9]|%[0-9A-Fa-f][0-9A-Fa-f]){40,1000}",
    r"[rs]k_live_[A-Za-z0-9]{24,255}",
)

_VENDOR_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:" + "|".join(VENDOR_TOKEN_SHAPES) + r")(?![A-Za-z0-9_])",
)

# PEM private keys (``RSA PRIVATE KEY``, ``EC PRIVATE KEY``, ``ENCRYPTED
# PRIVATE KEY``, ``OPENSSH PRIVATE KEY``, plain ``PRIVATE KEY``), also
# with more than one space in the label. Public keys and certificates do
# not match. Two rules read the ``BEGIN`` and ``END`` lines with the same
# code, each on its own: ``pem_private_key`` (the whole block) and
# ``pem_private_key_tail`` (a key whose ``BEGIN`` line is before the text).

#: The ``BEGIN`` or ``END`` line of a private key.
_PEM_PRIVATE_KEY_MARK = re.compile(r"-----(BEGIN|END) ((?:[A-Z0-9]+ +)*)PRIVATE KEY-----")


def ends_with_key_end(text: str, stop: int) -> bool:
    """Return whether ``text[:stop]`` ends with the ``END`` line of a private key."""
    start = text.rfind("-----END ", 0, stop)
    return start >= 0 and _PEM_PRIVATE_KEY_MARK.fullmatch(text, start, stop) is not None


def _pem_key_marks(text: str) -> tuple[int, list[tuple[int, int]]]:
    """Read the ``BEGIN`` and ``END`` lines of private keys in one pass.

    Returns ``(tail_end, blocks)``:

    * ``tail_end`` is the end of the last ``END`` line with no open
      ``BEGIN`` line of its label before it, or ``0`` when there is none.
    * ``blocks`` are the key blocks, left to right, never overlapping. A
      block starts at a ``BEGIN`` line while no key is open. It ends at
      the ``END`` line that closes the last open key, so keys whose lines
      are mixed in one text are one block. A key that stays open runs
      the block to the end of the text.

    The pass keeps the number of open keys per label, so the work per
    line is the same however many keys are open.
    """
    open_labels: dict[str, int] = {}
    open_count = 0
    block_start = 0
    blocks: list[tuple[int, int]] = []
    tail_end = 0
    for mark in _PEM_PRIVATE_KEY_MARK.finditer(text):
        kind, label = mark.group(1, 2)
        if kind == "BEGIN":
            if not open_count:
                block_start = mark.start()
            open_labels[label] = open_labels.get(label, 0) + 1
            open_count += 1
        elif label in open_labels:
            open_labels[label] -= 1
            if not open_labels[label]:
                del open_labels[label]
            open_count -= 1
            if not open_count:
                blocks.append((block_start, mark.end()))
        else:
            # An open block goes on; the tail span joins it.
            tail_end = mark.end()
    if open_count:
        blocks.append((block_start, len(text)))
    return tail_end, blocks


class _PemPrivateKey:
    """Rule ``pem_private_key``: every private key block in the text.

    A block runs from a ``BEGIN`` line to the ``END`` line that closes
    the last open key, or to the end of the text when a key stays open
    (a block cut off before its ``END`` line).
    """

    def secret_spans(self, text: str) -> list[tuple[int, int]]:
        """Return the key blocks of :func:`_pem_key_marks`."""
        return _pem_key_marks(text)[1]


class _PemPrivateKeyTail:
    """The part of a private key from the start of the text to its ``END`` line.

    A log read returns a window of the log: the last lines, a time range,
    or an answer cut from the front at a size limit. When the window starts
    inside a key, the text holds the key body and the ``END`` line but no
    ``BEGIN`` line. An ``END`` line with no open ``BEGIN`` line of the same
    label before it shows that all text before it is inside that key. So
    this finder reports one span: from the start of the text to the end of
    the last such ``END`` line, joined with every key block that starts
    before that end. An ``END`` line closes one open key of its label, so
    a later ``END`` line of that label with no open key of that label
    ends a key tail again.

    One pass over the text, so the scan time grows in step with its length.
    The text is not judged by its shape: without an ``END`` line, nothing
    is reported.
    """

    def secret_spans(self, text: str) -> list[tuple[int, int]]:
        """Return ``[(0, end)]`` up to the last ``END`` line with no ``BEGIN`` before it."""
        tail_end, blocks = _pem_key_marks(text)
        if not tail_end:
            return []
        end = tail_end
        for start, stop in blocks:
            if start >= end:
                break
            end = max(end, stop)
        return [(0, end)]


_PEM_PRIVATE_KEY = _PemPrivateKey()
_PEM_PRIVATE_KEY_TAIL = _PemPrivateKeyTail()

# Kubeconfig: the giveaway is ``apiVersion: v1`` + ``kind: Config``
# nearby in the same blob. We match the whole document by locking onto
# the YAML preamble and then sweeping until the next blank line OR end
# of string (whichever comes first). Operators paste these into ticket
# bodies wholesale; redacting the file shell + leaving the structure is
# pointless, so we redact the full match.
_KUBECONFIG_BLOB = re.compile(
    r"apiVersion\s*:\s*v1[ \t]*\r?\n(?:.*\n){0,80}?kind\s*:\s*Config[ \t]*(?=\r?\n|$)"
    r"(?:\r?\n(?:.*\n){0,200}?(?:\r?\n|$))?",
    re.IGNORECASE,
)

# The private key of a kubeconfig, ``client-key-data``, is also hidden on its
# own: in JSON (escaped too), in a cut part of the file, in a file with a
# blank line or another key order, and in a sentence. The value is base64.
# After the ``:`` may stand comments, a tag (``!!binary``), an anchor and a
# block sign (``|``, ``>-``); the value may start on a later line and go on
# over the lines after it. A next line that is a ``key:`` is not a part of it.
# A line break may also be written as ``\\n``. Only the value is replaced.
# Repeats are possessive, and a comment or a tag has a length limit, so the
# scan time grows in line with the text.
_BREAK: Final[str] = r"(?:\r?\n|\\r\\n|\\n)"
_CLIENT_KEY_DATA = re.compile(
    r"client[_-]?key[_-]?data(?:\\*+['\"])?"
    r"(?:[ \t]|" + _BREAK + r")*+[:=]"
    r"(?:[ \t]|" + _BREAK + r"|\#[^\r\n]{0,200}+|[!&][^\s,{}\[\]]{0,100}+|[|>][0-9+\-]*+)*+"
    r"(?:\\*+['\"])?(?:[ \t]|" + _BREAK + r")*+"
    r"(?P<value>[A-Za-z0-9+/=]{16,}+"
    r"(?:(?:[ \t]*+\\?"
    + _BREAK
    + r")++[ \t]*+[A-Za-z0-9+/=]++(?![A-Za-z0-9_.\-]*+['\"]?[ \t]*+:))*+)",
    re.IGNORECASE,
)


class _Kubeconfig:
    """Rule ``kubeconfig``: a whole kubeconfig file, and each ``client-key-data`` value."""

    def secret_spans(self, text: str) -> list[tuple[int, int]]:
        """Return the file spans and the key values outside them, left to right."""
        files = [match.span() for match in _KUBECONFIG_BLOB.finditer(text)]
        values = [match.span("value") for match in _CLIENT_KEY_DATA.finditer(text)]
        spans: list[tuple[int, int]] = []
        for start, end in sorted(files + values):
            if spans and start < spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], end))
            else:
                spans.append((start, end))
        return spans


_KUBECONFIG = _Kubeconfig()

# crypt(3) password hashes as in ``/etc/shadow``: ``$<id>$`` then one to
# four ``$``-ended fields (salt, cost, parameters) then the hash itself.
# Covers MD5 (``$1$``), bcrypt (``$2a$`` / ``$2b$`` / ``$2x$`` / ``$2y$``),
# SHA-256 / SHA-512 (``$5$`` / ``$6$``), scrypt (``$7$``), yescrypt
# (``$y$``), gost-yescrypt (``$gy$``), SHA-1 (``$sha1$``) and Argon2.
# Fields stop at ``:`` so the other ``/etc/shadow`` columns stay readable.
# The look-behind keeps ``a$1$b`` style text in the middle of a word out.
_PASSWORD_HASH = re.compile(
    r"(?<![A-Za-z0-9$])\$(?:1|2[abxy]|5|6|7|y|gy|sha1|argon2(?:id|i|d))\$"
    r"(?:[^\s$:'\"]{1,256}\$){1,4}"
    r"[./A-Za-z0-9+=]{8,4096}",
)

# Ceph keys, as in a keyring file (``key = AQ...==``) and in the output
# of ``ceph auth ls`` / ``ceph auth get`` (``key: AQ...==``). A Ceph key
# is base64 of a fixed binary layout whose first bytes always encode to
# ``AQ``; the value is 40 characters long and ends in ``==``. The value
# shape decides the match: the ``AQ`` start and the length floor keep
# ``key = <path>`` and other short ``key`` settings out. So the label
# may be quoted, as in the JSON output of ``ceph auth get -f json``
# (``"key": "AQ...=="``), or be the end of a longer name
# (``CEPH_KEY=AQ...==``). The whole ``key = value`` pair is the match,
# like ``api_key``.
_CEPH_KEY = re.compile(
    r"(?i:key)['\"]?\s*[=:]\s*['\"]?"
    r"AQ[A-Za-z0-9+/]{30,}={0,2}['\"]?(?![A-Za-z0-9+/=])",
)

# BIND key secrets (#4617) are not a regex. A ``secret`` word inside a
# comment or a quoted key name looks like the keyword, and a regex
# cannot tell the two apart; one review found a comment that let the
# old rule run over a real key block. :mod:`.bind_secret` reads the
# text the way BIND does and reports only the value spans.

# UUIDs (RFC 4122 canonical 8-4-4-4-12 hex). UUIDs in operator-facing
# payloads are often resource identifiers (tenant id, agent run id) --
# arguably non-sensitive -- but they are stable per-tenant correlators
# that an LLM context window does not need. Tier-1 redacts; per-op
# scopes (see :mod:`.policy`) opt back in where needed.
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)

# IPv4 dotted-quad. The 0-255 per-octet constraint avoids matching
# arbitrary 4-tuples like build version numbers (``1.2.3.4`` parses as a
# valid IP but is also the canonical 4-segment marketing version, so a
# policy that needs to surface it scopes the rule out).
_IPV4 = re.compile(
    r"\b(?:25[0-5]|2[0-4][0-9]|[01]?[0-9]?[0-9])"
    r"(?:\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9]?[0-9])){3}\b",
)

# IPv6: full + compressed forms. Built from the union of the canonical
# RFC 5952 patterns; intentionally rejects the dual-IPv6/IPv4 embedded
# form (e.g. ``::ffff:192.0.2.1``) to keep the regex tractable -- the
# embedded-IPv4 half is caught by :data:`_IPV4` anyway.
_IPV6 = re.compile(
    r"(?<![:.A-Za-z0-9])"
    r"(?:"
    # 8-group full form (1762:0:0:0:0:B03:1:AF18)
    r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
    r"|"
    # Compressed forms with one ``::``
    r"(?:[0-9A-Fa-f]{1,4}:){1,7}:"
    r"|"
    r":(?::[0-9A-Fa-f]{1,4}){1,7}"
    r"|"
    r"(?:[0-9A-Fa-f]{1,4}:){1,6}(?::[0-9A-Fa-f]{1,4}){1,6}"
    r")"
    r"(?![:.A-Za-z0-9])",
)

# Fully-qualified domain names. We require at least two labels and a
# 2-24 char TLD with no leading digit (the leading-digit clause kills
# version triples like ``1.2.3``). Single-label hostnames (``localhost``,
# ``vcenter``) are out of scope -- they are not "fully qualified" by
# definition. The trailing-dot canonical FQDN form is allowed but
# optional. Labels follow RFC 1035 syntax (LDH; no leading/trailing
# hyphen; 1-63 chars), so we use the standard ``[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?``
# label production rather than free-form ``[A-Za-z0-9\-]+``.
_FQDN = re.compile(
    r"\b(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z][A-Za-z0-9\-]{1,23}\b",
)


#: Frozen mapping from pattern name to compiled regex or secret finder. Insertion order is
#: the canonical evaluation order (engine iterates rules, not patterns,
#: so this is documentation rather than a contract -- the engine applies
#: rules in policy order). Names match the catalogue called out in the
#: task body (#1070).
NAMED_PATTERNS: Final[dict[str, re.Pattern[str] | SecretFinder]] = {
    "authorization_header": _AUTHORIZATION_HEADER,
    "bearer_token": _BEARER_TOKEN,
    "jwt": _JWT,
    "api_key": _LABELLED_SECRET,
    "vendor_token": _VENDOR_TOKEN,
    "command_line_secret": COMMAND_SECRET,
    "kubeconfig": _KUBECONFIG,
    "pem_private_key": _PEM_PRIVATE_KEY,
    "pem_private_key_tail": _PEM_PRIVATE_KEY_TAIL,
    "password_hash": _PASSWORD_HASH,
    "ceph_key": _CEPH_KEY,
    "bind_key_secret": BIND_KEY_SECRET,
    "url_secret": URL_SECRET,
    "uuid": _UUID,
    "ipv4": _IPV4,
    "ipv6": _IPV6,
    "fqdn": _FQDN,
}

#: Stable, sorted tuple of pattern names; what the Pydantic policy
#: schema validates rule.pattern against. Sorted for deterministic
#: error messages.
PATTERN_NAMES: Final[tuple[str, ...]] = tuple(sorted(NAMED_PATTERNS))


def get_pattern(name: str) -> re.Pattern[str] | SecretFinder:
    """Return the compiled regex or the secret finder for *name*.

    Raises :class:`KeyError` with the known-names list when *name* is
    unknown -- the policy schema rejects unknown names at parse time
    via a field validator, so reaching this branch indicates a
    programmer error (engine wired up against a stale name).
    """
    try:
        return NAMED_PATTERNS[name]
    except KeyError as exc:
        raise KeyError(
            f"unknown named pattern {name!r}; known patterns: {', '.join(PATTERN_NAMES)}",
        ) from exc


def secret_spans(pattern: re.Pattern[str] | SecretFinder, text: str) -> list[tuple[int, int]]:
    """Return the spans *pattern* finds in *text*, left to right, never overlapping.

    A regex reports its whole matches. ``api_key`` reports its whole
    matches too, each to the end of its line when the label is the key of
    the line. ``kubeconfig`` reports a whole file, or only the value of a
    ``client-key-data`` outside such a file. Any other :class:`SecretFinder`
    (``bind_key_secret``, ``url_secret``, ``pem_private_key``,
    ``pem_private_key_tail``, ``command_line_secret``) reports only the
    secret part, so the text around it stays readable.
    The engine replaces exactly these spans.
    """
    if isinstance(pattern, re.Pattern):
        return [match.span() for match in pattern.finditer(text)]
    return pattern.secret_spans(text)
