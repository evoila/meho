# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for JSON object-key redaction and nested upload-shape checks in session_store."""

from __future__ import annotations

import json

from meho_backplane.session_store.secret_check import check_part


def _aws_key(suffix: str) -> str:
    return "AKIA" + "IOSFODNN7EXA" + suffix


def _gh_token(suffix: str) -> str:
    return "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6" + suffix


def test_json_object_key_with_vendor_token_is_redacted() -> None:
    """A vendor token used as a JSON object key is replaced without holding back clean values."""
    key_tok = _aws_key("MPLE")
    line = json.dumps({key_tok: 42, "status": "ok"}).encode("utf-8") + b"\n"

    checked = check_part(line)
    assert checked.unclear_reasons == ()
    assert key_tok.encode("utf-8") not in checked.content
    parsed = json.loads(checked.content.decode("utf-8"))
    assert parsed == {"[REDACTED:vendor_token]": 42, "status": "ok"}


def test_colliding_redacted_json_keys_are_held_back() -> None:
    """Two distinct secret keys that collapse to the same marker mark the part unclear."""
    tok1 = _aws_key("AA11")
    tok2 = _aws_key("BB22")
    line = json.dumps({tok1: 1, tok2: 2}).encode("utf-8") + b"\n"

    checked = check_part(line)
    assert "possible_secret" in checked.unclear_reasons
    assert tok1.encode("utf-8") not in checked.content
    assert tok2.encode("utf-8") not in checked.content


def test_nested_json_key_with_github_token_is_redacted() -> None:
    """A vendor token used as a nested JSON object key is also redacted."""
    tok = _gh_token("Q7r8")
    line = json.dumps({"counts": {tok: 3}}).encode("utf-8") + b"\n"

    checked = check_part(line)
    assert checked.unclear_reasons == ()
    assert tok.encode("utf-8") not in checked.content
    assert json.loads(checked.content.decode("utf-8")) == {"counts": {"[REDACTED:vendor_token]": 3}}


def test_secret_shapes_in_lists_objects_pairs_and_snmp_are_held_back() -> None:
    """Lists/objects under secret names, name/value pairs, and SNMP communities are held back."""
    secret_val = "madeup-" + "secret-val-991"
    held_cases = [
        {"credentials": [secret_val]},
        {"credentials": {"raw": secret_val}},
        {"settings": [{"name": "PASSWORD", "value": secret_val}]},
        {"settings": [{"name": "community", "value": secret_val}]},
        {"snmp": {"version": "v2c", "community": secret_val}},
        {"snmp_version": "v2c", "community": secret_val},
    ]
    for payload in held_cases:
        line = json.dumps(payload).encode("utf-8") + b"\n"
        checked = check_part(line)
        assert "possible_secret" in checked.unclear_reasons, f"Expected unclear for {payload!r}"

    # Plain 'community' outside an SNMP context stays allowed.
    plain = json.dumps({"community": "neighborhood-group"}).encode("utf-8") + b"\n"
    assert check_part(plain).unclear_reasons == ()
