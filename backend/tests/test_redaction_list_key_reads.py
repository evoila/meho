# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A private key spread over the entries of a list is hidden whole, in the answer and the trace.

* A list of objects with an entry that is not an object (``None``, a
  number, a text) is read as a list of objects; that entry keeps its place.
* A value under a secret name stays hidden when a key rule writes over the
  name next to it.
* In a list of ``[time, line]`` pairs, a second key that starts after a
  whole key in the same line runs on into the next lines.
* Entries with the same time are read in both orders.

Every key text and value here is made up.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, Final

import pytest

import meho_backplane.connectors.loki  # noqa: F401  (declares where the entry time is)
from meho_backplane.operations._secret_values import (
    fingerprint_hidden_values,
    hide_secret_values,
)
from meho_backplane.redaction import (
    apply_connector_boundary_redaction,
    get_default_policy,
    redact,
)
from meho_backplane.redaction.entry_time import tie_order
from meho_backplane.redaction.flight_recorder._content import scrub_content
from meho_backplane.redaction.flight_recorder.span import redact_span
from meho_backplane.settings import get_settings

_BODY: Final = "madeupkeybodyQx7"
_SECOND_BODY: Final = "madeupsecondbodyZ4"
_VALUE: Final = "made-up-blue-17"
_OP: Final = "loki.query_range"


def _key_line(kind: str) -> str:
    return f"-----{kind} RSA " + "PRIVATE " + "KEY-----"


def _redacted(payload: Any) -> Any:
    return redact(payload, get_default_policy()).redacted


# -- a list of objects with an entry that is not an object --------------------


@pytest.mark.parametrize("other", [None, 7, "plain text", ["a", "b"]])
def test_an_entry_that_is_not_an_object_keeps_the_key_scan_going(other: object) -> None:
    entries = [
        {"message": _key_line("BEGIN")},
        {"message": _BODY},
        other,
        {"message": _key_line("END")},
    ]
    shown = _redacted(entries)
    assert _BODY not in json.dumps(shown)
    assert shown[2] == other


def test_a_list_with_one_object_and_other_entries_is_read_entry_by_entry() -> None:
    entries = [None, {"message": "plain"}, 3]
    assert _redacted(entries) == entries


def test_the_same_list_without_key_lines_stays_as_it_is() -> None:
    entries = [{"message": "start"}, {"message": "RkFLRQ=="}, None, {"message": "end"}]
    assert _redacted(entries) == entries


def test_a_password_label_in_an_object_next_to_a_null_entry_is_hidden() -> None:
    entries = [{"message": "plain"}, None, {"message": f"password={_VALUE}"}]
    shown = _redacted(entries)
    assert _VALUE not in json.dumps(shown)
    assert shown[:2] == entries[:2]


# -- a secret name that a key rule writes over --------------------------------


def _pairs_with_key_names() -> list[dict[str, str]]:
    return [
        {"name": _key_line("BEGIN"), "value": "a"},
        {"name": "DB_PASSWORD", "value": _VALUE},
        {"name": _key_line("END"), "value": "b"},
    ]


def test_a_value_under_a_secret_name_stays_hidden_when_the_name_is_written_over() -> None:
    raw = _pairs_with_key_names()
    redacted = _redacted(raw)
    assert redacted[1]["name"] != "DB_PASSWORD"
    shown = hide_secret_values("made-up.op", redacted, raw=raw)
    assert _VALUE not in json.dumps(shown)
    assert [pair["value"] for pair in shown][::2] == ["a", "b"]


@pytest.fixture
def _server_key_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("_server_key_settings")
def test_the_audit_copy_holds_a_fingerprint_not_the_value() -> None:
    raw = _pairs_with_key_names()
    shown = hide_secret_values("made-up.op", _redacted(raw), raw=raw)
    stored = fingerprint_hidden_values(raw, shown)
    assert _VALUE not in json.dumps(stored)


def test_pairs_without_key_names_give_the_same_view_as_before() -> None:
    raw = [{"name": "USER", "value": "root"}, {"name": "DB_PASSWORD", "value": _VALUE}]
    shown = hide_secret_values("made-up.op", _redacted(raw), raw=raw)
    assert shown == [
        {"name": "USER", "value": "root"},
        {"name": "DB_PASSWORD", "value": "[REDACTED:param_name]"},
    ]


def test_a_plain_name_in_the_raw_answer_keeps_its_value() -> None:
    raw = [{"name": "USER", "value": "root"}, {"name": "HOME", "value": "/root"}]
    assert hide_secret_values("made-up.op", raw, raw=[dict(item) for item in raw]) == raw


def test_a_null_value_under_a_secret_name_stays_null() -> None:
    raw = [{"name": "DB_PASSWORD", "value": None}, {"name": "x", "value": True}]
    assert hide_secret_values("made-up.op", raw, raw=[dict(item) for item in raw]) == raw


@pytest.mark.parametrize(
    "value",
    [[_VALUE], {"inner": _VALUE}, (_VALUE,), 17],
    ids=["list", "object", "tuple", "number"],
)
def test_a_list_object_or_number_value_under_a_written_over_name_is_hidden(value: Any) -> None:
    raw: list[dict[str, Any]] = [dict(pair) for pair in _pairs_with_key_names()]
    raw[1]["value"] = value
    redacted = _redacted(raw)
    assert redacted[1]["name"] != "DB_PASSWORD"
    shown = hide_secret_values("made-up.op", redacted, raw=raw)
    assert shown[1]["value"] == "[REDACTED:param_name]"
    assert [pair["value"] for pair in shown][::2] == ["a", "b"]


def test_pairs_in_a_tuple_are_read_by_their_raw_name() -> None:
    raw = {"env": tuple(_pairs_with_key_names())}
    redacted = _redacted({"env": list(raw["env"])})
    shown = hide_secret_values("made-up.op", redacted, raw=raw)
    assert _VALUE not in json.dumps(shown)
    assert [pair["value"] for pair in shown["env"]][::2] == ["a", "b"]


def test_a_value_field_declared_plain_keeps_its_value() -> None:
    from meho_backplane.operations import register_plain_fields

    raw = [{"name": "DB_PASSWORD", "value": "a-plain-value"}]
    register_plain_fields("made-up.plain-value-op", ["value"])
    try:
        shown = hide_secret_values("made-up.plain-value-op", raw, raw=[dict(raw[0])])
    finally:
        register_plain_fields("made-up.plain-value-op", [])
    assert shown == raw


# -- Loki pairs: a second key after a whole key in one line -------------------


def _loki(pairs: list[list[str]]) -> dict[str, Any]:
    return {"status": "success", "data": {"result": [{"stream": {"app": "a"}, "values": pairs}]}}


def _line_pairs(
    lines: list[str], *, newest_first: bool, same_time: bool = False
) -> list[list[str]]:
    pairs = [
        [str(1_700_000_000_000_000_000 + (0 if same_time else i * 1000)), line]
        for i, line in enumerate(lines)
    ]
    return pairs[::-1] if newest_first else pairs


def _second_key_lines() -> list[str]:
    whole = f"{_key_line('BEGIN')}\n{_BODY}\n{_key_line('END')}"
    return ["plain0", f"{whole}\n{_key_line('BEGIN')}", _SECOND_BODY]


def _answer_and_trace(answer: dict[str, Any]) -> tuple[str, str, str]:
    stored = apply_connector_boundary_redaction(answer, connector_id="loki", tenant=None, op=_OP)
    scrubbed, _ = scrub_content(answer, op=_OP)
    span = redact_span(
        op_id=_OP,
        connector_id="loki",
        method="GET",
        response_body=json.dumps(answer),
        response_content_type="application/json",
        delete_shaped_patterns=(),
    )
    return (
        json.dumps(stored.redacted),
        json.dumps(scrubbed),
        json.dumps(span.response_body),
    )


@pytest.mark.parametrize("newest_first", [False, True])
def test_a_second_key_after_a_whole_key_in_one_line_is_hidden(newest_first: bool) -> None:
    answer = _loki(_line_pairs(_second_key_lines(), newest_first=newest_first))
    for text in _answer_and_trace(answer):
        assert _BODY not in text
        assert _SECOND_BODY not in text
        assert "plain0" in text


def test_a_whole_key_alone_in_one_line_leaves_the_next_line_as_it_is() -> None:
    whole = f"{_key_line('BEGIN')}\n{_BODY}\n{_key_line('END')}"
    answer = _loki(_line_pairs(["plain0", whole, "plain2"], newest_first=False))
    stored = apply_connector_boundary_redaction(answer, connector_id="loki", tenant=None, op=_OP)
    lines = [pair[1] for pair in stored.redacted["data"]["result"][0]["values"]]
    assert lines[0] == "plain0"
    assert lines[2] == "plain2"
    assert _BODY not in lines[1]


# -- entries with the same time ---------------------------------------------


def _key_lines() -> list[str]:
    return ["plain0", _key_line("BEGIN"), _BODY, _key_line("END"), "plain1"]


@pytest.mark.parametrize("newest_first", [False, True])
def test_a_key_whose_lines_have_one_time_is_hidden_in_both_directions(newest_first: bool) -> None:
    answer = _loki(_line_pairs(_key_lines(), newest_first=newest_first, same_time=True))
    for text in _answer_and_trace(answer):
        assert _BODY not in text


@pytest.mark.parametrize("tie_turned", [False, True])
def test_tied_key_lines_inside_a_newest_first_answer_are_hidden(tie_turned: bool) -> None:
    key = [_key_line("BEGIN"), _BODY, _key_line("END")]
    tied = [["5", line] for line in (key[::-1] if tie_turned else key)]
    answer = _loki([*tied, ["4", "older4"], ["3", "older3"]])
    for text in _answer_and_trace(answer):
        assert _BODY not in text


def test_tied_key_lines_do_not_hide_lines_of_other_times() -> None:
    key = [["5", line] for line in (_key_line("BEGIN"), _BODY, _key_line("END"))]
    answer = _loki([["4", "older4"], *key, ["6", "newer6"]])
    stored = apply_connector_boundary_redaction(answer, connector_id="loki", tenant=None, op=_OP)
    lines = [pair[1] for pair in stored.redacted["data"]["result"][0]["values"]]
    assert lines[0] == "older4"
    assert lines[-1] == "newer6"
    assert _BODY not in json.dumps(lines)


def test_tie_order_turns_each_run_of_one_time_round() -> None:
    items = [{"t": 1}, {"t": 2}, {"t": 2}, {"t": 2}, {"t": 3}]
    assert tie_order(items, "t", None) == ([0, 3, 2, 1, 4], frozenset({1, 2, 3}))
    assert tie_order(items, "t", [4, 3, 2, 1, 0]) == ([4, 1, 2, 3, 0], frozenset({1, 2, 3}))


@pytest.mark.parametrize(
    "items",
    [
        [{"t": 1}, {"t": 2}, {"t": 3}],
        [{"t": 1}, {"t": "x"}, {"t": 1}],
        [{"t": 1}, None, {"t": 1}],
        [],
    ],
)
def test_tie_order_is_none_without_ties_or_without_a_time(items: list[Any]) -> None:
    assert tie_order(items, "t", None) is None
