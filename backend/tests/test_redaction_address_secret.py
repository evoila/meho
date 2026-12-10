# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The finder of the secret parts of an address in the inputs of a call.

Every address is built from parts when the test runs
(``_approval_address_helpers.py``).
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from meho_backplane.operations.approval_card_inputs import card_without_secret_inputs
from meho_backplane.redaction.address_secret import (
    ADDRESS_SECRET_MARKER,
    hide_address_secrets,
    holds_address_secret,
)

from . import _approval_address_helpers as a

_LOGIN = "reader" + ":" + a.VALUE
_M = ADDRESS_SECRET_MARKER

_WITH_SECRET: dict[str, str] = {
    "login": a.with_login(),
    "login_upper_case_scheme": a.with_login(scheme="HTTPS"),
    "login_other_scheme": a.with_login(scheme="ftp"),
    "login_two_slashes": a.with_login(scheme=None),
    "login_no_scheme": a.with_login(scheme=None, slashes=False),
    "login_no_scheme_no_path": a.with_login(scheme=None, slashes=False, path=""),
    "login_with_port": a.with_login(scheme=None, slashes=False, path=":8443/a"),
    "user_only_with_scheme": "".join(["https", "://", a.VALUE, "@", a.HOST, "/a"]),
    "password_with_apostrophe": a.with_login(scheme=None).replace(a.VALUE, "it's" + a.VALUE),
    "query": a.with_query("token"),
    "query_semicolon": a.with_query("token", separator=";"),
    "query_html_ampersand": a.with_query("token", separator="&amp;"),
    "query_upper_case_name": a.with_query("TOKEN"),
    "query_encoded_name": a.with_query("%74oken", separator=";"),
    "query_signature": a.with_query("X-Amz-Signature", separator=";"),
    "query_no_scheme": a.with_query("api_key", separator=";").removeprefix("https://"),
    "in_single_quotes": "'" + a.with_login(scheme=None) + "'",
    "in_a_list_text": "['" + a.with_login(scheme=None) + "','plain']",
    "after_an_option": "--source=" + a.with_login(scheme=None, slashes=False),
    "inside_a_sentence": "copy from " + a.with_login(scheme=None, slashes=False) + " today",
    "second_address_of_a_text": "https://" + a.HOST + "/a " + a.with_login(scheme=None),
    "address_as_a_query_value": "https://" + a.HOST + "/a?next=" + a.with_login(scheme=None),
}

_NO_SECRET: dict[str, Any] = {
    "plain": "https://" + a.HOST + "/a/index",
    "plain_with_port": "https://" + a.HOST + ":8443/a",
    "query_key_and_auth": "https://" + a.HOST + "/a?key=7;auth=basic&page=2",
    "query_empty_value": "https://" + a.HOST + "/a?token=&page=2",
    "query_name_only": "https://" + a.HOST + "/a?token",
    "mail": "person" + "@" + a.HOST,
    "git": "git" + "@" + a.HOST + ":team/repo.git",
    "image_digest": "web:1.25" + "@" + "sha256:" + "ab12" * 16,
    "image_digest_with_registry": a.HOST + ":5000/web" + "@" + "sha256:" + "ab12" * 16,
    "json_text_with_mail": '{"a":"b","mail":"person' + "@" + a.HOST + '"}',
    "time": "12:30",
    "empty": "",
    "marks_only": "?&;=#//@",
    "number": 4711,
    "none": None,
    "true": True,
    "bytes": b"reader",
}


@pytest.mark.parametrize("form", sorted(_WITH_SECRET))
def test_each_form_is_found_and_replaced(form: str) -> None:
    text = _WITH_SECRET[form]

    shown, found = hide_address_secrets(text)

    assert holds_address_secret(text)
    assert found
    assert a.VALUE not in shown
    assert _M in shown
    assert a.HOST in shown


@pytest.mark.parametrize("form", sorted(_WITH_SECRET))
def test_a_replaced_text_holds_no_secret_part_and_stays_as_it_is(form: str) -> None:
    shown, _ = hide_address_secrets(_WITH_SECRET[form])

    assert not holds_address_secret(shown)
    assert hide_address_secrets(shown) == (shown, False)


@pytest.mark.parametrize("form", sorted(_NO_SECRET))
def test_a_value_with_no_secret_part_comes_back_as_it_is(form: str) -> None:
    value = _NO_SECRET[form]

    shown, found = hide_address_secrets(value)

    assert not holds_address_secret(value)
    assert not found
    assert shown is value


def test_only_the_secret_part_is_replaced() -> None:
    assert hide_address_secrets(a.with_login())[0] == a.with_login().replace(_LOGIN, _M)
    assert hide_address_secrets(a.with_login(scheme=None, slashes=False))[0] == (
        _M + "@" + a.HOST + "/a/index"
    )
    assert hide_address_secrets(a.with_query("token", separator=";"))[0] == (
        a.with_query("token", separator=";").replace(a.VALUE, _M)
    )


def test_values_and_keys_are_read_at_any_depth() -> None:
    tree = {
        "name": "web",
        "items": [{"links": ("plain", a.with_login())}, 7, None],
        "routes": {a.with_login(scheme=None): {"deep": [[a.with_query("sig")]]}},
        3: "three",
    }

    shown, found = hide_address_secrets(tree)

    assert found
    assert holds_address_secret(tree)
    assert a.VALUE not in repr(shown)
    assert shown["name"] == "web"
    assert shown["items"][1:] == [7, None]
    assert shown[3] == "three"
    assert a.VALUE in repr(tree)


@pytest.mark.parametrize(
    "tree",
    [{}, [], {"a": {"b": [1, 2.5, None, True, "plain"]}}, {"mail": "person" + "@" + a.HOST}],
    ids=["empty_map", "empty_list", "no_address", "mail"],
)
def test_a_tree_with_no_secret_part_comes_back_as_the_same_object(tree: Any) -> None:
    shown, found = hide_address_secrets(tree)

    assert not found
    assert shown is tree
    assert not holds_address_secret(tree)


def test_a_long_text_is_read_in_step_with_its_length() -> None:
    texts = [
        "//" * 200_000 + "a:b@",
        "a:b@" * 200_000,
        "?#" * 200_000 + "//",
        "a" * 400_000 + "//" + "b" * 400_000 + "//",
        "x?" + "a=1;" * 20_000,
    ]

    start = time.monotonic()
    for text in texts:
        holds_address_secret(text)

    assert time.monotonic() - start < 10


def test_the_card_echo_hides_the_address_and_the_other_fields_stay() -> None:
    params = {"source_address": a.with_login(scheme=None, slashes=False), "name": "web"}
    card = {
        "op_class": "write",
        "params_echo": dict(params),
        "preview": {"params_echo": dict(params), "user": {"id": "f:directory-7:p@" + a.HOST}},
    }

    shown = card_without_secret_inputs(
        card, op_id="example.none", params=params, resume_parent=None
    )

    hidden = {"source_address": _M + "@" + a.HOST + "/a/index", "name": "web"}
    assert shown == {
        "op_class": "write",
        "params_echo": hidden,
        "preview": {"params_echo": hidden, "user": {"id": "f:directory-7:p@" + a.HOST}},
    }
    assert card["params_echo"] == params


def test_a_card_text_that_repeats_an_input_of_the_parent_is_shown_hidden() -> None:
    link = a.with_query("sig")
    parent = {"op_id": "example.parent", "params": {"vm": "vm-1"}, "state": {"link": link}}
    card = {"preview": {"note": "reads " + link, link: 1, "count": 2}, "safety_level": "caution"}

    shown = card_without_secret_inputs(card, op_id="example.none", params={}, resume_parent=parent)

    assert a.VALUE not in repr(shown)
    assert shown["preview"]["count"] == 2
    assert shown["safety_level"] == "caution"


@pytest.mark.parametrize("card", [{}, {"params_echo": None}, {"preview": "text"}, {"preview": {}}])
def test_a_card_with_no_echo_and_no_input_comes_back_equal(card: dict[str, Any]) -> None:
    assert (
        card_without_secret_inputs(card, op_id="example.none", params=None, resume_parent=None)
        == card
    )
