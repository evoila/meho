# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The generic secret check for knowledge pages that come in from outside.

A page that holds a password, a token or a private key must not be
stored. :func:`find_secret` looks for the shapes of the one list of
secret shapes (:func:`~meho_backplane.redaction.secret_shapes.listed_patterns`):
login headers, bearer tokens, JWTs, labelled keys and passwords, vendor
access tokens, private key blocks, password hashes, Ceph keys, BIND key
secrets and secrets in links.

The check is generic on purpose. It holds no list of customer names,
host names or addresses. That list stays in the repo the pages come
from, and that repo's own CI job checks it before it sends the pages
(#5728).

A placeholder such as ``<password>`` or ``${TOKEN}`` is not a secret,
so a page can show what a setting looks like. A value is exempt only
when the whole value is one placeholder, with at most quotes around it
and punctuation after it: ``password: "<password>",`` is no secret,
``password=made-up-value:${TOKEN}``, ``password: made-up-value:${TOKEN}``
and ``password=Q7<k9Tz2LmN>p4`` are. Only the credential label or the
header name in front of the value comes off before the check, never a
part of the value. A private key block is never a placeholder.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

import structlog

from meho_backplane.broadcast.events import (
    has_snmp_word,
    is_secret_name_value_pair,
    is_secret_param_name,
    is_snmp_community_key,
    number_name_is_secret,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.operations._audit import resolve_audit_session_id
from meho_backplane.redaction.patterns import get_pattern, secret_spans
from meho_backplane.redaction.secret_fields import scrub_secret_fields_in_text
from meho_backplane.redaction.secret_markup import hide_secret_lines, hide_secret_xml
from meho_backplane.redaction.secret_shapes import listed_patterns
from meho_backplane.redaction.secret_text import _MAY_HOLD_SECRET_NAME

__all__ = [
    "SECRET_PATTERNS",
    "KbSecretDetectedError",
    "audit_kb_secret_refusal",
    "audit_kb_write_execution",
    "check_entry_for_secrets",
    "find_secret",
    "find_secret_in_identifier",
    "safe_kb_refusal_label",
]

#: The patterns the check runs: the one list of secret shapes, in its order,
#: without the shapes named here.
SECRET_PATTERNS: Final[tuple[str, ...]] = listed_patterns(
    {
        "command_line_secret": "product pages show example commands with flags",
        "kubeconfig": "product pages show config shapes all the time",
    }
)

#: Quoted JSON-like credential pairs (e.g. ``{"password": "secret"}``) that the
#: plain ``api_key`` label regex does not match because of the closing quote.
_QUOTED_KEY_STR_RE: Final[re.Pattern[str]] = re.compile(
    r"""(["'])([A-Za-z0-9_.-]{1,64})\1\s*:\s*(?:"([^"\r\n]+)"|'([^'\r\n]+)')"""
)
_QUOTED_KEY_NUM_RE: Final[re.Pattern[str]] = re.compile(
    r"""(["'])([A-Za-z0-9_.-]{1,64})\1\s*:\s*(-?\d+(?:\.\d+)?)"""
)
#: Unquoted labelled secrets (including short passwords like ``password: hunter2``
#: or quoted values with spaces) that the 8-char ``api_key`` shape does not catch.
_LABELLED_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?<![A-Za-z0-9_.-])"""
    r"""(password|passwd|passphrase|pwd|secret|api[_-]?key|access[_-]?key|"""
    r"""client[_-]?secret|auth[_-]?token|access[_-]?token|refresh[_-]?token|"""
    r"""bearer[_-]?token|private[_-]?key|signing[_-]?key|master[_-]?key|"""
    r"""session[_-]?secret|jwt[_-]?secret|webhook[_-]?secret|vault[_-]?token)"""
    r"""[ \t]*[:=](?:[ \t]*\r?\n[ \t]+(?![A-Za-z0-9_.-]+[ \t]*:)|[ \t]*)"""
    r"""(?:"([^"\r\n]+)"|'([^'\r\n]+)'|`([^`\r\n]+)`|([^\s,;[\]'"`#]+))""",
    re.IGNORECASE,
)
_NON_SECRET_LITERAL_VALUES: Final[frozenset[str]] = frozenset(
    {"null", "none", "true", "false", "nil", "empty", "unset", "n/a", "na"}
)
#: Single underscore before a known vendor token prefix in identifiers (e.g.
#: ``_ghp_...``, ``backup__ghp_...``) where ``_`` is a word char defeating ``\b``.
#: Uses a single ``_`` (never ``_+``) so scanning arbitrary underscore runs stays O(n).
_UNDERSCORE_TOKEN_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"_(?=(?:gh[pousr]_|github_pat_|glpat-|AKIA|ASIA|"
    r"sk-|sk_(?:live|test)_|rk_(?:live|test)_|xox[baprsd]-|hvs\.))"
)
#: Vendor token embedded inside an identifier with non-alphanumeric boundaries
#: (including leading and/or trailing underscores such as ``_ghp_..._``).
_EMBEDDED_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[^A-Za-z0-9])("
    r"gh[pousr]_[A-Za-z0-9]{36}"
    r"|github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}"
    r"|glpat-[A-Za-z0-9-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|sk-[A-Za-z0-9]{20,}"
    r"|xox[baprsd]-[A-Za-z0-9-]{10,}"
    r"|hvs\.[A-Za-z0-9-]{20,}"
    r")(?=$|[^A-Za-z0-9])"
)
#: One or more nested Markdown blockquote markers (``>``, ``> >``, ``>>>``).
_BLOCKQUOTE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^(?:[ \t]*>[ ]?)+")

#: A value that is one placeholder, with at most quotes around it and
#: punctuation after it: ``<password>``, ``${TOKEN}``, ``********``, or
#: ``[REDACTED:...]``.
#: Exact placeholder token after stripping outer quotes/punctuation.
_INNER_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:<[^<>\s]+>|\$\{[^{}\s]+\}|\*{3,}|[\u2022\u25cf]{3,}|\[REDACTED(?::[^\]\s]+)?\])$"
)
#: Standalone placeholder token inside structured JSON/YAML/XML snippets.
#: Replaced with ``[REDACTED:placeholder]`` before invoking :func:`hide_secret_text`
#: so legitimate documentation examples like ``{"password": ["<password>"]}`` are
#: exempt while mixed values like ``{"password": ["real:${TOKEN}"]}`` are refused.
_STANDALONE_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?<=[\s:"'`\[={,])(?:<[^<>\s]+>|\$\{[^{}\s]+\}|\*{3,}|[\u2022\u25cf]{3,})(?=[\s"'`\,\]});.,!?]|$)"""
)
#: A JSON/YAML array of placeholders, redaction markers, or empty/bool/null values.
_PLACEHOLDER_ARRAY_RE: Final[re.Pattern[str]] = re.compile(
    r"""\[\s*(?:(?:["']?\[REDACTED(?::[^\]\s]+)?\]["']?|""|''|null|true|false|\{\}|\[\])\s*"""
    r"""(?:,\s*(?:["']?\[REDACTED(?::[^\]\s]+)?\]["']?|""|''|null|true|false|\{\}|\[\])\s*)*)\]"""
)
#: A JSON/YAML mapping of placeholders, redaction markers, or empty/bool/null values.
_PLACEHOLDER_OBJECT_RE: Final[re.Pattern[str]] = re.compile(
    r"""\{\s*(?:["']?[A-Za-z0-9_.-]{1,64}["']?\s*:\s*"""
    r"""(?:["']?\[REDACTED(?::[^\]\s]+)?\]["']?|""|''|null|true|false|\{\}|\[\])\s*"""
    r"""(?:,\s*["']?[A-Za-z0-9_.-]{1,64}["']?\s*:\s*"""
    r"""(?:["']?\[REDACTED(?::[^\]\s]+)?\]["']?|""|''|null|true|false|\{\}|\[\])\s*)*)\}"""
)
#: What a regex pattern reports in front of the value: its credential
#: label or header name and the separator after it. Each regex starts
#: its match with exactly this, so only the label comes off, never a
#: part of the value. A pattern not listed here reports the bare value.
_LABEL_PREFIX: Final[dict[str, re.Pattern[str]]] = {
    "authorization_header": re.compile(r"Authorization\s*:\s*[A-Za-z]+\s+", re.IGNORECASE),
    "bearer_token": re.compile(r"Bearer\s+", re.IGNORECASE),
    "api_key": re.compile(r"[ \t]*(?i:bindpw|rootpw)[ \t]+|[A-Za-z0-9_-]+\s*[=:]\s*"),
    "ceph_key": re.compile(r"key['\"]?\s*[=:]\s*", re.IGNORECASE),
}
#: A key block cut off before its ``END`` line runs to the end of the
#: text, so its last word says nothing about the block. It is never exempt.
_NEVER_A_PLACEHOLDER: Final[frozenset[str]] = frozenset({"pem_private_key"})


#: Standalone placeholders for XML (never touches ``<tag>`` / ``</tag>`` markup).
_XML_STANDALONE_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?<=[\s>"'=])(?:\$\{[^{}\s]+\}|\*{3,}|[\u2022\u25cf]{3,}|&lt;[^&<>\s]+&gt;)(?=[\s<"'.,;!?]|$)"""
)
#: YAML block scalar indicator (``|``, ``>``, ``|-``, ``|2-``, ``|-2``, ``>+2``, ``>2+``).
_YAML_BLOCK_SCALAR_INDICATOR_RE: Final[re.Pattern[str]] = re.compile(
    r"^[|>](?:[+-][0-9]*|[0-9]+[+-]?)?$"
)
#: Escaped Unicode/hex byte sequences in JSON/YAML strings that can hide keywords or tokens.
_HAS_TEXT_ESCAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"\\(?:[uU][0-9a-fA-F]{4}|x[0-9a-fA-F]{2})"
)
#: Plain unquoted YAML numeric scalar (int/float/hex/oct/bin).
_YAML_NUMERIC_SCALAR_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:[+-]?(?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9][0-9_]*)?"
    r"|0[xXoObB][0-9a-fA-F_]+)$"
)


def _is_placeholder_only_yaml_block(text: str, match_start: int, match_end: int) -> bool:
    """Return True if a YAML block scalar after ``match_end`` holds only placeholders."""
    line_start = text.rfind("\n", 0, match_start) + 1
    key_indent = len(text[line_start:match_start]) - len(text[line_start:match_start].lstrip(" \t"))
    eol = text.find("\n", match_end)
    if eol == -1:
        return False
    rest_of_line = text[match_end:eol].strip()
    if rest_of_line and not rest_of_line.startswith("#"):
        return False
    found_content = False
    pos = eol + 1
    length = len(text)
    while pos < length:
        nl = text.find("\n", pos)
        line_end = length if nl == -1 else nl
        raw_line = text[pos:line_end].rstrip("\r")
        stripped = raw_line.strip()
        if stripped:
            indent = len(raw_line) - len(raw_line.lstrip(" \t"))
            if indent <= key_indent:
                break
            found_content = True
            if not _is_placeholder_value(stripped):
                return False
        if nl == -1:
            break
        pos = nl + 1
    return found_content


def _find_secret_patterns_in_text(text: str) -> str | None:
    """Scan a text representation for regex/pattern secret shapes and labelled secrets."""
    for name in SECRET_PATTERNS:
        pattern = get_pattern(name)
        for start, end in secret_spans(pattern, text):
            if name not in _NEVER_A_PLACEHOLDER and _is_placeholder(name, text[start:end]):
                continue
            line = text.count("\n", 0, start) + 1
            return f"{name} on line {line}"
    for match in _QUOTED_KEY_STR_RE.finditer(text):
        key_name = match.group(2)
        raw_val = match.group(3) if match.group(3) is not None else match.group(4)
        if not is_secret_param_name(key_name):
            continue
        if not raw_val.strip() or _is_placeholder_value(raw_val):
            continue
        line = text.count("\n", 0, match.start()) + 1
        return f"secret_param_name on line {line}"
    for match in _QUOTED_KEY_NUM_RE.finditer(text):
        key_name = match.group(2)
        if not number_name_is_secret(key_name):
            continue
        line = text.count("\n", 0, match.start()) + 1
        return f"secret_param_name on line {line}"
    for match in _LABELLED_SECRET_RE.finditer(text):
        quoted_val = next(
            (g for g in (match.group(2), match.group(3), match.group(4)) if g is not None), None
        )
        raw_val = quoted_val if quoted_val is not None else match.group(5)
        stripped = raw_val.strip()
        if not stripped or _is_placeholder_value(stripped):
            continue
        if quoted_val is None and stripped.casefold() in _NON_SECRET_LITERAL_VALUES:
            continue
        if (
            quoted_val is None
            and _YAML_BLOCK_SCALAR_INDICATOR_RE.fullmatch(stripped) is not None
            and _is_placeholder_only_yaml_block(text, match.start(), match.end())
        ):
            continue
        if (
            quoted_val is None
            and stripped.startswith("{")
            and _is_placeholder_only_flow_mapping(text, match.start(5))
        ):
            continue
        line = text.count("\n", 0, match.start()) + 1
        return f"secret_param_name on line {line}"
    return None


def _find_secret_in_text(text: str) -> str | None:
    """Scan a single text representation for secret shapes and labelled secrets."""
    hit = _find_secret_patterns_in_text(text)
    if hit is not None:
        return hit
    return _find_secret_in_structured_text(text)


_PLACEHOLDER_TOKEN: Final[str] = "[REDACTED:placeholder]"
_YAML_KEPT_TAGS: Final[frozenset[str]] = frozenset(
    {"tag:yaml.org,2002:bool", "tag:yaml.org,2002:null"}
)
_YAML_NUMERIC_TAGS: Final[frozenset[str]] = frozenset(
    {"tag:yaml.org,2002:int", "tag:yaml.org,2002:float"}
)
_MAX_YAML_AST_DEPTH: Final[int] = 24
_MAX_YAML_NODE_VISITS: Final[int] = 20_000
_MAX_EMBEDDED_TEXT_DEPTH: Final[int] = 3


def _iter_fenced_blocks(text: str) -> list[tuple[int, str]]:
    """Return ``(1-based start line, block body)`` for Markdown fenced blocks in O(n) time.

    Supports both backtick (```` ``` ````) and tilde (``~~~``) fences of length >= 3
    and emits unclosed fences through EOF so trailing YAML/JSON blocks are still scanned.
    """
    if "```" not in text and "~~~" not in text:
        return []
    blocks: list[tuple[int, str]] = []
    fence_char: str | None = None
    fence_len = 0
    start_line = 0
    buf: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip(" \t")
        if fence_char is None:
            if stripped.startswith(("```", "~~~")):
                ch = stripped[0]
                run_len = len(stripped) - len(stripped.lstrip(ch))
                rest = stripped[run_len:]
                if ch == "`" and "`" in rest:
                    continue
                fence_char = ch
                fence_len = run_len
                start_line = lineno + 1
                buf = []
        else:
            if stripped.startswith(fence_char * fence_len):
                run_len = len(stripped) - len(stripped.lstrip(fence_char))
                if stripped[run_len:].strip(" \t") == "":
                    blocks.append((start_line, "\n".join(buf)))
                    fence_char = None
                    fence_len = 0
                    buf = []
                    continue
            buf.append(line)
    if fence_char is not None and buf:
        blocks.append((start_line, "\n".join(buf)))
    return blocks


def _iter_indented_and_quoted_blocks(text: str) -> list[tuple[int, str]]:
    """Return ``(1-based start line, dedented block)`` for indented/blockquoted blocks."""
    import textwrap

    blocks: list[tuple[int, str]] = []
    lines = text.splitlines()

    # Indented code blocks (>= 4 spaces or leading tab), preserving internal blank lines.
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.startswith(("    ", "\t")) and line.strip():
            start = i + 1
            buf: list[str] = [line]
            i += 1
            while i < n and (lines[i].startswith(("    ", "\t")) or not lines[i].strip()):
                buf.append(lines[i])
                i += 1
            while buf and not buf[-1].strip():
                buf.pop()
            dedented = textwrap.dedent("\n".join(buf))
            blocks.append((start, dedented))
            for p_start, p_block in _iter_paragraph_blocks(dedented):
                blocks.append((start + p_start - 1, p_block))
        else:
            i += 1

    # Blockquoted Markdown sections (lines starting with one or more ">").
    i = 0
    while i < n:
        stripped = lines[i].lstrip(" \t")
        if stripped.startswith(">"):
            start = i + 1
            qbuf: list[str] = []
            while i < n and lines[i].lstrip(" \t").startswith(">"):
                qbuf.append(_BLOCKQUOTE_PREFIX_RE.sub("", lines[i]))
                i += 1
            qtext = "\n".join(qbuf)
            blocks.append((start, qtext))
            for f_start, f_block in _iter_fenced_blocks(qtext):
                blocks.append((start + f_start - 1, f_block))
            for p_start, p_block in _iter_paragraph_blocks(qtext):
                blocks.append((start + p_start - 1, p_block))
        else:
            i += 1
    return blocks


_YAML_NAME_VALUE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _split_yaml_kv_line(stripped: str) -> tuple[str, str] | None:
    """Parse one stripped YAML mapping line ``[- ]key: value`` in O(n) without regex."""
    body = stripped[2:].lstrip(" \t") if stripped.startswith(("- ", "-\t")) else stripped
    colon = body.find(":")
    if colon <= 0:
        return None
    key = body[:colon].strip(" \t")
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
        key = key[1:-1]
    return key.lower(), body[colon + 1 :].strip(" \t")


def _iter_paragraph_blocks(text: str) -> list[tuple[int, str]]:
    """Return ``(1-based start line, dedented paragraph)`` for non-blank paragraphs with ``:``."""
    import textwrap

    blocks: list[tuple[int, str]] = []
    lines = text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        if not lines[i].strip():
            i += 1
            continue
        start = i + 1
        buf: list[str] = []
        while i < n and lines[i].strip():
            buf.append(lines[i])
            i += 1
        chunk = "\n".join(buf)
        if ":" in chunk and _MAY_HOLD_SECRET_NAME.search(chunk):
            blocks.append((start, textwrap.dedent(chunk)))
            # Split around indent-0 prose lines (no ``:`` and not a YAML list item) so
            # prose like ``Note: ... \n These are the settings. \n snmp:\n  community: ...``
            # does not poison YAML parsing of the adjacent config block.
            run_start = 0
            run: list[str] = []
            for idx_in_buf, ln in enumerate(buf):
                ln_indent = len(ln) - len(ln.lstrip(" \t"))
                is_prose_barrier = (
                    ln_indent == 0 and ":" not in ln and not ln.lstrip(" \t").startswith("-")
                )
                if is_prose_barrier:
                    if run and len(run) < len(buf):
                        sub = "\n".join(run)
                        if ":" in sub and _MAY_HOLD_SECRET_NAME.search(sub):
                            blocks.append((start + run_start, textwrap.dedent(sub)))
                    run = []
                    run_start = idx_in_buf + 1
                else:
                    if not run:
                        run_start = idx_in_buf
                    run.append(ln)
            if run and len(run) < len(buf):
                sub = "\n".join(run)
                if ":" in sub and _MAY_HOLD_SECRET_NAME.search(sub):
                    blocks.append((start + run_start, textwrap.dedent(sub)))
    return blocks


def _find_yaml_name_value_pair_line(block: str) -> int | None:
    """Linear O(n) fallback for YAML ``name``/``key`` + ``value`` secret pairs in any order."""
    lines = block.splitlines()
    # Group lines into YAML-like mapping items; blank lines are allowed inside a YAML mapping.
    # Track O(1) classification flags and earliest candidate lines so worst-case work stays O(n).
    has_any_secret_name = False
    has_numeric_secret_name = False
    first_non_numeric_val_line: int | None = None
    first_numeric_val_line: int | None = None
    mapping_indent: int | None = None
    pending_value_indent: int | None = None

    for lineno, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        if pending_value_indent is not None:
            if indent > pending_value_indent:
                unquoted = stripped.strip("\"'`").strip()
                if (
                    unquoted
                    and unquoted.lower() not in {"null", "~", "none", "true", "false"}
                    and not _is_placeholder_value(unquoted)
                ):
                    if first_non_numeric_val_line is None:
                        first_non_numeric_val_line = lineno
                    if has_any_secret_name:
                        return lineno
                continue
            pending_value_indent = None
        if stripped.startswith("- "):
            has_any_secret_name = False
            has_numeric_secret_name = False
            first_non_numeric_val_line = None
            first_numeric_val_line = None
            # For "- name: ...", the mapping keys align after "- ".
            after_dash = raw.lstrip(" \t")[2:]
            mapping_indent = indent + 2 + (len(after_dash) - len(after_dash.lstrip(" \t")))
        elif ":" not in stripped or (mapping_indent is not None and indent < mapping_indent):
            has_any_secret_name = False
            has_numeric_secret_name = False
            first_non_numeric_val_line = None
            first_numeric_val_line = None
            mapping_indent = None
            if ":" not in stripped:
                continue
        kv = _split_yaml_kv_line(stripped)
        if kv is None:
            continue
        kv_key, kv_val = kv
        if kv_key in ("name", "key"):
            if mapping_indent is None:
                mapping_indent = indent
            raw_name = kv_val
            if raw_name and raw_name[0] not in "\"'`" and "#" in raw_name:
                raw_name = raw_name.split("#", 1)[0].strip(" \t")
            candidate_name = raw_name.strip("\"'")
            if _YAML_NAME_VALUE_TOKEN_RE.fullmatch(
                candidate_name
            ) is not None and is_secret_param_name(candidate_name):
                has_any_secret_name = True
                if not has_numeric_secret_name and number_name_is_secret(candidate_name):
                    has_numeric_secret_name = True
                if first_non_numeric_val_line is not None:
                    return first_non_numeric_val_line
                if has_numeric_secret_name and first_numeric_val_line is not None:
                    return first_numeric_val_line
            continue
        if kv_key == "value":
            if mapping_indent is None:
                mapping_indent = indent
            val = kv_val
            # Strip trailing inline YAML comment outside quotes.
            if val and val[0] not in "\"'`" and " #" in val:
                val = val.split(" #", 1)[0].strip()
            if not val or _YAML_BLOCK_SCALAR_INDICATOR_RE.fullmatch(val) is not None:
                pending_value_indent = indent
                continue
            unquoted = val.strip("\"'`").strip()
            if unquoted == _PLACEHOLDER_TOKEN or _is_placeholder_value(val):
                # Keep watching for indented YAML plain-scalar continuations after a
                # placeholder (e.g. ``value: <password>\n    realpass99``).
                pending_value_indent = indent
                continue
            if unquoted and unquoted.lower() not in {"null", "~", "none", "true", "false"}:
                is_numeric = val[0] not in "\"'`" and (
                    _YAML_NUMERIC_SCALAR_RE.fullmatch(val) is not None
                )
                if is_numeric:
                    if first_numeric_val_line is None:
                        first_numeric_val_line = lineno
                    if has_numeric_secret_name:
                        return lineno
                    # Watch for plain-scalar continuation lines that turn a number into text.
                    pending_value_indent = indent
                else:
                    if first_non_numeric_val_line is None:
                        first_non_numeric_val_line = lineno
                    if has_any_secret_name:
                        return lineno
    return None


def _mask_placeholders_for_non_yaml_scan(text: str) -> str:
    """Replace standalone placeholders for JSON/line redactors (never fed to PyYAML or XML)."""
    masked = _STANDALONE_PLACEHOLDER_RE.sub(_PLACEHOLDER_TOKEN, text)
    masked = masked.replace(f"`{_PLACEHOLDER_TOKEN}`", f'"{_PLACEHOLDER_TOKEN}"')
    # Iteratively collapse nested placeholder-only arrays/objects (up to AST depth)
    # because ``scrub_secret_fields_in_text`` redacts non-empty secret containers as a whole.
    for _ in range(_MAX_YAML_AST_DEPTH):
        collapsed = _PLACEHOLDER_ARRAY_RE.sub("null", masked)
        collapsed = _PLACEHOLDER_OBJECT_RE.sub("{}", collapsed)
        if collapsed == masked:
            break
        masked = collapsed
    return masked


def _mask_placeholders_for_xml_scan(text: str) -> str:
    """Replace non-tag placeholders for :func:`hide_secret_xml` without touching XML tags."""
    return _XML_STANDALONE_PLACEHOLDER_RE.sub(_PLACEHOLDER_TOKEN, text)


def _first_diff_line(original: str, scrubbed: str) -> int:
    diff_idx = next(
        (i for i, (a, b) in enumerate(zip(original, scrubbed, strict=False)) if a != b),
        min(len(original), len(scrubbed)),
    )
    return original.count("\n", 0, diff_idx) + 1


#: Inline backtick span holding only a placeholder (e.g. `` `password: <password>` ``).
_BACKTICK_PLACEHOLDER_SPAN_RE: Final[re.Pattern[str]] = re.compile(
    r"""`[A-Za-z0-9_.-]{1,64}[ \t]*[:=][ \t]*\[REDACTED:placeholder\]`"""
)


def _is_placeholder_only_flow_mapping(text: str, brace_start: int) -> bool:
    """Return True if a YAML/JSON flow mapping starting at *brace_start* holds no real secret."""
    import yaml

    if brace_start < 0 or brace_start >= len(text) or text[brace_start] != "{":
        return False
    limit = min(len(text), brace_start + 4096)
    depth = 0
    quote: str | None = None
    escaped = False
    brace_end = -1
    for i in range(brace_start, limit):
        ch = text[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                brace_end = i
                break
    if brace_end == -1:
        return False
    eol = text.find("\n", brace_end + 1)
    trailing = (text[brace_end + 1 :] if eol == -1 else text[brace_end + 1 : eol]).strip()
    if trailing and not trailing.startswith(("#", ",", "]", "}")):
        return False
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    try:
        node = yaml.compose(text[brace_start : brace_end + 1], Loader=loader)
    except (yaml.YAMLError, RecursionError, UnicodeError):
        return False
    if not isinstance(node, yaml.MappingNode):
        return False
    return _yaml_node_is_exempt(node, memo={}, budget=[_MAX_YAML_NODE_VISITS])


def _yaml_node_exempt_height(
    node: Any,
    *,
    depth: int,
    in_progress: set[int],
    memo: dict[int, int | None],
    budget: list[int],
) -> int | None:
    """Return max subtree height (>= 0) when *node* holds no real secret, else ``None``.

    Memoizes by ``id(node)`` so repeated YAML aliases (DAGs) run in O(V + E) time while
    enforcing cycle rejection, ``_MAX_YAML_AST_DEPTH``, and a hard node-visit budget.
    """
    import yaml

    node_id = id(node)
    if depth > _MAX_YAML_AST_DEPTH or node_id in in_progress:
        return None
    if node_id in memo:
        cached = memo[node_id]
        if cached is None or depth + cached > _MAX_YAML_AST_DEPTH:
            return None
        return cached
    budget[0] -= 1
    if budget[0] < 0:
        return None
    if isinstance(node, yaml.ScalarNode):
        if node.tag in _YAML_KEPT_TAGS:
            memo[node_id] = 0
            return 0
        val = node.value
        if isinstance(val, str) and (not val.strip() or _is_placeholder_value(val)):
            memo[node_id] = 0
            return 0
        memo[node_id] = None
        return None
    in_progress.add(node_id)
    try:
        max_child_height = -1
        if isinstance(node, yaml.SequenceNode):
            for item in node.value:
                ch = _yaml_node_exempt_height(
                    item,
                    depth=depth + 1,
                    in_progress=in_progress,
                    memo=memo,
                    budget=budget,
                )
                if ch is None:
                    memo[node_id] = None
                    return None
                if ch > max_child_height:
                    max_child_height = ch
        elif isinstance(node, yaml.MappingNode):
            for _key_node, val_node in node.value:
                # Reject implicit empty unquoted values (e.g. YAML flow sets like
                # ``{abc}``, ``{abc }``, or ``{"hunter2"}`` which PyYAML parses as
                # ``{key: null}`` with empty unstyled ScalarNode values). Explicit
                # ``null`` / ``~`` / ``""`` / ``''`` / ``<placeholder>`` stay allowed.
                if (
                    isinstance(val_node, yaml.ScalarNode)
                    and val_node.value == ""
                    and not val_node.style
                ):
                    memo[node_id] = None
                    return None
                ch = _yaml_node_exempt_height(
                    val_node,
                    depth=depth + 1,
                    in_progress=in_progress,
                    memo=memo,
                    budget=budget,
                )
                if ch is None:
                    memo[node_id] = None
                    return None
                if ch > max_child_height:
                    max_child_height = ch
        else:
            memo[node_id] = None
            return None
        height = max_child_height + 1 if max_child_height >= 0 else 0
        if depth + height > _MAX_YAML_AST_DEPTH:
            return None
        memo[node_id] = height
        return height
    finally:
        in_progress.discard(node_id)


def _yaml_node_is_exempt(
    node: Any,
    *,
    memo: dict[int, int | None],
    budget: list[int],
) -> bool:
    """Return True when a YAML value under a secret key holds no real secret."""
    return (
        _yaml_node_exempt_height(
            node,
            depth=0,
            in_progress=set(),
            memo=memo,
            budget=budget,
        )
        is not None
    )


def _is_yaml_merge_key(key_node: Any) -> bool:
    """Return True if *key_node* is an unquoted YAML ``<<`` merge key."""
    import yaml

    if not isinstance(key_node, yaml.ScalarNode):
        return False
    return key_node.tag == "tag:yaml.org,2002:merge" or (
        not key_node.style and key_node.value == "<<"
    )


def _yaml_effective_mapping_items(
    node: Any,
    *,
    depth: int,
    budget: list[int],
    active_merges: set[int],
    merge_memo: dict[int, tuple[dict[str, Any], list[tuple[str | None, Any, int]], list[Any], int]],
) -> tuple[dict[str, Any], list[tuple[str | None, Any, int]], list[Any], int, int | None]:
    """Return ``(entries, effective_items, extra_nodes, chain_depth, fail_line)``.

    Explicit keys win over merged keys, and earlier merged mappings in ``<<: [*a, *b]`` win
    over later ones. Duplicate keys inside the same mapping are all preserved so a later
    duplicate (which PyYAML resolves as effective) can never bypass secret detection.
    Memoizes by ``id(node)`` (including ``chain_depth``) and enforces depth, cycle, and
    visit-budget fail-closed guards regardless of anchor definition order.
    """
    import yaml

    node_id = id(node)
    node_line = getattr(getattr(node, "start_mark", None), "line", 0) + 1
    if depth > _MAX_YAML_AST_DEPTH or node_id in active_merges:
        return {}, [], [], 0, node_line
    if node_id in merge_memo:
        cached_entries, cached_items, cached_extra, cached_depth = merge_memo[node_id]
        if depth + cached_depth > _MAX_YAML_AST_DEPTH:
            return {}, [], [], cached_depth, node_line
        return cached_entries, cached_items, cached_extra, cached_depth, None
    budget[0] -= 1
    if budget[0] < 0:
        return {}, [], [], 0, node_line

    active_merges.add(node_id)
    try:
        entries: dict[str, Any] = {}
        effective_items: list[tuple[str | None, Any, int]] = []
        extra_nodes: list[Any] = []
        extra_seen: set[int] = set()
        explicit_keys: set[str] = set()
        merge_pairs: list[tuple[Any, int]] = []

        for key_node, val_node in node.value:
            key_line = getattr(getattr(key_node, "start_mark", None), "line", 0) + 1
            if _is_yaml_merge_key(key_node):
                merge_pairs.append((val_node, key_line))
                continue
            name = key_node.value if isinstance(key_node, yaml.ScalarNode) else None
            effective_items.append((name, val_node, key_line))
            if name is not None:
                explicit_keys.add(name)
                entries[name] = (
                    val_node.value if isinstance(val_node, yaml.ScalarNode) else val_node
                )

        max_chain_depth = 0
        for val_node, merge_line in merge_pairs:
            # Separate ``<<:`` keys in the same mapping follow PyYAML's later-key-wins
            # rule, so earlier-map shadowing applies only within one ``<<: [*a, *b]`` list.
            earlier_in_list: set[str] = set()
            merge_maps: list[Any] = []
            if isinstance(val_node, yaml.MappingNode):
                merge_maps = [val_node]
            elif isinstance(val_node, yaml.SequenceNode):
                for item in val_node.value:
                    budget[0] -= 1
                    if budget[0] < 0:
                        return {}, [], [], 0, merge_line
                    if isinstance(item, yaml.MappingNode):
                        merge_maps.append(item)
                    elif id(item) not in extra_seen:
                        extra_seen.add(id(item))
                        extra_nodes.append(item)
            elif id(val_node) not in extra_seen:
                budget[0] -= 1
                if budget[0] < 0:
                    return {}, [], [], 0, merge_line
                extra_seen.add(id(val_node))
                extra_nodes.append(val_node)
            for merged_map in merge_maps:
                _m_entries, m_items, m_extra, m_depth, fail_line = _yaml_effective_mapping_items(
                    merged_map,
                    depth=depth + 1,
                    budget=budget,
                    active_merges=active_merges,
                    merge_memo=merge_memo,
                )
                if fail_line is not None:
                    return {}, [], [], 0, merge_line
                if m_depth + 1 > max_chain_depth:
                    max_chain_depth = m_depth + 1
                if depth + max_chain_depth > _MAX_YAML_AST_DEPTH:
                    return {}, [], [], max_chain_depth, merge_line
                for ex in m_extra:
                    budget[0] -= 1
                    if budget[0] < 0:
                        return {}, [], [], 0, merge_line
                    if id(ex) not in extra_seen:
                        extra_seen.add(id(ex))
                        extra_nodes.append(ex)
                this_map_keys: set[str] = set()
                for mk, mv, _mline in m_items:
                    budget[0] -= 1
                    if budget[0] < 0:
                        return {}, [], [], 0, merge_line
                    if mk is None:
                        effective_items.append((None, mv, merge_line))
                    elif mk not in explicit_keys and mk not in earlier_in_list:
                        this_map_keys.add(mk)
                        entries[mk] = mv.value if isinstance(mv, yaml.ScalarNode) else mv
                        effective_items.append((mk, mv, merge_line))
                earlier_in_list.update(this_map_keys)

        merge_memo[node_id] = (entries, effective_items, extra_nodes, max_chain_depth)
        return entries, effective_items, extra_nodes, max_chain_depth, None
    finally:
        active_merges.discard(node_id)


def _mapping_is_secret_pair(entries: Mapping[str, Any], *, in_snmp: bool) -> bool:
    """Return True if *entries* is a secret ``name``/``key`` + ``value`` pair."""
    if is_secret_name_value_pair(entries):
        return True
    if "value" not in entries:
        return False
    for label_key in ("name", "key"):
        raw = entries.get(label_key)
        if not isinstance(raw, str):
            continue
        if is_secret_param_name(raw):
            return True
        if raw.lower() == "community" and is_snmp_community_key(entries, raw, in_snmp=in_snmp):
            return True
    return False


def _find_secret_in_yaml_node(
    node: Any,
    *,
    source_block: str,
    source_block_stripped: str,
    in_snmp: bool,
    ast_depth: int,
    text_depth: int,
    seen: set[tuple[int, bool]],
    exempt_memo: dict[int, int | None],
    merge_memo: dict[int, tuple[dict[str, Any], list[tuple[str | None, Any, int]], list[Any], int]],
    budget: list[int],
) -> int | None:
    """Walk a raw PyYAML AST node and return the 1-based line of any unexempt secret."""
    import yaml

    line = getattr(getattr(node, "start_mark", None), "line", 0) + 1
    if ast_depth > _MAX_YAML_AST_DEPTH:
        return line
    visit_key = (id(node), in_snmp)
    if visit_key in seen:
        return None
    seen.add(visit_key)
    budget[0] -= 1
    if budget[0] < 0:
        return line

    if isinstance(node, yaml.MappingNode):
        entries, effective_items, extra_nodes, _chain_depth, fail_line = (
            _yaml_effective_mapping_items(
                node,
                depth=0,
                budget=budget,
                active_merges=set(),
                merge_memo=merge_memo,
            )
        )
        if fail_line is not None:
            return fail_line
        pair = _mapping_is_secret_pair(entries, in_snmp=in_snmp)
        community: bool | None = None
        for name, val_node, key_line in effective_items:
            is_community = False
            if name is not None and name.lower() == "community":
                if community is None:
                    community = is_snmp_community_key(entries, name, in_snmp=in_snmp)
                is_community = community
            if name is not None and (
                is_secret_param_name(name) or is_community or (pair and name == "value")
            ):
                # Allow ordinary numeric settings (e.g. ``password_max_age_days: 90`` or
                # ``{name: password_max_age_days, value: 90}``) matching ``number_name_is_secret``.
                if (
                    isinstance(val_node, yaml.ScalarNode)
                    and val_node.tag in _YAML_NUMERIC_TAGS
                    and not is_community
                ):
                    if pair and name == "value":
                        pair_labels = [
                            entries[k] for k in ("name", "key") if isinstance(entries.get(k), str)
                        ]
                        if pair_labels and all(
                            not number_name_is_secret(lbl)
                            and not (
                                lbl.lower() == "community"
                                and is_snmp_community_key(entries, lbl, in_snmp=in_snmp)
                            )
                            for lbl in pair_labels
                        ):
                            continue
                    elif not number_name_is_secret(name):
                        continue
                if not _yaml_node_is_exempt(val_node, memo=exempt_memo, budget=budget):
                    return key_line
            else:
                child_snmp = in_snmp or (name is not None and has_snmp_word(name))
                hit = _find_secret_in_yaml_node(
                    val_node,
                    source_block=source_block,
                    source_block_stripped=source_block_stripped,
                    in_snmp=child_snmp,
                    ast_depth=ast_depth + 1,
                    text_depth=text_depth,
                    seen=seen,
                    exempt_memo=exempt_memo,
                    merge_memo=merge_memo,
                    budget=budget,
                )
                if hit is not None:
                    return hit
        for extra in extra_nodes:
            hit = _find_secret_in_yaml_node(
                extra,
                source_block=source_block,
                source_block_stripped=source_block_stripped,
                in_snmp=in_snmp,
                ast_depth=ast_depth + 1,
                text_depth=text_depth,
                seen=seen,
                exempt_memo=exempt_memo,
                merge_memo=merge_memo,
                budget=budget,
            )
            if hit is not None:
                return hit
        return None

    if isinstance(node, yaml.SequenceNode):
        for item in node.value:
            hit = _find_secret_in_yaml_node(
                item,
                source_block=source_block,
                source_block_stripped=source_block_stripped,
                in_snmp=in_snmp,
                ast_depth=ast_depth + 1,
                text_depth=text_depth,
                seen=seen,
                exempt_memo=exempt_memo,
                merge_memo=merge_memo,
                budget=budget,
            )
            if hit is not None:
                return hit
        return None

    if (
        isinstance(node, yaml.ScalarNode)
        and node.tag == "tag:yaml.org,2002:str"
        and isinstance(node.value, str)
        and (
            len(node.value) < len(source_block_stripped)
            or node.value.strip() != source_block_stripped
        )
    ):
        start_idx = getattr(getattr(node, "start_mark", None), "index", None)
        end_idx = getattr(getattr(node, "end_mark", None), "index", None)
        raw_slice = (
            source_block[start_idx:end_idx]
            if isinstance(start_idx, int)
            and isinstance(end_idx, int)
            and 0 <= start_idx <= end_idx <= len(source_block)
            else None
        )
        decoded_differs = raw_slice is None or node.value not in raw_slice
        if decoded_differs and _find_secret_patterns_in_text(node.value) is not None:
            return line
        if (
            _MAY_HOLD_SECRET_NAME.search(node.value)
            or "&#" in node.value
            or _HAS_TEXT_ESCAPE_RE.search(node.value)
        ):
            if text_depth >= _MAX_EMBEDDED_TEXT_DEPTH:
                return line
            if not decoded_differs and _find_secret_patterns_in_text(node.value) is not None:
                return line
            inner_masked = _mask_placeholders_for_non_yaml_scan(node.value)
            if scrub_secret_fields_in_text(inner_masked) != inner_masked:
                return line
            inner_xml = _mask_placeholders_for_xml_scan(node.value)
            if hide_secret_xml(inner_xml) != inner_xml:
                return line
            if _scan_yaml_block(node.value, text_depth=text_depth + 1) is not None:
                return line
    return None


def _scan_non_yaml_lines(block: str) -> int | None:
    """Line-level and YAML name/value fallback for non-YAML or prose blocks."""
    masked = _mask_placeholders_for_non_yaml_scan(block)
    cleaned = _BACKTICK_PLACEHOLDER_SPAN_RE.sub("", masked)
    line_scrubbed = hide_secret_lines(cleaned, comments_only=False)
    if line_scrubbed != cleaned:
        return _first_diff_line(cleaned, line_scrubbed)
    return _find_yaml_name_value_pair_line(cleaned)


def _is_prose_sentence_mapping(doc: Any) -> bool:
    """Return True when PyYAML parsed an English prose sentence as a 1-key mapping.

    For example, ``Set `password: <password>` in config.yaml.`` or
    ``The line password: <from-openbao> is fine.`` parse as a single-entry
    mapping whose unquoted key contains whitespace. Real YAML config keys are
    single tokens (or quoted when they contain spaces).
    """
    import yaml

    if not isinstance(doc, yaml.MappingNode) or len(doc.value) != 1:
        return False
    key_node, val_node = doc.value[0]
    if not isinstance(key_node, yaml.ScalarNode) or not isinstance(val_node, yaml.ScalarNode):
        return False
    return not key_node.style and isinstance(key_node.value, str) and (" " in key_node.value)


def _scan_yaml_block(block: str, *, text_depth: int = 0) -> int | None:
    """Return 1-based line of a structured YAML or line-level secret inside *block*, or ``None``.

    Parses raw unmutated YAML directly so placeholders never break YAML syntax and
    mixed scalar values (e.g. ``community: <community> realpass99``) are evaluated
    as a single YAML scalar node. Fails closed on ``RecursionError`` / ``UnicodeError``.
    """
    import yaml

    if ":" not in block or not (
        _MAY_HOLD_SECRET_NAME.search(block) or _HAS_TEXT_ESCAPE_RE.search(block)
    ):
        return None
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    try:
        docs = list(yaml.compose_all(block, Loader=loader))
    except (RecursionError, UnicodeError):
        return 1
    except yaml.YAMLError:
        return _scan_non_yaml_lines(block)
    structured_docs = [
        doc
        for doc in docs
        if isinstance(doc, (yaml.MappingNode, yaml.SequenceNode))
        and not _is_prose_sentence_mapping(doc)
    ]
    if not structured_docs:
        return _scan_non_yaml_lines(block)
    seen: set[tuple[int, bool]] = set()
    exempt_memo: dict[int, int | None] = {}
    merge_memo: dict[
        int, tuple[dict[str, Any], list[tuple[str | None, Any, int]], list[Any], int]
    ] = {}
    budget = [_MAX_YAML_NODE_VISITS]
    block_stripped = block.strip()
    for doc in structured_docs:
        try:
            hit = _find_secret_in_yaml_node(
                doc,
                source_block=block,
                source_block_stripped=block_stripped,
                in_snmp=False,
                ast_depth=0,
                text_depth=text_depth,
                seen=seen,
                exempt_memo=exempt_memo,
                merge_memo=merge_memo,
                budget=budget,
            )
        except RecursionError:
            return 1
        if hit is not None:
            return hit
    # Still scan YAML comment lines (``# password: ...``) inside valid YAML blocks.
    if "#" in block:
        masked = _mask_placeholders_for_non_yaml_scan(block)
        comment_scrubbed = hide_secret_lines(masked, comments_only=True)
        if comment_scrubbed != masked:
            return _first_diff_line(masked, comment_scrubbed)
    return None


def _find_secret_in_structured_text(text: str) -> str | None:
    """Detect structured JSON/YAML/XML secret fields via shared redaction helpers.

    Catches shapes missed by simple flat-pair regexes, including name/value pair
    objects (``{"name": "password", "value": "..."}``), secret-keyed arrays
    (``{"password": ["..."]}``), nested YAML SNMP blocks
    (``snmp:\\n  community: ...``), and XML secret elements/attributes, while
    keeping standalone placeholders exempt.
    """
    if not (_MAY_HOLD_SECRET_NAME.search(text) or "&#" in text or _HAS_TEXT_ESCAPE_RE.search(text)):
        return None
    placeholder_safe = _mask_placeholders_for_non_yaml_scan(text)

    # 1. Quoted JSON / Python pairs, name/value pairs, and secret-keyed arrays/objects.
    json_scrubbed = scrub_secret_fields_in_text(placeholder_safe)
    if json_scrubbed != placeholder_safe:
        return f"secret_param_name on line {_first_diff_line(placeholder_safe, json_scrubbed)}"

    # 2. Whole-text raw YAML document (no pre-parse placeholder mutation).
    yaml_line = _scan_yaml_block(text)
    if yaml_line is not None:
        return f"secret_param_name on line {yaml_line}"

    # 3. Fenced, indented, blockquoted, and paragraph-level YAML blocks from raw text
    #    (blockquote prefixes and fences stripped before YAML parsing).
    for start_line, block in (
        *_iter_fenced_blocks(text),
        *_iter_indented_and_quoted_blocks(text),
        *_iter_paragraph_blocks(text),
    ):
        block_line = _scan_yaml_block(block)
        if block_line is not None:
            return f"secret_param_name on line {start_line + block_line - 1}"

    # 4. XML secret elements / attributes (preserve ``<tag>`` markup; never mask angle tags).
    xml_safe = _mask_placeholders_for_xml_scan(text)
    xml_scrubbed = hide_secret_xml(xml_safe)
    if xml_scrubbed != xml_safe:
        return f"secret_param_name on line {_first_diff_line(xml_safe, xml_scrubbed)}"

    return None


def find_secret(text: str) -> str | None:
    """Return where *text* holds what looks like a secret, or ``None``.

    The answer names the pattern and the line, for example
    ``"api_key on line 12"``. It never holds the secret itself.
    """
    return _find_secret_in_text(text)


def find_secret_in_identifier(text: str) -> str | None:
    """Scan a slug, filename, or path, also splitting underscore-joined vendor token prefixes."""
    hit = _find_secret_in_text(text)
    if hit is not None:
        return hit
    if _EMBEDDED_TOKEN_RE.search(text) is not None:
        return "embedded_token on line 1"
    normalized = _UNDERSCORE_TOKEN_PREFIX_RE.sub(" ", text).strip("_")
    if normalized != text:
        return _find_secret_in_text(normalized)
    return None


def _matches_placeholder_value(raw: str) -> bool:
    """Return True when *raw* is one placeholder token (with optional quotes/punctuation)."""
    s = raw.strip()
    if not s:
        return False
    s = s.rstrip(".,;:!?)")
    for _ in range(4):
        if not s:
            return False
        candidate = s
        if candidate[0] in "`'\"":
            candidate = candidate[1:]
        if candidate and candidate[-1] in "`'\"":
            candidate = candidate[:-1]
        if _INNER_PLACEHOLDER_RE.fullmatch(candidate) is not None:
            return True
        if s[-1] in "]}.,;:!?)":
            s = s[:-1]
        else:
            return False
    return False


def _is_placeholder(name: str, found: str) -> bool:
    """Return whether the value in *found* is one placeholder and nothing more.

    A regex reports the label and the value, as in ``password: "<password>"``
    or ``Authorization: Bearer <token>``. Its entry in :data:`_LABEL_PREFIX`
    takes the label off, and nothing else: in ``password: made-up:${TOKEN}``
    the value is ``made-up:${TOKEN}``, not ``${TOKEN}``. A pattern without
    an entry (a JWT, a password hash, a :class:`SecretFinder`) reports
    only the value. Either way the whole value must be one placeholder:
    ``password=Q7<k9Tz2LmN>p4`` and ``password=${PREFIX}made-up-value``
    keep text of their own next to the placeholder, so they stay secrets.
    """
    prefix = _LABEL_PREFIX.get(name)
    if prefix is not None:
        label = prefix.match(found)
        if label is None:
            return False
        found = found[label.end() :]
    return _matches_placeholder_value(found.rstrip(" \t"))


class KbSecretDetectedError(ValueError):
    """A knowledge entry holds text matching the shared secret-shape scanner.

    Carries only the field name, pattern kind, and line location — never the
    secret value itself. Subclasses :class:`ValueError` so callers treating
    validation errors uniformly can catch it cleanly.
    """

    def __init__(self, *, field: str, location: str) -> None:
        self.field = field
        self.location = location
        self.secret_kind = location.split(" ", 1)[0]
        super().__init__(
            f"Knowledge entry refused: {field} looks like a secret ({location}). "
            "Remove the secret or replace it with a placeholder such as <password>."
        )


_SAFE_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")


def _is_placeholder_value(value: str) -> bool:
    """Return True when *value* is purely a placeholder such as ``<password>``."""
    return _matches_placeholder_value(value)


def _is_allowed_secret_field_value(
    value: Any, *, key_name: str, field_path: str, depth: int
) -> bool:
    """Return True only when *value* under a secret-named key holds no secret data.

    Allows ``None``, booleans, blank strings, supported placeholders, non-secret
    numeric settings (where :func:`number_name_is_secret` is False), and
    containers whose elements are all allowed. Rejects numeric secrets (e.g.
    ``{"password": 123456}``) and lists/mappings containing non-placeholder
    values (e.g. ``{"password": ["secret-value"]}``).
    """
    if depth > 16:
        raise KbSecretDetectedError(field=field_path, location="nesting_depth_exceeded")
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, str):
        return not value.strip() or _is_placeholder_value(value)
    if isinstance(value, (int, float)):
        return not number_name_is_secret(key_name)
    if isinstance(value, (list, tuple)):
        return all(
            _is_allowed_secret_field_value(
                item, key_name=key_name, field_path=f"{field_path}[{i}]", depth=depth + 1
            )
            for i, item in enumerate(value)
        )
    if isinstance(value, Mapping):
        return all(
            _is_allowed_secret_field_value(
                mv, key_name=key_name, field_path=f"{field_path}.<key {i}>", depth=depth + 1
            )
            for i, mv in enumerate(value.values())
        )
    return False


def _scan_metadata_value(
    value: Any, *, field_path: str, depth: int = 0, in_snmp: bool = False
) -> None:
    """Recursively scan every string key and string value inside *value*."""
    if depth > 16:
        raise KbSecretDetectedError(field=field_path, location="nesting_depth_exceeded")
    if isinstance(value, str):
        hit = find_secret(value)
        if hit is not None:
            raise KbSecretDetectedError(field=field_path, location=hit)
        return
    if isinstance(value, Mapping):
        if _mapping_is_secret_pair(value, in_snmp=in_snmp):
            pair_val = value.get("value")
            pair_labels: list[tuple[str, bool]] = []
            for label_key in ("name", "key"):
                raw_label = value.get(label_key)
                if not isinstance(raw_label, str):
                    continue
                is_comm = raw_label.lower() == "community" and is_snmp_community_key(
                    value, raw_label, in_snmp=in_snmp
                )
                if is_secret_param_name(raw_label) or is_comm:
                    pair_labels.append((raw_label, is_comm))
            if not pair_labels:
                pair_labels = [(str(value.get("name", "")), False)]
            for pair_name, is_comm in pair_labels:
                if (
                    is_comm
                    and isinstance(pair_val, (int, float))
                    and not isinstance(pair_val, bool)
                ) or (
                    not _is_allowed_secret_field_value(
                        pair_val,
                        key_name=pair_name,
                        field_path=f"{field_path}.value",
                        depth=depth + 1,
                    )
                ):
                    raise KbSecretDetectedError(
                        field=f"{field_path}.value",
                        location="secret_param_name",
                    )
        for idx, (k, v) in enumerate(value.items()):
            if isinstance(k, str):
                key_hit = find_secret_in_identifier(k)
                if key_hit is not None:
                    raise KbSecretDetectedError(
                        field=f"{field_path}.<key {idx}>",
                        location=key_hit,
                    )
                safe_key = k if _SAFE_KEY_RE.fullmatch(k) else f"<key {idx}>"
                is_secret_key = is_secret_param_name(k) or is_snmp_community_key(
                    value, k, in_snmp=in_snmp
                )
                if is_secret_key and not _is_allowed_secret_field_value(
                    v,
                    key_name=k,
                    field_path=f"{field_path}.{safe_key}",
                    depth=depth + 1,
                ):
                    raise KbSecretDetectedError(
                        field=f"{field_path}.{safe_key}",
                        location="secret_param_name",
                    )
                child_in_snmp = in_snmp or has_snmp_word(k)
                if k in ("source_filename", "relative_path", "filename") and isinstance(v, str):
                    id_hit = find_secret_in_identifier(v)
                    if id_hit is not None:
                        raise KbSecretDetectedError(
                            field=f"{field_path}.{safe_key}",
                            location=id_hit,
                        )
            else:
                safe_key = f"<key {idx}>"
                child_in_snmp = in_snmp
            _scan_metadata_value(
                v,
                field_path=f"{field_path}.{safe_key}",
                depth=depth + 1,
                in_snmp=child_in_snmp,
            )
        return
    if isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _scan_metadata_value(
                item,
                field_path=f"{field_path}[{idx}]",
                depth=depth + 1,
                in_snmp=in_snmp,
            )


def check_entry_for_secrets(
    *,
    slug: str,
    body: str,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    """Raise :class:`KbSecretDetectedError` if *slug*, *body*, or *metadata* holds a secret.

    Uses the single shared secret-shape scanner (:func:`find_secret`). Never
    includes any part of the matched secret in the raised error.
    """
    slug_hit = find_secret_in_identifier(slug)
    if slug_hit is not None:
        raise KbSecretDetectedError(field="slug", location=slug_hit)
    body_hit = find_secret(body)
    if body_hit is not None:
        raise KbSecretDetectedError(field="body", location=body_hit)
    if metadata is not None:
        _scan_metadata_value(metadata, field_path="metadata")


def safe_kb_refusal_label(text: str, *, force_redact: bool = False) -> str:
    """Return a secret-free, PostgreSQL-safe label (slug/filename/path) for refusal outputs."""
    if force_redact or find_secret_in_identifier(text) is not None:
        return "[REDACTED:secret_detected]"
    cleaned = text.replace("\x00", "")
    return cleaned[:256]


def _safe_audit_slug(slug: str, error: KbSecretDetectedError) -> str:
    """Return a secret-free, PostgreSQL-safe slug string for refusal audit rows."""
    return safe_kb_refusal_label(slug, force_redact=error.field == "slug")


async def audit_kb_secret_refusal(
    *,
    tenant_id: uuid.UUID,
    actor_sub: str | None,
    op_id: str,
    slug: str,
    error: KbSecretDetectedError,
    surface: str,
    method: str = "POST",
) -> uuid.UUID:
    """Commit one synchronous ``policy_decision`` audit row for a secret-refused KB write.

    Never stores the entry body, metadata values, or any matched secret text.
    Explicitly binds ``agent_session_id`` so session replay captures refusals
    under both ``AUDIT_WRAPPER_ROWS_RETIRED=false`` and ``true``.
    """
    audit_id = uuid.uuid4()
    safe_slug = _safe_audit_slug(slug, error)
    session_id = resolve_audit_session_id()
    payload: dict[str, Any] = {
        "op_id": op_id,
        "op_class": "write",
        "result_status": "denied",
        "reason": "secret_detected",
        "surface": surface,
        "field": error.field,
        "secret_kind": error.secret_kind,
        "slug": safe_slug,
    }
    if session_id is not None:
        payload["agent_session_id"] = str(session_id)
    async with get_sessionmaker()() as session:
        row = AuditLog(
            id=audit_id,
            occurred_at=datetime.now(UTC),
            operator_sub=(actor_sub or "unknown").replace("\x00", "")[:256],
            tenant_id=tenant_id,
            agent_session_id=session_id,
            event_class=AuditEventClass.POLICY_DECISION,
            audit_query=False,
            method=method,
            path=op_id,
            status_code=422,
            policy_decision="deny",
            policy_rule="secret_check:kb",
            duration_ms=Decimal("0.0"),
            payload=payload,
        )
        session.add(row)
        await session.commit()
    structlog.get_logger(__name__).warning(
        "kb_write_secret_refused",
        op_id=op_id,
        surface=surface,
        field=error.field,
        secret_kind=error.secret_kind,
        slug=safe_slug,
        tenant_id=str(tenant_id),
        audit_id=str(audit_id),
    )
    return audit_id


async def audit_kb_write_execution(
    *,
    tenant_id: uuid.UUID,
    actor_sub: str | None,
    op_id: str,
    slug: str,
    surface: str,
    created: bool,
    method: str = "POST",
) -> uuid.UUID:
    """Commit one synchronous ``action_execution`` audit row for a committed batch KB write.

    Ensures clean files in a mixed batch (where another file in the same request
    was refused for a secret) still have a durable execution audit row even when
    ``AUDIT_WRAPPER_ROWS_RETIRED=true`` suppresses the HTTP wrapper row.
    """
    audit_id = uuid.uuid4()
    safe_slug = slug.replace("\x00", "")[:256]
    session_id = resolve_audit_session_id()
    payload: dict[str, Any] = {
        "op_id": op_id,
        "op_class": "write",
        "result_status": "ok",
        "surface": surface,
        "slug": safe_slug,
        "created": created,
    }
    if session_id is not None:
        payload["agent_session_id"] = str(session_id)
    async with get_sessionmaker()() as session:
        row = AuditLog(
            id=audit_id,
            occurred_at=datetime.now(UTC),
            operator_sub=(actor_sub or "unknown").replace("\x00", "")[:256],
            tenant_id=tenant_id,
            agent_session_id=session_id,
            event_class=AuditEventClass.OPERATION_EXECUTION,
            audit_query=False,
            method=method,
            path=op_id,
            status_code=200,
            duration_ms=Decimal("0.0"),
            payload=payload,
        )
        session.add(row)
        await session.commit()
    return audit_id
