# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The error text of a call shows no secret value that the call sent.

Every test runs the real dispatch against a stand-in vendor and reads the
answer and the stored audit row. All values are made up at run time and are
not secret-shaped, so only the search by value can hide them.
"""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

import pytest

from meho_backplane.connectors._shared import vault_creds
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.operations import _vendor_text, reset_dispatcher_caches
from meho_backplane.redaction import call_secrets
from meho_backplane.redaction.call_secrets import (
    CALL_SECRET_MARKER,
    CallSecrets,
    call_secrets_scope,
    collect_param_secret_values,
    scrub_call_secrets,
    scrub_call_secrets_tree,
)
from tests._call_secret_dispatch import (
    READ_OP,
    WRITE_OP,
    http_error,
    required_settings_env,
    reset_module_state,
    run_dispatch,
)

__all__ = ["required_settings_env", "reset_module_state"]

_SECRET = "quokka-" + "7781-zebra-pass"
_PUT_OP = "PUT:/api/v1/accounts"
_TYPED_OP = "echodemo.account.update"
_STEPS_OP = "echodemo.account.steps"


def _forms(value: str) -> dict[str, str]:
    return {
        "json": json.dumps(value)[1:-1],
        "percent": urllib.parse.quote(value, safe=""),
        "percent-lower": re.sub(
            r"%[0-9A-F]{2}", lambda hit: hit.group().lower(), urllib.parse.quote(value, safe="")
        ),
        "base64": base64.b64encode(value.encode()).decode(),
    }


def _everything(result: Any, row: Any) -> str:
    return result.model_dump_json() + json.dumps(
        {"payload": row.payload, "raw_payload": row.raw_payload}, default=str
    )


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail: Callable[[], Any],
    params: dict[str, Any],
    op_id: str = WRITE_OP,
    schema: dict[str, Any] | None = None,
) -> tuple[Any, Any, str]:
    result, row = await run_dispatch(
        monkeypatch, op_id=op_id, behave=fail, params=params, schema=schema
    )
    assert result.status == "error"
    return result, row, _everything(result, row)


def _three_fields(value: str) -> dict[str, Any]:
    return {
        "message": f"the value {value} is not allowed",
        "detail": f"rejected: {value}",
        "errors": [{"field": "x", "reason": value}],
    }


def _fails_with(status: int, body: Any) -> Callable[[], Any]:
    return lambda: http_error(status, body)


# ---------------------------------------------------------------------------
# A1: ingested reads and writes, the secret in four places, three answers
# ---------------------------------------------------------------------------

_PLACES: list[tuple[str, str, dict[str, Any], dict[str, Any] | None]] = [
    ("post-flat", "POST:/api/v1/accounts", {"password": _SECRET}, None),
    ("put-nested", "PUT:/api/v1/accounts", {"body": {"auth": {"password": _SECRET}}}, None),
    (
        "patch-marked",
        "PATCH:/api/v1/accounts",
        {"admin_password": _SECRET},
        {
            "type": "object",
            "properties": {"admin_password": {"type": "string", "format": "password"}},
        },
    ),
    ("get-query", READ_OP, {"api_key": _SECRET}, None),
]
_ANSWERS: list[tuple[str, Callable[[], Any]]] = [
    ("403-json", _fails_with(403, _three_fields(_SECRET))),
    ("400-json", _fails_with(400, _three_fields(_SECRET))),
    ("403-text", _fails_with(403, f"Forbidden: {_SECRET} is wrong")),
]


async def test_a1_a_422_validation_message_shows_the_value_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {
        "message": "Validation Failed",
        "errors": [{"field": "password", "code": "invalid", "message": f"{_SECRET} is too common"}],
    }
    result, row, text = await _run(
        monkeypatch, fail=_fails_with(422, body), params={"password": _SECRET}
    )
    marked = f"{CALL_SECRET_MARKER} is too common"
    assert result.extras["validation_errors"][0]["message"] == marked
    assert row.payload["error"]["validation_errors"][0]["message"] == marked
    assert _SECRET not in text


@pytest.mark.parametrize(
    ("op_id", "params", "schema"), [p[1:] for p in _PLACES], ids=[p[0] for p in _PLACES]
)
@pytest.mark.parametrize("fail", [a[1] for a in _ANSWERS], ids=[a[0] for a in _ANSWERS])
async def test_a1_ingested_error_shows_the_value_nowhere(
    monkeypatch: pytest.MonkeyPatch,
    op_id: str,
    params: dict[str, Any],
    schema: dict[str, Any] | None,
    fail: Callable[[], Any],
) -> None:
    result, _row, text = await _run(
        monkeypatch, fail=fail, params=params, op_id=op_id, schema=schema
    )
    assert _SECRET not in text
    assert CALL_SECRET_MARKER in text
    assert result.extras["error_code"] in {"connector_http_403", "connector_error"}


_UNDER_A_SECRET_NAME: dict[str, dict[str, Any]] = {
    "list": {"passwords": [_SECRET]},
    "licence-key-list": {"license_keys": [_SECRET]},
    "credential-entries": {"credentials": [{"type": "password", "value": _SECRET}]},
    "name-value-pair": {"settings": [{"name": "PASSWORD", "value": _SECRET}]},
    "snmp-community": {"snmp": {"version": "v2c", "community": _SECRET}},
}


@pytest.mark.parametrize(
    "params", list(_UNDER_A_SECRET_NAME.values()), ids=list(_UNDER_A_SECRET_NAME)
)
async def test_a1_every_value_under_a_secret_name_is_hidden(
    monkeypatch: pytest.MonkeyPatch, params: dict[str, Any]
) -> None:
    assert _SECRET in collect_param_secret_values(params)
    _result, _row, text = await _run(
        monkeypatch, fail=_fails_with(403, f"Forbidden: {_SECRET} is wrong"), params=params
    )
    assert _SECRET not in text


def test_a1_true_and_false_are_never_values() -> None:
    assert collect_param_secret_values({"password": True, "secrets": [False, True]}) == set()


# ---------------------------------------------------------------------------
# A2: a typed operation with the same answers
# ---------------------------------------------------------------------------

_typed_answer: list[Callable[[], Any]] = []


async def _typed_fails(operator: Any, target: Any, params: dict[str, Any]) -> Any:
    del operator, target, params
    raise _typed_answer[0]()


@pytest.mark.parametrize("fail", [a[1] for a in _ANSWERS], ids=[a[0] for a in _ANSWERS])
async def test_a2_typed_error_shows_the_value_nowhere(
    monkeypatch: pytest.MonkeyPatch, fail: Callable[[], Any]
) -> None:
    monkeypatch.setattr(f"{__name__}._typed_answer", [fail])
    result, row = await run_dispatch(
        monkeypatch,
        op_id=_TYPED_OP,
        behave=lambda: None,
        params={"password": _SECRET},
        source_kind="typed",
        handler_ref=f"{__name__}._typed_fails",
    )
    assert result.status == "error"
    text = _everything(result, row)
    assert _SECRET not in text
    assert CALL_SECRET_MARKER in text


# ---------------------------------------------------------------------------
# A3: the vendor repeats the value JSON-escaped, percent-encoded and as base64
# ---------------------------------------------------------------------------

_ODD = 'quo"te\\back/slash ' + "Zx9"


@pytest.mark.parametrize("form", ["json", "percent", "percent-lower", "base64"])
async def test_a3_each_form_of_the_value_is_hidden(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    shown = _forms(_ODD)[form]
    _result, _row, text = await _run(
        monkeypatch,
        fail=_fails_with(403, f"Forbidden: <{shown}> is wrong"),
        params={"password": _ODD},
    )
    assert shown not in text
    assert f"<{CALL_SECRET_MARKER}>" in text


# ---------------------------------------------------------------------------
# A4: odd values
# ---------------------------------------------------------------------------

_ODD_VALUES = {
    "4-chars": "q7Zk",
    "5000-chars": "w8" * 2500,
    "quote": 'pa"ss-Qw1',
    "backslash": "pa\\ss-Qw2",
    "line-break": "pa\nss-Qw3",
    "non-english": "pässwörd-日本語-ключ",
    "common-word": "password",
}


@pytest.mark.parametrize("value", list(_ODD_VALUES.values()), ids=list(_ODD_VALUES))
async def test_a4_odd_values_are_hidden(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _result, _row, text = await _run(
        monkeypatch,
        fail=_fails_with(403, {"message": f"bad value <{value}> here"}),
        params={"password": value},
    )
    assert f"<{CALL_SECRET_MARKER}>" in text
    assert f"<{_forms(value)['json']}>" not in text


async def test_a4_text_shaped_like_a_mark_is_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    _result, _row, text = await _run(
        monkeypatch,
        fail=_fails_with(403, {"message": f"rejected [REDACTED:{_SECRET}]"}),
        params={"password": _SECRET},
    )
    assert _SECRET not in text


async def test_a4_a_value_that_ends_in_a_space_is_found_before_the_trim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = "Zq8-made-up-pw "
    result, row, text = await _run(
        monkeypatch, fail=_fails_with(403, f"denied: {value}"), params={"password": value}
    )
    assert result.extras["upstream_message"] == f"denied: {CALL_SECRET_MARKER}"
    assert row.payload["error"]["upstream_message"] == f"denied: {CALL_SECRET_MARKER}"
    assert value.strip() not in text


async def test_a4_a_value_of_three_characters_is_not_searched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _row, text = await _run(
        monkeypatch,
        fail=_fails_with(403, {"message": "bad value <k7Q> here"}),
        params={"password": "k7Q"},
    )
    assert result.extras["upstream_message"] == "bad value <k7Q> here"
    assert CALL_SECRET_MARKER not in text


# ---------------------------------------------------------------------------
# A5: two values, one a part of the other
# ---------------------------------------------------------------------------


async def test_a5_a_value_inside_another_leaves_no_part(monkeypatch: pytest.MonkeyPatch) -> None:
    short, long = "hunter2-Kq", "xx-hunter2-Kq-yy"
    result, _row, _text = await _run(
        monkeypatch,
        fail=_fails_with(403, {"message": f"a {long} b {short} c"}),
        params={"password": short, "new_password": long},
    )
    marker = CALL_SECRET_MARKER
    assert result.extras["upstream_message"] == f"a {marker} b {marker} c"


# ---------------------------------------------------------------------------
# A6: an answer with no secret value is the same as with no secret at all
# ---------------------------------------------------------------------------


def _fields(result: Any, row: Any) -> dict[str, Any]:
    payload = dict(row.payload)
    for key in ("params_hash", "op_id"):
        payload.pop(key, None)
    return {
        "error": result.error,
        "extras": dict(result.extras),
        "result": result.result,
        "delivery": result.delivery,
        "row": payload,
    }


async def test_a6_an_answer_without_the_value_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fail = _fails_with(400, _three_fields("some-public-text"))
    with_secret = await run_dispatch(
        monkeypatch, op_id=WRITE_OP, behave=fail, params={"password": _SECRET}
    )
    reset_dispatcher_caches()
    clear_registry()
    without = await run_dispatch(monkeypatch, op_id=_PUT_OP, behave=fail, params={"name": "a"})
    assert _fields(*with_secret) == _fields(*without)
    assert "some-public-text" in with_secret[0].extras["upstream_message"]


# ---------------------------------------------------------------------------
# A7: a call with no secret at all does no extra work
# ---------------------------------------------------------------------------


async def test_a7_a_call_without_a_secret_does_no_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real_forms, real_scrub = call_secrets._forms_of, CallSecrets.scrub
    real_marker = _vendor_text._first_marker

    def counted_forms(value: str) -> set[str]:
        calls.append("forms")
        return real_forms(value)

    def counted_scrub(self: CallSecrets, text: str) -> str:
        calls.append("scrub")
        return real_scrub(self, text)

    def counted_marker(error: str) -> tuple[int, str] | None:
        calls.append("marker")
        return real_marker(error)

    monkeypatch.setattr(call_secrets, "_forms_of", counted_forms)
    monkeypatch.setattr(CallSecrets, "scrub", counted_scrub)
    monkeypatch.setattr(_vendor_text, "_first_marker", counted_marker)
    await _run(
        monkeypatch,
        fail=_fails_with(403, _three_fields("some-public-text")),
        params={"name": "plain-name"},
    )
    assert calls == []
    tree = {"a": ["b", {"c": "d"}]}
    with call_secrets_scope({"name": "plain-name"}):
        assert scrub_call_secrets_tree(tree) is tree
        assert scrub_call_secrets("text") == "text"
    assert calls == []


# ---------------------------------------------------------------------------
# A8: a password that is a common word keeps MEHO's code and message fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("word", ["message", "error", "Bearer"])
async def test_a8_a_common_word_keeps_the_code_and_message_fields(
    monkeypatch: pytest.MonkeyPatch, word: str
) -> None:
    result, row, _text = await _run(
        monkeypatch,
        fail=_fails_with(403, {"message": f"the {word} was refused"}),
        params={"password": word},
    )
    assert result.extras["error_code"] == "connector_http_403"
    assert row.payload["error"]["error_code"] == "connector_http_403"
    assert result.extras["upstream_message"] == f"the {CALL_SECRET_MARKER} was refused"
    head = result.error.split(" Upstream said: ")[0]
    assert head.startswith("connector_http_403: the upstream returned HTTP 403")
    assert "extras.upstream_message" in head


# ---------------------------------------------------------------------------
# A9: a value that holds ?token= leaves no part
# ---------------------------------------------------------------------------


async def test_a9_a_value_with_a_token_query_leaves_no_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = "Kv7?token=" + "Wq3-made-Up"
    _result, _row, text = await _run(
        monkeypatch,
        fail=_fails_with(403, f"denied https://appliance.example.test/x?a={value} now"),
        params={"password": value},
    )
    assert "Kv7" not in text
    assert "Wq3-made-Up" not in text


# ---------------------------------------------------------------------------
# A10: a long text with the value is done in under 50 ms
# ---------------------------------------------------------------------------


def test_a10_a_long_text_is_searched_in_under_50_ms() -> None:
    text = ("lorem ipsum dolor " * 6000)[:50_000] + _SECRET + ("sit amet " * 6000)[:50_000]
    assert len(text) >= 100_000
    with call_secrets_scope({"password": _SECRET, "token": "second-made-up-value"}):
        scrub_call_secrets("warm up")
        best = min(_timed(text) for _ in range(3))
        assert _SECRET not in scrub_call_secrets(text)
    assert best < 0.05


def _timed(text: str) -> float:
    started = time.perf_counter()
    scrub_call_secrets(text)
    return time.perf_counter() - started


@pytest.mark.parametrize("at", [2040, 99_990], ids=["across-the-cut", "at-the-end"])
async def test_a10_a_long_vendor_text_leaves_no_part(
    monkeypatch: pytest.MonkeyPatch, at: int
) -> None:
    value = "Qz8Wv3" + "Kp9Lm2Xj"
    text = ("x" * at + value).ljust(100_000, "y")
    result, _row, everything = await _run(
        monkeypatch, fail=_fails_with(403, text), params={"password": value}
    )
    for start in range(len(value) - 3):
        assert value[start : start + 4] not in everything
    assert result.extras["upstream_message"].endswith("...<truncated>")


# ---------------------------------------------------------------------------
# A11: two passwords, one equal to a vendor field name
# ---------------------------------------------------------------------------


async def test_a11_two_passwords_one_a_field_name_are_both_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _result, _row, text = await _run(
        monkeypatch,
        fail=_fails_with(400, {"detail": f"bad {_SECRET}", "code": 7}),
        params={"password": "detail", "new_password": _SECRET},
    )
    assert _SECRET not in text
    assert '"detail' not in text.replace('\\"', '"').replace('"', '"')


_OTHER = "other-made-up-" + "cred-42"


@pytest.mark.parametrize(
    ("params", "fail"),
    [
        ({"password": "password"}, _fails_with(400, {"password": _OTHER})),
        ({"password": "token"}, _fails_with(403, f"bad token={_OTHER}")),
    ],
    ids=["json-field-name", "text-label"],
)
async def test_a11_a_value_that_is_a_name_leaves_the_other_credential_hidden(
    monkeypatch: pytest.MonkeyPatch, params: dict[str, Any], fail: Callable[[], Any]
) -> None:
    _result, _row, text = await _run(monkeypatch, fail=fail, params=params)
    assert _OTHER not in text


# ---------------------------------------------------------------------------
# A12: a value read from the secret store for the call
# ---------------------------------------------------------------------------


class _StoreBackend:
    async def load_secret_data(self, ref: str, operator: Any, **kwargs: Any) -> dict[str, object]:
        del ref, operator, kwargs
        return {"username": "service-account-user", "password": _SECRET + "\n"}


async def _logs_in_then_fails(operator: Any, target: Any, params: dict[str, Any]) -> Any:
    del params
    target.secret_ref = "made-up/targets/appliance-a"
    creds = await vault_creds.load_basic_credentials(target, operator)
    raise http_error(403, {"message": f"login {creds['password']} refused"})


async def test_a12_a_value_read_from_the_store_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vault_creds, "resolve_credential_backend", lambda kind: _StoreBackend())
    result, row = await run_dispatch(
        monkeypatch,
        op_id=_TYPED_OP,
        behave=lambda: None,
        params={"name": "plain-name"},
        source_kind="typed",
        handler_ref=f"{__name__}._logs_in_then_fails",
    )
    assert result.status == "error"
    assert result.extras["upstream_message"] == f"login {CALL_SECRET_MARKER} refused"
    assert _SECRET not in _everything(result, row)


def test_a12_true_and_false_from_the_store_are_not_values() -> None:
    with call_secrets_scope({}):
        vault_creds._note_secret_fields({"bind_secret_id": True, "secret_id": "made-up-value-123"})
        assert scrub_call_secrets("True made-up-value-123") == f"True {CALL_SECRET_MARKER}"


# ---------------------------------------------------------------------------
# A13: a multi-step operation's error keeps its field names and MEHO's fields
# ---------------------------------------------------------------------------


async def _failing_steps(operator: Any, target: Any, params: dict[str, Any]) -> Any:
    del operator, target
    value = params["password"]
    return {
        "status": "create_error",
        value: "a key named like the value",
        "vendor": {"detail": f"refused {value}", "error_code": value},
        "issues": [
            {"severity": "warning", "message": "first a warning"},
            {"severity": "error", "message": "the step broke"},
        ],
    }


async def test_a13_a_multi_step_error_keeps_names_and_meho_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = "error"
    result, row = await run_dispatch(
        monkeypatch,
        op_id=_STEPS_OP,
        behave=lambda: None,
        params={"password": value},
        source_kind="composite",
        handler_ref=f"{__name__}._failing_steps",
    )
    assert result.status == "error"
    assert result.extras["error_code"] == "create_error"
    assert result.error == "create_error: the step broke"
    assert row.payload["error"]["error_code"] == "create_error"
    envelope = result.result
    assert set(envelope) == {"status", value, "vendor", "issues"}
    assert envelope["vendor"] == {
        "detail": f"refused {CALL_SECRET_MARKER}",
        "error_code": CALL_SECRET_MARKER,
    }
    assert envelope["issues"][1] == {"severity": "error", "message": "the step broke"}


async def _steps_echo_the_value(operator: Any, target: Any, params: dict[str, Any]) -> Any:
    del operator, target
    value = params["password"]
    return {
        "status": "create_error",
        "detail": f"denied https://appliance.example.test/x?a={value} now",
        "issues": [{"severity": "error", "message": f"the vendor said: {value} is wrong"}],
    }


async def _run_steps(monkeypatch: pytest.MonkeyPatch, value: str) -> tuple[Any, Any, str]:
    result, row = await run_dispatch(
        monkeypatch,
        op_id=_STEPS_OP,
        behave=lambda: None,
        params={"password": value},
        source_kind="composite",
        handler_ref=f"{__name__}._steps_echo_the_value",
    )
    assert result.status == "error"
    assert result.extras["error_code"] == "create_error"
    return result, row, _everything(result, row)


async def test_a13_vendor_text_in_an_issue_message_is_searched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _row, text = await _run_steps(monkeypatch, _SECRET)
    assert result.result["issues"][0] == {
        "severity": "error",
        "message": f"the vendor said: {CALL_SECRET_MARKER} is wrong",
    }
    assert result.error == f"create_error: the vendor said: {CALL_SECRET_MARKER} is wrong"
    assert _SECRET not in text


async def test_a9_a_multi_step_error_with_a_token_query_leaves_no_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _result, _row, text = await _run_steps(monkeypatch, "Kv7?token=" + "Wq3-made-Up")
    assert "Kv7" not in text
    assert "Wq3-made-Up" not in text
