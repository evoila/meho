# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Direct parity guard between the Go CLI and Python server secret-name word lists.

``cli/internal/cmd/sessions/secretname.go`` mirrors the word and pair lists in
``backend/src/meho_backplane/broadcast/events.py`` so ``meho sessions push`` on
the laptop agrees with the server's upload check. This test parses the Go lists
directly and fails if a word or pair is added or removed on only one side.
"""

from __future__ import annotations

import re
from pathlib import Path

from meho_backplane.broadcast import events as py_events

_GO_FILE = Path(__file__).resolve().parents[2] / "cli/internal/cmd/sessions/secretname.go"
_QUOTED_RE = re.compile(r'"([^"]+)"')
_PAIR_RE = re.compile(r'(?:\[2\]string)?\{\s*"([^"]+)"\s*,\s*"([^"]+)"\s*\}')


def _extract_block(source: str, var_name: str) -> str:
    """Return the RHS expression assigned to *var_name* inside ``secretname.go``."""
    match = re.search(rf"\b{re.escape(var_name)}\s*=\s*", source)
    assert match is not None, f"{var_name} not found in {_GO_FILE}"
    start = match.end()
    depth = 0
    end = start
    while end < len(source):
        ch = source[end]
        if ch in "({":
            depth += 1
        elif ch in ")}":
            depth -= 1
            if depth == 0:
                return source[start : end + 1]
        elif ch == "\n" and depth == 0:
            break
        end += 1
    return source[start:end]


def _go_words(source: str, var_name: str) -> frozenset[str]:
    return frozenset(_QUOTED_RE.findall(_extract_block(source, var_name)))


def _go_pairs(source: str, var_name: str) -> frozenset[tuple[str, str]]:
    return frozenset((a, b) for a, b in _PAIR_RE.findall(_extract_block(source, var_name)))


def _go_snmp_pairs(source: str) -> frozenset[tuple[str, str]]:
    match = re.search(r"func snmpCommunityPairs\(\).*?^\}", source, re.M | re.S)
    assert match is not None, "snmpCommunityPairs not found"
    body = match.group(0)
    slices = re.findall(r"\[\]string\{([^}]+)\}", body)
    assert len(slices) == 2
    accesses = _QUOTED_RE.findall(slices[0])
    words = _QUOTED_RE.findall(slices[1])
    return frozenset((a, w) for a in accesses for w in words)


def test_go_and_python_secret_name_word_lists_match_exactly() -> None:
    """Every secret-name word and pair list in Go matches broadcast/events.py."""
    source = _GO_FILE.read_text(encoding="utf-8")

    assert _go_words(source, "nameWordsAnywhere") == py_events._SECRET_NAME_TOKENS_ANYWHERE
    assert _go_words(source, "nameWordsFinal") == py_events._SECRET_NAME_TOKENS_FINAL
    assert _go_words(source, "nameWordEndings") == frozenset(py_events._SECRET_WORD_ENDINGS)
    assert _go_words(source, "plainNameWordEndings") == frozenset(py_events._PLAIN_WORD_ENDINGS)
    assert _go_words(source, "nameWhole") == py_events._SECRET_WHOLE_NAMES
    assert _go_words(source, "nameJoinedEndings") == frozenset(py_events._SECRET_JOINED_ENDINGS)
    assert _go_words(source, "certificatePinWords") == py_events._CERTIFICATE_PIN_WORDS
    assert _go_words(source, "publicKeyWords") == py_events._PUBLIC_KEY_WORDS
    assert _go_words(source, "plainKeyNames") == py_events._PLAIN_KEY_NAMES
    assert _go_words(source, "copyWords") == py_events._COPY_WORDS

    assert _go_pairs(source, "namePairs") == py_events._SECRET_NAME_TOKEN_PAIRS
    assert _go_pairs(source, "nameFinalPairs") == py_events._SECRET_NAME_FINAL_TOKEN_PAIRS
    assert _go_snmp_pairs(source) == py_events._SNMP_COMMUNITY_PAIRS
    assert (
        _go_pairs(source, "nameKeyFinalPairs") | _go_snmp_pairs(source)
        == py_events._SECRET_KEY_FINAL_TOKEN_PAIRS
    )


def test_mutated_go_word_list_is_detected() -> None:
    """Removing one word from a Go list causes parity comparison to fail."""
    source = _GO_FILE.read_text(encoding="utf-8")
    mutated = source.replace('"kubeconfig"', '"other_word"', 1)
    assert _go_words(mutated, "nameWordsAnywhere") != py_events._SECRET_NAME_TOKENS_ANYWHERE
