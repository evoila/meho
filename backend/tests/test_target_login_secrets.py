# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for ``redaction/target_secrets.py``: finding and keeping login secrets."""

from __future__ import annotations

import base64
import contextvars
import html
import json
import urllib.parse
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from meho_backplane.operations._errors.common import _TEXT_WITHHELD, _sanitize_free_text
from meho_backplane.operations._vendor_text import ERROR_TEXT_WITHHELD, redact_error_result
from meho_backplane.redaction import target_secrets as ts
from meho_backplane.redaction.call_secrets import (
    CallSecrets,
    CallSecretsIncompleteError,
    call_secrets_scope,
)
from meho_backplane.redaction.target_secrets import (
    LOGIN_SECRET_MARK as MARK,
)
from meho_backplane.redaction.target_secrets import (
    note_login_secrets,
    scrub_login_secrets,
    use_kept_login_secrets,
)

# Made up for these tests.
_USER = "svc-made-up"
_WORD = "Made-Up&Pa'ss/7731"


def _target(tenant: str = "a", target_id: str = "1", ref: str = "ref") -> Any:
    return SimpleNamespace(tenant_id=tenant, id=target_id, secret_ref=ref)


def _scrub(node: Any, **fields: object) -> Any:
    """Scrub *node* in a call that read *fields* from the secret store."""
    with call_secrets_scope({}):
        note_login_secrets(_target(), fields)
        return scrub_login_secrets(node)


def _basic(user: str, word: str) -> str:
    return base64.b64encode(f"{user}:{word}".encode()).decode()


@pytest.mark.parametrize(
    "form",
    [
        _WORD,
        json.dumps(_WORD)[1:-1],
        urllib.parse.quote(_WORD, safe=""),
        html.escape(_WORD),
        html.escape(_WORD).replace("&#x27;", "&#39;"),
        base64.b64encode(_WORD.encode()).decode(),
        _basic(_USER, _WORD),
        _basic(_USER, _WORD).rstrip("="),
        urllib.parse.quote(_basic(_USER, _WORD), safe=""),
    ],
)
def test_each_form_is_replaced(form: str) -> None:
    text = f"before {form} after"
    scrubbed = _scrub(text, username=_USER, password=_WORD)
    assert scrubbed.startswith("before " + MARK)
    assert form not in scrubbed
    assert scrubbed.endswith(" after")


def test_client_id_and_secret_make_a_basic_text_too() -> None:
    text = "Basic " + _basic("my-client", _WORD)
    assert _scrub(text, client_id="my-client", client_secret=_WORD) == f"Basic {MARK}"


def test_a_stored_line_end_does_not_hide_the_match() -> None:
    text = f"{_WORD} and {_basic(_USER, _WORD)}"
    assert _scrub(text, username=_USER, password=_WORD + "\n") == f"{MARK} and {MARK}"


def test_a_short_secret_is_replaced_only_as_a_whole_word() -> None:
    text = "user admin, administrator, x_admin, 'admin'"
    assert _scrub(text, password="admin") == f"user {MARK}, administrator, x_admin, '{MARK}'"


@pytest.mark.parametrize("value", [None, "", "  \n", True, 12, ["x"], "abc"])
def test_values_that_are_no_usable_secret_change_nothing(value: object) -> None:
    node = {"a": "None True 12 x abc", "b": None, "c": 3}
    assert _scrub(node, username=_USER, password=value) == node


def test_the_user_name_and_plain_fields_stay() -> None:
    node = {"user": _USER, "region": "eu-central"}
    assert _scrub(node, username=_USER, region="eu-central", password=_WORD) == node


def test_keys_are_scrubbed_and_clashing_keys_all_stay() -> None:
    node = {"made-up-first": 1, MARK: 2, "made-up-second": 3}
    with call_secrets_scope({}):
        note_login_secrets(_target(), {"password": "made-up-first", "token": "made-up-second"})
        assert scrub_login_secrets(node) == {f"{MARK} (2)": 1, MARK: 2, f"{MARK} (3)": 3}


def test_a_secret_equal_to_a_secret_field_name_does_not_uncover_its_value() -> None:
    """The later redaction needs the name ``password`` to hide the other value."""
    scrubbed = _scrub({"password": "another-secret-value"}, password="password")
    assert scrubbed == {MARK: MARK}


def test_models_tuples_and_nested_values_are_scrubbed() -> None:
    class _Answer(BaseModel):
        note: str

    node = {"m": _Answer(note=_WORD), "t": (_WORD, 1), "n": [{"x": [f"a {_WORD}"]}]}
    assert _scrub(node, password=_WORD) == {
        "m": {"note": MARK},
        "t": [MARK, 1],
        "n": [{"x": [f"a {MARK}"]}],
    }


def test_a_shortened_error_text_keeps_no_part_of_the_secret() -> None:
    with call_secrets_scope({}):
        note_login_secrets(_target(), {"password": _WORD})
        text = _sanitize_free_text("x" * 95 + " " + _WORD, cap=100)
    assert _WORD[:4] not in text


def test_kept_secrets_belong_to_one_tenant_target_and_reference() -> None:
    note_login_secrets(_target(), {"password": _WORD})
    for other in (_target(tenant="b"), _target(target_id="2"), _target(ref="other")):
        with call_secrets_scope({}):
            use_kept_login_secrets(other)
            assert scrub_login_secrets(_WORD) == _WORD
    with call_secrets_scope({}):
        use_kept_login_secrets(_target())
        assert scrub_login_secrets(_WORD) == MARK
    # Outside a call nothing is known.
    assert scrub_login_secrets(_WORD) == _WORD


def test_a_target_without_an_id_is_covered_in_its_own_call_only() -> None:
    target = SimpleNamespace(name="no-id", secret_ref="ref")
    with call_secrets_scope({}):
        note_login_secrets(target, {"password": _WORD})
        assert scrub_login_secrets(_WORD) == MARK
    with call_secrets_scope({}):
        use_kept_login_secrets(target)
        use_kept_login_secrets(None)
        assert scrub_login_secrets(_WORD) == _WORD


def test_the_last_reads_stay_and_the_memory_has_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ts, "MAX_KEPT_TARGETS", 2)
    words = [f"made-up-word-{number}" for number in range(ts.MAX_KEPT_READS + 1)]
    for word in [*words, words[-1]]:  # the same read twice counts once
        note_login_secrets(_target(), {"password": word})
    with call_secrets_scope({}):
        use_kept_login_secrets(_target())
        assert [scrub_login_secrets(word) for word in words] == [words[0]] + [MARK] * 4

    note_login_secrets(_target(target_id="2"), {"password": _WORD})
    with call_secrets_scope({}):
        use_kept_login_secrets(_target())  # used again, so target 2 is the oldest
    note_login_secrets(_target(target_id="3"), {"password": _WORD})
    assert [key[1] for key in ts._kept] == ["1", "3"]


def test_unreadable_secrets_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from meho_backplane.connectors.schemas import OperationResult

    broken = CallSecrets()
    broken._incomplete = True
    result = OperationResult(
        status="error", op_id="x.y", error=f"bad {_WORD}", extras={"error_code": "e"}, duration_ms=1
    )
    with call_secrets_scope({}) as call:
        call.add_store_read(broken)
        with pytest.raises(CallSecretsIncompleteError):
            scrub_login_secrets({"a": _WORD})
        assert _sanitize_free_text(_WORD) == _TEXT_WITHHELD
        withheld = redact_error_result(result)
    assert withheld.error == ERROR_TEXT_WITHHELD
    assert withheld.extras == {"error_code": "e"}


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, "", 123, True],
)
def test_incomplete_secret_fails_closed_on_empty_and_non_text_answers(payload: Any) -> None:
    broken = CallSecrets()
    broken._incomplete = True
    with call_secrets_scope({}) as call:
        call.add_store_read(broken)
        with pytest.raises(CallSecretsIncompleteError):
            scrub_login_secrets(payload)


def test_incomplete_secret_fails_closed_on_handler_built_ok_result_without_strings() -> None:
    from meho_backplane.connectors.schemas import OperationResult

    broken = CallSecrets()
    broken._incomplete = True
    ok_empty = OperationResult(
        status="ok", op_id="x.y", result=None, error=None, extras={}, duration_ms=1
    )
    ok_list = OperationResult(
        status="ok", op_id="x.y", result=[], error=None, extras={}, duration_ms=1
    )
    with call_secrets_scope({}) as call:
        call.add_store_read(broken)
        with pytest.raises(CallSecretsIncompleteError):
            scrub_login_secrets(ok_empty)
        with pytest.raises(CallSecretsIncompleteError):
            scrub_login_secrets(ok_list)


def test_concurrent_login_secret_recorded_while_call_in_flight_is_scrubbed() -> None:
    target = _target()
    other_tenant = _target(tenant="b")
    with call_secrets_scope({}):
        # Call A starts before any login secret for ``target`` is cached.
        use_kept_login_secrets(target)
        # Sibling calls run in separate contexts and populate ``_kept`` while Call A is in flight.
        contextvars.Context().run(
            note_login_secrets, target, {"username": _USER, "password": _WORD}
        )
        contextvars.Context().run(
            note_login_secrets, other_tenant, {"password": "other-tenant-secret-9999"}
        )
        assert scrub_login_secrets(f"leaked {_WORD}") == f"leaked {MARK}"
        assert scrub_login_secrets("other-tenant-secret-9999") == "other-tenant-secret-9999"


def test_active_target_is_pinned_against_lru_eviction_while_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ts, "MAX_KEPT_TARGETS", 2)
    t1 = _target(target_id="1")
    with call_secrets_scope({}):
        use_kept_login_secrets(t1)
        # Sibling calls in separate contexts load t1's secret, then overflow MAX_KEPT_TARGETS.
        contextvars.Context().run(note_login_secrets, t1, {"password": _WORD})
        contextvars.Context().run(
            note_login_secrets, _target(target_id="2"), {"password": "other-secret-2222"}
        )
        contextvars.Context().run(
            note_login_secrets, _target(target_id="3"), {"password": "other-secret-3333"}
        )
        # t1 stayed pinned despite being oldest and exceeding MAX_KEPT_TARGETS.
        assert scrub_login_secrets(f"seen {_WORD}") == f"seen {MARK}"
    # After the call exits, pins are cleared and the LRU trims back to the cap.
    assert not ts._active_keys
    assert len(ts._kept) <= 2


def test_warm_secret_readers_restores_login_secret_after_lru_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid

    from meho_backplane.auth.operator import Operator, TenantRole
    from meho_backplane.connectors._shared.secret_readers import SecretReaders

    monkeypatch.setattr(ts, "MAX_KEPT_TARGETS", 2)
    tenant = uuid.UUID("00000000-0000-0000-0000-00000000a223")
    operator = Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant,
        tenant_role=TenantRole.OPERATOR,
    )
    readers = SecretReaders()
    t1 = _target(tenant=str(tenant), target_id="1")
    with call_secrets_scope({}):
        use_kept_login_secrets(t1)
        note_login_secrets(t1, {"username": _USER, "password": _WORD})
        readers.record(t1, operator)

    # Evict t1 from the global LRU by loading two other targets.
    note_login_secrets(_target(tenant=str(tenant), target_id="2"), {"password": "other-2222"})
    note_login_secrets(_target(tenant=str(tenant), target_id="3"), {"password": "other-3333"})
    assert ts._key(t1) not in ts._kept

    # A later call gets a SecretReaders cache hit without reading Vault again.
    with call_secrets_scope({}):
        use_kept_login_secrets(t1)
        assert readers.has_read(t1, operator) is True
        assert scrub_login_secrets(f"token {_WORD} {_basic(_USER, _WORD)}") == (
            f"token {MARK} {MARK}"
        )


def test_incomplete_secret_does_not_poison_kept_cache_after_secret_is_fixed() -> None:
    target = _target()
    # First read hits Python's integer-to-string safety bound -> incomplete read.
    with call_secrets_scope({}):
        use_kept_login_secrets(target)
        note_login_secrets(target, {"pin": 10**5000})
        with pytest.raises(CallSecretsIncompleteError):
            scrub_login_secrets({"ok": True})

    # Secret is fixed in the store; the next read succeeds and is not poisoned.
    with call_secrets_scope({}):
        use_kept_login_secrets(target)
        note_login_secrets(target, {"password": _WORD})
        assert scrub_login_secrets(f"fixed {_WORD}") == f"fixed {MARK}"

    # Subsequent cached call also succeeds and scrubs the fixed secret cleanly.
    with call_secrets_scope({}):
        use_kept_login_secrets(target)
        assert scrub_login_secrets(f"cached {_WORD}") == f"cached {MARK}"


def test_numeric_login_pair_is_scrubbed_and_bool_is_ignored() -> None:
    text = f"98765432 and {_USER}:98765432 and Basic {_basic(_USER, '98765432')}"
    assert _scrub(text, username=_USER, password=98765432) == f"{MARK} and {MARK} and Basic {MARK}"

    both_numeric = f"user 1001 pw 98765432 Basic {_basic('1001', '98765432')}"
    assert (
        _scrub(both_numeric, username=1001, password=98765432)
        == f"user 1001 pw {MARK} Basic {MARK}"
    )

    bool_text = f"True {_USER}:True {_basic(_USER, 'True')} {_basic('True', _WORD)}"
    assert _scrub(bool_text, username=_USER, password=True) == bool_text
    assert _scrub(f"True {_basic('True', _WORD)}", username=True, password=_WORD) == (
        f"True {_basic('True', _WORD)}"
    )
