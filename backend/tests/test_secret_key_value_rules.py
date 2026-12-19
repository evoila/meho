# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The rules that hide a secret-named ``key=value`` and a YAML value with spaces.

* The text step (:func:`hide_secret_text`) reads ``key=value`` lines too
  (meho-internal#3178).
* The ``api_key`` rule takes the rest of the line when its label is the key
  of the line, so no word of a value with a space stays (meho-internal#3196).
* The error path hides a secret-named ``key=value`` inside a sentence
  (meho-internal#3188), and leaves web addresses, plain sentences and a name
  with no value as they are.
"""

from __future__ import annotations

import json
import time
from typing import Any, Final

import pytest

from meho_backplane.operations._secret_values import hide_secret_values
from meho_backplane.operations._vendor_text import redact_error_payload
from meho_backplane.redaction.engine import redact
from meho_backplane.redaction.key_value_secrets import (
    hide_secret_key_value_leaves,
    hide_secret_key_values,
)
from meho_backplane.redaction.patterns import get_pattern, secret_spans
from meho_backplane.redaction.resolver import get_default_policy
from meho_backplane.redaction.secret_text import hide_secret_text

#: Made-up secret words. None of them can stand in an id or a hash.
_SECRET: Final = "made" + "UpWombatSecret"
_FIRST, _SECOND, _THIRD = "longish" + "value123", "Kestrel" + "Wing", "Tail" + "Wind"
_WORDS: Final = (_SECRET, _FIRST, _SECOND, _THIRD)
_SPACED: Final = f"{_FIRST} {_SECOND} {_THIRD}"
_MARK: Final = "[REDACTED:param_name]"


def _shown(blob: Any) -> list[str]:
    text = blob if isinstance(blob, str) else json.dumps(blob)
    return [word for word in _WORDS if word in text]


def _answer(text: str) -> Any:
    """The caller's view of a read that returns *text*: value-shape rules, then the default view."""
    raw = {"text": text}
    redacted = redact(raw, get_default_policy()).redacted
    return hide_secret_values("sample.file.read", redacted, raw=raw)["text"]


# -- The text step reads key=value lines (meho-internal#3178) ---------------

_LINES: Final = {
    "dbPassword=": (f"dbPassword={_SECRET}\nhost=db", f"dbPassword={_MARK}\nhost=db"),
    "short password=": ("password=abc", f"password={_MARK}"),
    "spaces around =": (
        f"aws_secret_access_key = {_SECRET}\nregion = eu-1",
        f"aws_secret_access_key = {_MARK}\nregion = eu-1",
    ),
    "jwtSecret=": (f"jwtSecret={_SECRET}", f"jwtSecret={_MARK}"),
    "encryptionKey=": (f"encryptionKey={_SECRET}", f"encryptionKey={_MARK}"),
    "value holds =": (f"dbPassword=a=b{_SECRET}==", f"dbPassword={_MARK}"),
}


@pytest.mark.parametrize("form", list(_LINES))
def test_the_text_step_hides_a_secret_named_key_value_line(form: str) -> None:
    text, expected = _LINES[form]

    assert hide_secret_text(text) == expected


@pytest.mark.parametrize("form", list(_LINES))
def test_the_answer_of_a_key_value_line_holds_no_secret(form: str) -> None:
    assert _shown(_answer(_LINES[form][0])) == []


@pytest.mark.parametrize(
    "text",
    [
        "host=db-1\nport = 5432\n",
        "note: a = b, x == y",
        "GET /login?user=bob 200",
        "",
        "password=",
        "password=true\ntoken = null",
    ],
    ids=["plain-keys", "sentence", "log-line", "empty", "no-value", "kept-words"],
)
def test_a_text_with_no_secret_value_stays_as_it_is(text: str) -> None:
    assert hide_secret_text(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f'password: "{_SECRET}"', f'password: "{_MARK}"'),
        (json.dumps({"password": _SECRET}), json.dumps({"password": _MARK})),
    ],
    ids=["yaml", "json"],
)
def test_the_yaml_and_json_forms_stay_hidden(text: str, expected: str) -> None:
    assert hide_secret_text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"PGPASSWORD={_SECRET} pg_dump app", f"PGPASSWORD={_MARK} pg_dump app"),
        (f"export PGPASSWORD={_SECRET};id", f"export PGPASSWORD={_MARK};id"),
        (f"DB_PASSWORD={_SECRET}|tee out", f"DB_PASSWORD={_MARK}|tee out"),
        (f"dbPassword=a\\ {_SECRET} run", f"dbPassword={_MARK} run"),
    ],
    ids=["command-words", "semicolon", "pipe", "escaped-space"],
)
def test_a_key_value_with_no_space_is_one_shell_word(text: str, expected: str) -> None:
    assert hide_secret_text(text) == expected


def test_the_text_step_gives_the_same_text_when_run_twice() -> None:
    once = hide_secret_text(f"dbPassword={_SECRET}\nhost=db")

    assert hide_secret_text(once) == once


def test_a_key_value_line_inside_a_json_string_is_hidden() -> None:
    text = json.dumps({"file": f"[db]\npassword = {_SECRET}\nhost = db"})

    assert _shown(hide_secret_text(text)) == []
    assert "host = db" in json.loads(hide_secret_text(text))["file"]


# -- A YAML value with spaces is hidden whole (meho-internal#3196) ----------

_SPACED_FORMS: Final = {
    "yaml": f"db:\n  password: {_SPACED}\n",
    "quoted yaml": f'db:\n  password: "{_SPACED}"\n',
    "list item": f"- password: {_SPACED}\n",
    "quoted env line": f'DB_PASSWORD="{_SPACED}"\n',
    "ini line": f"db_password = {_SPACED}\n",
    "json": json.dumps({"db": {"password": _SPACED}}),
    "xml": f"<db><password>{_SPACED}</password></db>",
}


@pytest.mark.parametrize("form", list(_SPACED_FORMS))
def test_no_word_of_a_value_with_spaces_reaches_the_caller(form: str) -> None:
    assert _shown(_answer(_SPACED_FORMS[form])) == []


@pytest.mark.parametrize("form", [form for form in _SPACED_FORMS if form != "xml"])
def test_no_word_of_a_value_with_spaces_reaches_an_error_answer(form: str) -> None:
    assert _shown(redact_error_payload(_SPACED_FORMS[form])) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"password: {_SPACED}\nhost: db", "[REDACTED:api_key]\nhost: db"),
        (f"  # token = {_SPACED}\r\nnext", "  # [REDACTED:api_key]\r\nnext"),
        (f'export DB_PASSWORD="{_SPACED}" next', "export DB_[REDACTED:api_key] next"),
    ],
    ids=["yaml", "comment-crlf", "export"],
)
def test_the_api_key_rule_takes_the_rest_of_a_line_key(text: str, expected: str) -> None:
    assert redact(text, get_default_policy()).redacted == expected


def test_the_api_key_rule_keeps_the_words_after_a_label_inside_a_sentence() -> None:
    text = f"login failed for user bob password={_FIRST} at 10:00"

    redacted = redact(text, get_default_policy()).redacted

    assert redacted == "login failed for user bob [REDACTED:api_key] at 10:00"


def test_the_api_key_rule_hides_each_line_on_its_own() -> None:
    text = f"password: {_SPACED}\nuser: bob\ntoken: {_SPACED}\n"

    assert redact(text, get_default_policy()).redacted == (
        "[REDACTED:api_key]\nuser: bob\n[REDACTED:api_key]\n"
    )


def test_the_api_key_rule_takes_time_in_line_with_the_text() -> None:
    finder = get_pattern("api_key")
    small, large = "password: abcdefgh12 x\n" * 2_000, "password: abcdefgh12 x\n" * 20_000

    started = time.perf_counter()
    assert len(secret_spans(finder, small)) == 2_000
    small_time = time.perf_counter() - started
    started = time.perf_counter()
    assert len(secret_spans(finder, large)) == 20_000
    large_time = time.perf_counter() - started

    # Ten times the text takes about ten times as long, far below a hundred.
    assert large_time < max(small_time, 0.001) * 40


# -- A secret-named key=value inside an error sentence (meho-internal#3188) -


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"could not apply the file: dbPassword={_SECRET} host=db",
            f"could not apply the file: dbPassword={_MARK} host=db",
        ),
        (f"user=bob jwtSecret={_SECRET}", f"user=bob jwtSecret={_MARK}"),
        (f'bad encryptionKey="{_SPACED}" in file', f"bad encryptionKey={_MARK} in file"),
        (f"error: pin={_SECRET}, retry", f"error: pin={_MARK} retry"),
        (f"  dbPassword = {_SPACED}\nnext line", f"  dbPassword = {_MARK}\nnext line"),
    ],
    ids=["mid-sentence", "after-another-pair", "quoted", "glued-comma", "ini-line"],
)
def test_an_error_sentence_hides_the_value_of_a_secret_named_pair(text: str, expected: str) -> None:
    assert hide_secret_key_values(text, in_sentences=True) == expected
    assert _shown(redact_error_payload({"extras": {"exception_message": text}})) == []


@pytest.mark.parametrize(
    "text",
    [
        "fetch failed for https://db.example/app?mode=ro&note=x",
        "expected x = 5 and a==b, got a=b",
        "the setting password= is missing",
        "the field dbPassword is required",
        "password=true",
        "token=[REDACTED:jwt]",
        "dbPassword==x",
    ],
    ids=["web-address", "plain-sentence", "name-no-value", "name-only", "kept", "masked", "equals"],
)
def test_an_error_sentence_with_no_secret_value_stays_as_it_is(text: str) -> None:
    assert hide_secret_key_values(text, in_sentences=True) == text
    assert redact_error_payload(text) == text


def test_a_query_or_an_option_is_left_to_their_own_rules() -> None:
    text = f"see https://db.example/p?dbPassword={_SECRET}&a=1 or run --dbPassword={_SECRET}"

    assert hide_secret_key_values(text, in_sentences=True) == text
    assert _shown(redact_error_payload(text)) == []


@pytest.mark.parametrize("node", [None, 0, 1.5, True, b"dbPassword=x", ""])
def test_edge_inputs_pass_through(node: Any) -> None:
    assert hide_secret_key_value_leaves(node, in_sentences=True) == node


def test_the_error_step_walks_dicts_and_lists() -> None:
    node = {"a": [f"k encryptionKey={_SECRET}"], "b": {"c": f"jwtSecret={_SECRET}"}, "d": 3}

    assert hide_secret_key_value_leaves(node, in_sentences=True) == {
        "a": [f"k encryptionKey={_MARK}"],
        "b": {"c": f"jwtSecret={_MARK}"},
        "d": 3,
    }


def test_a_value_in_escaped_quotes_keeps_the_json_text_whole_and_stable() -> None:
    text = json.dumps({"log": f'export DB_PASSWORD="{_SPACED}"\necho done'})

    once = redact_error_payload(text)

    assert _shown(once) == []
    assert json.loads(once) == {"log": f'export DB_PASSWORD="{_MARK}"\necho done'}
    assert redact_error_payload(once) == once
