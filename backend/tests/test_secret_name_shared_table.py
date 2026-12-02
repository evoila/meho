# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The upload check and the laptop check read secret names from one table.

``meho sessions push`` checks a session file on the laptop, in Go, before it
sends it, and the server checks the upload again. Both decide whether a JSON
key names a secret. The names, with the answer, are in one table:
``cli/internal/cmd/sessions/testdata/secret_names.json``. These tests run
every name of the table through the server's rule
(:func:`~meho_backplane.session_store.secret_check.is_secret_key_name`) and
through the upload check. The Go tests (``secretname_test.go``) run the same
names through the laptop check.

The table must hold every name of the name tests of the server
(``test_secret_name_new_fields.py``) and a name with each word of the
server's word lists. So a name or a word added to the server's tests or
rule needs a row in the table, and then the Go tests check it too.
"""

from __future__ import annotations

import json
from pathlib import Path

from meho_backplane.broadcast import events
from meho_backplane.session_store.secret_check import check_part, is_secret_key_name
from tests.test_secret_name_new_fields import _ALL_PLAIN, _ALL_SECRET

_TABLE_FILE = (
    Path(__file__).resolve().parents[2] / "cli/internal/cmd/sessions/testdata/secret_names.json"
)
_TABLE: dict[str, list[str]] = json.loads(_TABLE_FILE.read_text(encoding="utf-8"))
_SECRET: list[str] = _TABLE["secret"]
_PLAIN: list[str] = _TABLE["plain"]
_ANSWERS: dict[str, bool] = dict.fromkeys(_SECRET, True) | dict.fromkeys(_PLAIN, False)


def test_the_table_lists_each_name_once() -> None:
    names = _SECRET + _PLAIN
    assert len(names) == len(set(names))
    assert all(name and name.strip() == name for name in names)
    assert len(names) >= 200


def test_the_server_rule_gives_the_answer_of_the_table() -> None:
    wrong = [name for name, secret in _ANSWERS.items() if is_secret_key_name(name) != secret]
    assert wrong == []


def test_the_upload_check_holds_back_a_value_under_a_secret_name_only() -> None:
    wrong = []
    for name, secret in _ANSWERS.items():
        part = check_part(json.dumps({name: "madeup1"}).encode() + b"\n")
        if part.unclear != secret:
            wrong.append(name)
    assert wrong == []


def test_every_name_of_the_server_name_tests_is_in_the_table() -> None:
    missing = [name for name in _ALL_SECRET if _ANSWERS.get(name) is not True]
    missing += [name for name in _ALL_PLAIN if _ANSWERS.get(name) is not False]
    assert missing == []


def _words_of_the_rule() -> set[str]:
    words: set[str] = set()
    for word_set in (
        events._SECRET_NAME_TOKENS_ANYWHERE,
        events._SECRET_NAME_TOKENS_FINAL,
        events._SECRET_WORD_ENDINGS,
        events._PLAIN_WORD_ENDINGS,
        events._SECRET_WHOLE_NAMES,
        events._CERTIFICATE_PIN_WORDS,
        events._PUBLIC_KEY_WORDS,
        events._PLAIN_KEY_NAMES,
        events._COPY_WORDS,
    ):
        words |= set(word_set)
    for pairs in (
        events._SECRET_NAME_TOKEN_PAIRS,
        events._SECRET_NAME_FINAL_TOKEN_PAIRS,
        events._SECRET_KEY_FINAL_TOKEN_PAIRS,
    ):
        words |= {f"{first}_{second}" for first, second in pairs}
    return words


def test_every_word_of_the_server_rule_is_in_a_name_of_the_table() -> None:
    names = [f"_{name.lower()}_" for name in _ANSWERS]
    missing = sorted(
        word for word in _words_of_the_rule() if not any(f"_{word}_" in name for name in names)
    )
    assert missing == []
