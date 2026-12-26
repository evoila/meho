# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The private key of a kubeconfig (``client-key-data``) is hidden in every form it is written in.

Each form is checked in a stored trace (``scrub_content``), in a normal answer
(``apply_connector_boundary_redaction``) and in an error text
(``_sanitize_free_text``). The key is made up.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import pytest

from meho_backplane.broadcast.events import scrub_secret_named_values
from meho_backplane.operations._errors.common import _sanitize_free_text
from meho_backplane.redaction.flight_recorder._content import scrub_content
from meho_backplane.redaction.middleware import apply_connector_boundary_redaction
from meho_backplane.redaction.patterns import get_pattern, secret_spans
from meho_backplane.redaction.secret_text import hide_secret_text
from tests._time_limits import check_time_limit

# Made up for this test, in two parts: a form may put them on two lines.
_HEAD = "TWFkZVVwS2V5" + "SGVhZFBhcnQwMTIz"
_TAIL = "TWFkZVVwS2V5" + "VGFpbFBhcnQ0NTY3OA=="
_KEY = _HEAD + _TAIL
_JSON = {"users": [{"name": "admin", "user": {"client-key-data": _KEY, "note": "kept"}}]}


def _user(value: str) -> str:
    """A kubeconfig part with *value* after ``client-key-data``."""
    return f"users:\n- name: admin\n  user:\n    client-key-data{value}\n    note: kept\n"


_FORMS: dict[str, str] = {
    "yaml-plain": _user(f": {_KEY}"),
    "yaml-double-quotes": _user(f': "{_KEY}"'),
    "yaml-single-quotes": _user(f": '{_KEY}'"),
    "yaml-space-before-colon": _user(f" : {_KEY}"),
    "yaml-tab": _user(f":\t{_KEY}"),
    "yaml-literal-block": _user(f": |\n      {_HEAD}\n      {_TAIL}"),
    "yaml-folded-block": _user(f": >-\n      {_HEAD}\n      {_TAIL}"),
    "yaml-block-with-indent-and-blank-line": _user(f": |2-\n      {_HEAD}\n\n      {_TAIL}"),
    "yaml-block-comment": _user(f": | # the key\n      {_HEAD}\n      {_TAIL}"),
    "yaml-long-comment": _user(f": | # {'the key ' * 60}\n      {_HEAD}\n      {_TAIL}"),
    "yaml-comment-with-backslash-n": _user(
        f": | # from C:\\new\\keys\n      {_HEAD}\n      {_TAIL}"
    ),
    "yaml-comment-with-the-name": _user(f": # client-key-data: below\n      {_KEY}"),
    "yaml-key-in-a-comment-after-the-name": f"client-key-data: # client-key-data: {_KEY}\n",
    "yaml-long-anchor": _user(f": &{'k' * 150} {_KEY}"),
    "yaml-next-line": _user(f":\n      {_KEY}"),
    "yaml-plain-over-two-lines": _user(f": {_HEAD}\n      {_TAIL}"),
    "yaml-quoted-over-two-lines": _user(f': "{_HEAD}\\\n      {_TAIL}"'),
    "yaml-binary-tag": _user(f": !!binary {_KEY}"),
    "yaml-binary-block": _user(f": !!binary |\n      {_HEAD}\n      {_TAIL}"),
    "yaml-anchor": _user(f": &key {_KEY}"),
    "yaml-comment-then-value": _user(f": # the key\n      {_KEY}"),
    "yaml-windows-line-ends": _user(f": |\n      {_HEAD}\n      {_TAIL}").replace("\n", "\r\n"),
    "yaml-flow-map": f"users: [{{name: admin, user: {{client-key-data: {_KEY}, note: kept}}}}]\n",
    "yaml-flow-map-quoted": f'user: {{"client-key-data": "{_KEY}", note: kept}}\n',
    "yaml-explicit-key": f"? client-key-data\n: {_KEY}\n",
    "yaml-quoted-key": f"'client-key-data': '{_KEY}'\n",
    "yaml-tagged-key": f"!!str client-key-data: {_KEY}\n",
    "yaml-list-item": f"- client-key-data: {_KEY}\n",
    "yaml-commented-out": f"# client-key-data: {_KEY}\n",
    "yaml-broken": f"a: [unclosed\nclient-key-data: {_KEY}\n",
    "file-with-blank-line": f"apiVersion: v1\nkind: Config\n\n{_user(f': {_KEY}')}",
    "file-with-other-order": f"kind: Config\napiVersion: v1\n{_user(f': {_KEY}')}",
    "json": json.dumps(_JSON),
    "json-indented": json.dumps(_JSON, indent=2),
    "json-in-json": json.dumps(json.dumps(_JSON)),
    "json-cut": json.dumps(_JSON)[:-20],
    "json-in-a-sentence": f"bad file: {json.dumps(_JSON)} (line 1)",
    "json-escaped-name": f'{{"client\\u002dkey\\u002ddata": "{_KEY}"}}',
    "yaml-in-json-text": json.dumps({"file": _user(f": |\n      {_HEAD}\n      {_TAIL}")}),
    "yaml-comment-in-json-text": json.dumps(
        {"file": _user(f": | # the key\n      {_HEAD}\n      {_TAIL}")}
    ),
    "yaml-windows-comment-in-json-text": json.dumps(
        {"file": _user(f": | # the key\r\n      {_HEAD}\r\n      {_TAIL}")}
    ),
    "yaml-long-comment-in-json-text": json.dumps(
        {"file": _user(f": | # {'the key ' * 60}\n      {_HEAD}\n      {_TAIL}")}
    ),
    "yaml-in-json-in-json": json.dumps(
        json.dumps({"file": _user(f": | # the key\n      {_HEAD}\n      {_TAIL}")})
    ),
    "yaml-tab-in-cut-json-text": json.dumps({"file": _user(f":\t{_KEY}")})[:-10],
    "sentence-key-then-colon": f"bad client-key-data: {_KEY}: illegal base64 data",
    "sentence": f"cannot read client-key-data: {_KEY} at line 3",
    "sentence-equals": f"cannot read client-key-data={_KEY} at line 3",
    "camel-case": f"clientKeyData: {_KEY}\n",
    "capitals": f"CLIENT_KEY_DATA={_KEY}\n",
}


# As long as a real key: its text is made up, only the length counts.
_LONG_TEXT = b"-----made up, not a key-----\n" + b"made-up line of a login key\n" * 12
_LONG_KEY = base64.b64encode(_LONG_TEXT).decode()


def _assert_hidden(shown: Any) -> None:
    text = json.dumps(shown)
    assert _HEAD not in text
    assert _TAIL not in text
    assert "REDACTED" in text


@pytest.mark.parametrize("text", _FORMS.values(), ids=_FORMS)
def test_the_key_is_hidden_in_a_trace_and_in_an_error_text(text: str) -> None:
    for payload in (text, {"data": {"config": text}}, [text]):
        scrubbed, fired = scrub_content(payload)
        assert fired is True
        _assert_hidden(scrubbed)
    _assert_hidden(_sanitize_free_text(text, cap=10_000))


@pytest.mark.parametrize("text", _FORMS.values(), ids=_FORMS)
def test_the_key_is_hidden_in_the_text_of_an_answer(text: str) -> None:
    answer = apply_connector_boundary_redaction(
        {"config": text}, connector_id="demo", tenant="t1", op="demo.read"
    )
    # The default view of an answer reads each text once more, after the policy.
    _assert_hidden(hide_secret_text(answer.redacted["config"]))


def test_the_key_is_hidden_in_a_parsed_kubeconfig() -> None:
    hidden, found = scrub_secret_named_values(_JSON)
    assert found is True
    assert hidden == {
        "users": [
            {
                "name": "admin",
                "user": {"client-key-data": "[REDACTED:param_name]", "note": "kept"},
            }
        ]
    }


@pytest.mark.parametrize("name", ["yaml-literal-block", "yaml-plain", "yaml-binary-block"])
def test_the_lines_after_the_key_stay_readable(name: str) -> None:
    text = _FORMS[name]
    for shown in (scrub_content(text)[0], hide_secret_text(text), _sanitize_free_text(text)):
        assert "name: admin" in shown
        assert "note: kept" in shown


@pytest.mark.parametrize(
    "text",
    [
        "",
        "client-key-data",
        "client-key-data:",
        "client-key-data: ''\nnote: kept\n",
        "client-key-data: null\nnote: kept\n",
        "client-key-data:\nnote: kept\n",
        "client-key-data:\nclientCertificateData: UHVibGlj\n",
        "client-key-data: # none\nclientCertificateData: UHVibGlj\n",
        'client-key-data:\n"clientCertificateData": UHVibGlj\n',
        "client-key-data: |\nclientCertificateData: UHVibGlj\n",
        '{"file": "client-key-data:\\nclientCertificateData: UHVibGlj\\n"}',
        "client-key: /etc/kubernetes/admin.key\n",
        "client-certificate-data: UHVibGljUGFydE9mVGhlTG9naW4=\n",
        "certificate-authority-data: UHVibGljUGFydE9mVGhlTG9naW4=\n",
        'client-key-data: "[REDACTED:param_name]"\n',
    ],
)
def test_a_text_without_the_key_stays(text: str) -> None:
    assert secret_spans(get_pattern("kubeconfig"), text) == []
    assert scrub_content(text) == (text, False)
    assert hide_secret_text(text) == text


@pytest.mark.parametrize("length", [128, 129, 132, 400])
@pytest.mark.parametrize("part", ["a", "Ab9", "long-name.example.test/"])
@pytest.mark.parametrize("before", ["", " # none", " |", ' ""'])
def test_the_next_name_stays_at_any_length(before: str, part: str, length: int) -> None:
    name = (part * length)[:length]
    for text in (
        f"client-key-data:{before}\n{name}: kept\n",
        f'client-key-data:{before}\n"{name}": kept\n',
        json.dumps({"file": f"client-key-data:{before}\n{name}: kept\n"}),
    ):
        assert secret_spans(get_pattern("kubeconfig"), text) == []


@pytest.mark.parametrize("length", [128, 129, 132, 400])
def test_the_next_name_after_a_key_stays_at_any_length(length: int) -> None:
    name = "a" * length
    for value in (_KEY, f"|\n  {_HEAD}\n  {_TAIL}"):
        text = f"client-key-data: {value}\n{name}: kept\n"
        [(_, end)] = secret_spans(get_pattern("kubeconfig"), text)
        assert text[end:] == f"\n{name}: kept\n"


@pytest.mark.parametrize("cut", [0, 1, 2, 3, 64])
def test_a_long_key_before_a_colon_is_no_name(cut: int) -> None:
    """An error text can name the key on its own line and go on after a colon."""
    head, tail = _LONG_KEY[:cut], _LONG_KEY[cut:]
    for text in (
        f"client-key-data:\n  {tail}: illegal base64 data",
        f"client-key-data: |\n  {_HEAD}{head}\n  {tail}: illegal base64 data",
        json.dumps(f"client-key-data:\n  {tail}: illegal base64 data"),
    ):
        [(start, end)] = secret_spans(get_pattern("kubeconfig"), text)
        assert text[start:end].endswith(tail)
    for text in (f"client-key-data:\n  {tail}...: cut", f"client-key-data:\n  see/{tail}: bad"):
        [(start, end)] = secret_spans(get_pattern("kubeconfig"), text)
        assert tail in text[start:end]


@pytest.mark.parametrize("value", [None, True])
def test_an_empty_value_of_a_parsed_field_stays(value: Any) -> None:
    assert scrub_content({"client-key-data": value}) == ({"client-key-data": value}, False)


@pytest.mark.parametrize("value", ["", [_KEY], {"inner": _KEY}, 12345678])
def test_any_other_value_under_the_field_is_hidden(value: Any) -> None:
    scrubbed, fired = scrub_content({"client-key-data": value})
    assert scrubbed == {"client-key-data": "[REDACTED:param_name]"}
    assert fired is True


@pytest.mark.slow_runner_tolerant
@pytest.mark.parametrize(
    "part",
    [
        "client-key-data",
        "client-key-data:\n",
        "client-key-data: | ! & # ",
        "!client-key-data:",
        "#client-key-data:\n",
        "#client-key-data:\\n",
        "#client-key-data:",
        "!client-key-data: ",
        "&client-key-data: ",
        "&client-key-data:",
        "clientkeydata=",
        "\\",
        f"client-key-data: {_KEY}\n",
        f"{_KEY}\n",
        "a\n",
        "a" * 200,
        f"\n{'a' * 200}:client-key-data:",
        f"{_LONG_KEY}:\nclient-key-data:\n",
    ],
)
def test_the_scan_time_grows_in_line_with_the_text(part: str) -> None:
    text = "client-key-data: " + part * (400_000 // len(part))
    start = time.perf_counter()
    secret_spans(get_pattern("kubeconfig"), text)
    elapsed = time.perf_counter() - start
    check_time_limit(elapsed, 5.0, f"the scan took {elapsed:.2f} s")
