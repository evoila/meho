# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The rules that hide a secret-named ``key=value`` and a YAML value with spaces.

* The text step (:func:`hide_secret_text`) reads ``key=value`` lines too.
* The ``api_key`` rule takes the rest of the line when its label is the key
  of the line, so no word of a value with a space stays.
* The error path hides a secret-named ``key=value`` inside a sentence,
  and leaves web addresses, plain sentences and a name with no value as
  they are.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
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


# -- The text step reads key=value lines -------------------------------------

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


# -- A YAML value with spaces is hidden whole --------------------------------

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


# -- A secret-named key=value inside an error sentence -----------------------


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


# -- Quotes, glued words and long lines --------------------------------------


def test_an_escaped_quote_does_not_end_a_quoted_value_of_the_api_key_rule() -> None:
    text = f'password="{_FIRST}\\" {_SECRET}" user=bob'

    assert redact(text, get_default_policy()).redacted == "[REDACTED:api_key] user=bob"
    assert _shown(_answer(text)) == []


def test_an_escaped_quote_inside_a_json_string_does_not_end_the_value() -> None:
    # The raw text is dbPassword="first\"secret" run; the JSON string holds
    # it with each quote and backslash escaped once more.
    text = json.dumps({"log": f'dbPassword="{_FIRST}\\"{_SECRET}" run'})

    once = hide_secret_key_values(text, in_sentences=True)

    assert _shown(once) == []
    assert json.loads(once) == {"log": f'dbPassword="{_MARK}" run'}
    assert hide_secret_key_values(once, in_sentences=True) == once
    assert _shown(_answer(text)) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f'dbPassword="{_FIRST}"{_SECRET} run', f"dbPassword={_MARK} run"),
        (f"dbPassword={_FIRST}'{_SECOND}'{_SECRET};id", f"dbPassword={_MARK};id"),
        (f"jwtSecret='{_FIRST}'\"{_SECRET}\" x", f"jwtSecret={_MARK} x"),
    ],
    ids=["quoted-then-plain", "plain-quoted-plain", "two-quoted-parts"],
)
def test_quoted_and_plain_parts_glued_together_are_one_value(text: str, expected: str) -> None:
    assert hide_secret_text(text) == expected
    assert hide_secret_key_values(f"error: {text}", in_sentences=True) == f"error: {expected}"


@pytest.mark.parametrize(
    "text",
    [
        f'dbPassword="{_FIRST}\njwtSecret="{_SECRET}"\n',
        f"dbPassword='{_FIRST}\njwtSecret='{_SECRET}'\n",
        f'password: "{_FIRST}\njwtSecret: {_SECRET}\n',
        f'password = "{_FIRST}\njwtSecret = {_SECRET}\n',
    ],
    ids=["env-double", "env-single", "yaml", "ini"],
)
def test_an_unclosed_quote_does_not_take_the_next_line_with_it(text: str) -> None:
    assert _shown(hide_secret_text(text)) == []
    assert _shown(_answer(text)) == []
    assert "jwtSecret" in _answer(text)


@pytest.mark.parametrize(
    "text",
    [f'dbPassword="{_FIRST}\njwtSecret="{_SECRET}"', f"error: pin='{_FIRST}\njwtSecret={_SECRET}"],
    ids=["line-start", "in-a-sentence"],
)
def test_an_unclosed_quote_in_an_error_does_not_take_the_next_line_with_it(text: str) -> None:
    assert _shown(redact_error_payload(text)) == []


def test_an_unclosed_quote_hides_its_line_and_not_the_next() -> None:
    text = f'dbPassword="{_SECRET}\nhost=db\n'

    assert hide_secret_text(text) == f"dbPassword={_MARK}\nhost=db\n"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"could not apply: dbPassword = {_SECRET} host=db",
            f"could not apply: dbPassword = {_MARK} host=db",
        ),
        (f"bad jwtSecret ={_SECRET}, retry", f"bad jwtSecret ={_MARK} retry"),
        (f'bad encryptionKey = "{_SPACED}" in file', f"bad encryptionKey = {_MARK} in file"),
    ],
    ids=["spaces-around", "space-before", "quoted"],
)
def test_an_error_sentence_hides_a_pair_with_spaces_around_the_equals(
    text: str, expected: str
) -> None:
    assert hide_secret_key_values(text, in_sentences=True) == expected
    assert _shown(redact_error_payload({"extras": {"exception_message": text}})) == []


@pytest.mark.parametrize(
    "text",
    ["the setting password= is missing", "set password == x", "a password = true here"],
    ids=["space-after-only", "double-equals", "kept-word"],
)
def test_an_error_sentence_with_spaces_and_no_secret_value_stays(text: str) -> None:
    assert hide_secret_key_values(text, in_sentences=True) == text


@pytest.mark.parametrize(
    "unit",
    ['password: "abcdefgh12" ', 'token="abcdefgh12\\" x" ', "pwd: abcdefgh12 "],
    ids=["quoted", "escaped-quote", "plain"],
)
def test_the_api_key_rule_reads_one_long_line_in_time(unit: str) -> None:
    finder = get_pattern("api_key")
    # The first label is not the key of the line, so each label is a match.
    small, large = "log: " + unit * 1_600, "log: " + unit * 16_000

    assert len(secret_spans(finder, large)) == len(secret_spans(finder, small)) * 10
    assert _grows_in_line(lambda text: secret_spans(finder, text), small, large)


def test_the_key_value_step_reads_one_long_line_in_time() -> None:
    unit = f'dbPassword="{_FIRST}"x jwtSecret = y '
    small, large = "e: " + unit * 1_600, "e: " + unit * 16_000

    assert _shown(hide_secret_key_values(large, in_sentences=True)) == []
    assert _grows_in_line(
        lambda text: hide_secret_key_values(text, in_sentences=True), small, large
    )


def _best_time(run: Callable[[str], object], text: str) -> float:
    """The shortest of three runs of *run* over *text*, so a busy machine does not count."""
    times = []
    for _ in range(3):
        started = time.perf_counter()
        run(text)
        times.append(time.perf_counter() - started)
    return min(times)


def _grows_in_line(run: Callable[[str], object], small: str, large: str) -> bool:
    """Ten times the text takes about ten times as long, far below a hundred."""
    return _best_time(run, large) < max(_best_time(run, small), 0.001) * 40


# -- Round 3: glued parts after a value-shape label, quotes and escapes -------


@pytest.mark.parametrize(
    "text",
    [
        f'DB_PASSWORD="{_FIRST}"{_SECRET} run',
        f'password="{_FIRST}"{_SECRET} run',
        f"password={_FIRST}\\ {_SECRET} run",
        f"DB_PASSWORD={_FIRST}\\ {_SECRET} run",
        f"password={_FIRST}'{_SECOND} {_SECRET}' run",
        f"DB_PASSWORD={_FIRST}'{_SECOND} {_SECRET}' run",
    ],
    ids=[
        "label-quoted-then-plain",
        "password-quoted-then-plain",
        "password-escaped-space",
        "label-escaped-space",
        "password-plain-then-single-quoted",
        "label-plain-then-single-quoted",
    ],
)
def test_the_api_key_rule_hides_parts_glued_to_its_value(text: str) -> None:
    assert _shown(_answer(text)) == []
    assert _answer(text).endswith(" run")
    error = redact_error_payload({"m": f"failed: {text}"})["m"]
    assert _shown(error) == []
    assert error.endswith(" run")


@pytest.mark.parametrize(
    "text",
    [
        f'{{"msg": "password={_FIRST}", "next": "{_SECOND}"}}',
        f"{{'msg': 'password={_FIRST}', 'next': '{_SECOND}'}}",
    ],
    ids=["json", "python"],
)
def test_the_api_key_rule_does_not_glue_the_end_of_a_string_to_the_value(text: str) -> None:
    # The quote after the value ends the string around it; the next field stays.
    for shown in (_answer(text), redact_error_payload({"m": text})["m"]):
        assert _FIRST not in shown
        assert _SECOND in shown


@pytest.mark.parametrize(
    "text",
    [f"password='{_FIRST}\\' jwtSecret='{_SECRET}'", f"password='{_FIRST}\\' jwtSecret={_SECRET}"],
    ids=["single-quoted", "plain"],
)
def test_a_backslash_in_single_quotes_does_not_take_the_next_key(text: str) -> None:
    assert _shown(_answer(text)) == []
    assert "jwtSecret=" in _answer(text)
    error = redact_error_payload({"m": f"failed: {text}"})["m"]
    assert _shown(error) == []
    assert "jwtSecret=" in error


def test_a_json_text_with_glued_parts_hides_all_of_them_and_stays_json() -> None:
    text = json.dumps({"log": f'dbPassword="{_FIRST}"{_SECRET} run', "next": "x"})

    for shown in (_answer(text), redact_error_payload({"m": text})["m"]):
        assert _shown(shown) == []
        assert json.loads(shown)["next"] == "x"
        assert json.loads(shown)["log"].endswith(" run")


def test_an_escape_before_a_bare_carriage_return_does_not_take_the_next_line() -> None:
    text = f'dbPassword="{_FIRST}\\\rjwtSecret={_SECRET}\rhost=db'

    for shown in (_answer(text), redact_error_payload({"m": text})["m"]):
        assert _shown(shown) == []
        assert "\rjwtSecret=" in shown
        assert shown.endswith("\rhost=db")


@pytest.mark.parametrize(
    "text",
    [f"dbPassword=,{_SECRET}", f"dbPassword=\\t{_SECRET}"],
    ids=["leading-comma", "literal-tab-escape"],
)
def test_a_value_that_starts_with_a_comma_or_an_escape_is_hidden(text: str) -> None:
    assert hide_secret_text(text) == f"dbPassword={_MARK}"
    assert _shown(_answer(text)) == []
    assert _shown(redact_error_payload({"m": f"failed: {text} host=db"})) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"PGUSER=app PGPASSWORD={_SECRET} psql -h db",
            f"PGUSER=app PGPASSWORD={_MARK} psql -h db",
        ),
        (f"host=db\tjwtSecret={_SECRET} run token=x", f"host=db\tjwtSecret={_MARK} run token=x"),
    ],
    ids=["env-prefix", "tab-then-command"],
)
def test_the_answer_reads_each_key_value_word_at_the_start_of_a_line(
    text: str, expected: str
) -> None:
    # The words stop at the first word with no ``=``: command words stay.
    assert hide_secret_text(text) == expected


def test_the_answer_does_not_read_a_key_after_a_command_word() -> None:
    text = "curl https://db.example/?password=abc run password=xyz"

    assert hide_secret_key_values(text) == text


@pytest.mark.parametrize(
    ("log", "rest"),
    [
        (f"export PASSWORD='{_FIRST}'\necho done\n", "\necho done\n"),
        (f"name: app\nclient_secret: '{_FIRST}'\nport: 443\n", "\nport: 443\n"),
        ("export PASSWORD=\necho done\n", "\necho done\n"),
    ],
    ids=["quoted-env-value", "quoted-yaml-value", "empty-value"],
)
def test_an_escaped_line_break_of_a_json_text_ends_the_value(log: str, rest: str) -> None:
    # In the JSON text the line break is ``\n``: the next line stays, line break too.
    blob = json.dumps({"log": log})

    for shown in (_answer(blob), redact_error_payload({"m": blob})["m"]):
        assert _FIRST not in shown
        assert json.loads(shown)["log"].endswith(rest)


def test_the_words_of_one_long_line_are_read_in_time() -> None:
    unit = f"A=1 dbPassword='{_FIRST}'x "
    small, large = unit * 1_600, unit * 16_000

    assert _shown(hide_secret_key_values(large)) == []
    assert _grows_in_line(hide_secret_key_values, small, large)


# -- Round 4: an unclosed glued quote, a marker before the next key, JSON escapes


@pytest.mark.parametrize(
    "text",
    [
        f'password={_FIRST}"{_SECRET} run',
        f'DB_PASSWORD="{_FIRST}"\'{_SECRET} run',
        f"password={_FIRST}'{_SECRET} run",
    ],
    ids=["double-quote", "single-after-closed-double", "single-quote"],
)
def test_an_unclosed_quote_glued_to_a_value_hides_the_rest_of_the_line(text: str) -> None:
    assert _shown(_answer(text)) == []
    assert _shown(redact_error_payload({"m": f"failed: {text}"})["m"]) == []


def test_an_unclosed_glued_quote_does_not_take_the_next_line() -> None:
    text = f'password={_FIRST}"{_SECOND}\nhost=db'

    for shown in (_answer(text), redact_error_payload({"m": text})["m"]):
        assert _shown(shown) == []
        assert shown.endswith("\nhost=db")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"DB_PASSWORD={_FIRST} jwtSecret={_SECRET} psql",
            f"DB_[REDACTED:api_key] jwtSecret={_MARK} psql",
        ),
        (
            f"PGUSER=app password={_FIRST} jwtSecret={_SECRET} psql",
            f"PGUSER=app [REDACTED:api_key] jwtSecret={_MARK} psql",
        ),
    ],
    ids=["marker-with-key-start", "marker-second-word"],
)
def test_the_answer_reads_the_key_value_words_after_a_marker(text: str, expected: str) -> None:
    assert _answer(text) == expected


def test_the_answer_reads_no_key_after_a_marker_and_a_command_word() -> None:
    text = f"DB_PASSWORD={_FIRST} psql password=keep"

    assert _answer(text).endswith(" psql password=keep")


@pytest.mark.parametrize("key", ["encryptionKey", "token", "jwtSecret"])
@pytest.mark.parametrize("escape", ["\n", "\r", "\t"])
def test_an_error_reads_a_key_after_an_escaped_line_break_or_tab(key: str, escape: str) -> None:
    text = json.dumps({"log": f"dbPassword={_FIRST}{escape}{key}={_SECRET}{escape}"})

    shown = redact_error_payload({"m": f"failed: {text}"})["m"]

    assert _shown(shown) == []
    assert json.loads(shown.removeprefix("failed: "))["log"].startswith("dbPassword=")
    assert f"{key}=[REDACTED:" in shown


def test_an_error_keeps_a_key_after_a_plain_backslash() -> None:
    # Only ``\\n``, ``\\r`` and ``\\t`` stand before a key; a path stays.
    text = "failed: C:\\napp\\password.txt not found"

    assert redact_error_payload({"m": text})["m"] == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            json.dumps({"log": f"host=db\tencryptionKey={_SECRET}"}),
            json.dumps({"log": f"host=db\tencryptionKey={_MARK}"}),
        ),
        (
            f'level=error msg="could not apply: dbPassword={_SECRET} host=db"',
            f'level=error msg="could not apply: dbPassword={_MARK} host=db"',
        ),
        (f"a=1 b=x,dbPassword={_SECRET}", f"a=1 b=x,dbPassword={_MARK}"),
        (f"dbPassword={_FIRST}\\tjwtSecret={_SECRET}", f"dbPassword={_MARK}\\tjwtSecret={_MARK}"),
    ],
    ids=[
        "after-a-plain-key-and-a-tab",
        "inside-a-quoted-plain-value",
        "after-a-glued-plain-value",
        "tab-ends-a-value",
    ],
)
def test_an_error_reads_a_secret_key_inside_or_after_a_plain_value(
    text: str, expected: str
) -> None:
    # The value of a key that is not secret-named is never read, so it
    # cannot take a secret key with it.
    assert hide_secret_key_values(text, in_sentences=True) == expected
    assert _shown(redact_error_payload({"m": text})) == []


def test_an_error_hides_a_key_after_a_double_escaped_line_break() -> None:
    text = json.dumps({"err": json.dumps({"log": f"a=1\nencryptionKey={_SECRET}\n"})})

    shown = redact_error_payload({"m": text})["m"]

    assert _shown(shown) == []
    assert "encryptionKey=[REDACTED:" in shown


def test_an_error_with_many_plain_keys_is_read_in_time() -> None:
    unit = f'host=db msg="x a=1\\tencryptionKey={_SECRET} '
    small, large = unit * 1_600, unit * 16_000

    assert _shown(hide_secret_key_values(large, in_sentences=True)) == []
    assert _grows_in_line(
        lambda text: hide_secret_key_values(text, in_sentences=True), small, large
    )


def test_shell_working_folder_stays_while_non_path_or_prefixed_pwd_hides() -> None:
    assert hide_secret_key_values("PWD=/home/user\nOLDPWD=/srv/app") == (
        "PWD=/home/user\nOLDPWD=/srv/app"
    )
    assert hide_secret_key_values("PWD=/home/user\nOLDPWD=/srv/app", in_sentences=True) == (
        "PWD=/home/user\nOLDPWD=/srv/app"
    )
    assert hide_secret_key_values(f"pwd={_SECRET}") == f"pwd={_MARK}"
    assert hide_secret_key_values("pwd=/tmp") == f"pwd={_MARK}"
    assert hide_secret_key_values("pwd = /tmp") == f"pwd = {_MARK}"
    assert hide_secret_key_values("Pwd=/tmp") == f"Pwd={_MARK}"
    assert hide_secret_key_values("PWD = /tmp") == f"PWD = {_MARK}"
    assert hide_secret_key_values("APP_PWD=/tmp") == f"APP_PWD={_MARK}"
    # Commented PWD=/... is not shell env output and must be hidden in both modes.
    for in_sentences in (False, True):
        assert hide_secret_key_values("# PWD=/abc", in_sentences=in_sentences) == f"# PWD={_MARK}"
        assert hide_secret_key_values("#PWD=/abc", in_sentences=in_sentences) == f"#PWD={_MARK}"
        assert hide_secret_key_values("; PWD=/abc", in_sentences=in_sentences) == f"; PWD={_MARK}"
        assert (
            hide_secret_key_values("# export PWD=/abc", in_sentences=in_sentences)
            == f"# export PWD={_MARK}"
        )
        # OLDPWD is not a secret parameter name (it only names the previous folder).
        assert hide_secret_key_values("# OLDPWD=/abc", in_sentences=in_sentences) == "# OLDPWD=/abc"
    assert (
        hide_secret_key_values("msg: # PWD=/abc\nPWD=/srv/app", in_sentences=True)
        == f"msg: # PWD={_MARK}\nPWD=/srv/app"
    )
