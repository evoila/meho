# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The redaction engine walks a payload one time and runs every rule at each text.

These tests pin that one walk gives the same redacted payload and the same
manifest, in the same order, as one walk per rule in policy order, for
nested maps, lists of texts read as rows, tuples and texts that more than
one rule changes. Shadow mode gives the same manifest and returns the
payload unchanged.
"""

from __future__ import annotations

from typing import Any

import pytest

from meho_backplane.redaction.engine import RedactionResult, redact
from meho_backplane.redaction.policy import RedactionPolicy
from meho_backplane.redaction.resolver import get_default_policy

# Fake values built from parts, so no secret scanner reads them as real.
_JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiJ0ZXN0In0" + ".c2lnbmF0dXJlLXBhcnQ"
_BEARER = "Bearer " + "abcdefghijklmnop" + "qrstuvwxyz012345"
_URL = "https://admin:" + "not-a-real" + "-value@api.example/v1"


def _payload() -> dict[str, Any]:
    return {
        "items": [
            {"name": "a", "token": _JWT, "count": 3, "on": True, "none": None},
            {"name": "b", "header": f"Authorization: {_BEARER}", "url": _URL},
            ("tuple", _JWT),
        ],
        "rows": [
            "-----BEGIN " + "RSA PRIVATE KEY-----",
            "x" * 64,
            "-----END " + "RSA PRIVATE KEY-----",
        ],
        "both": f"{_URL} and {_JWT} and {_BEARER}",
        "one_row": [_JWT],
        "nested": {"deeper": {"list": [[_BEARER], {"k": _URL}], "empty": {}}},
        "plain": "nothing to hide",
    }


def _one_walk_per_rule(payload: object, policy: RedactionPolicy) -> RedactionResult:
    current = payload
    manifest: list[Any] = []
    for rule in policy.rules:
        result = redact(current, policy.model_copy(update={"rules": (rule,)}))
        current = result.redacted
        manifest.extend(result.manifest)
    return RedactionResult(redacted=current, manifest=tuple(manifest))


@pytest.mark.parametrize("mode", ["enforce", "shadow"])
def test_one_walk_matches_one_walk_per_rule(mode: str) -> None:
    policy = get_default_policy().model_copy(update={"mode": mode})

    result = redact(_payload(), policy)

    expected = _one_walk_per_rule(_payload(), get_default_policy())
    assert result.manifest == expected.manifest
    if mode == "enforce":
        assert result.redacted == expected.redacted
    else:
        unchanged = _payload()
        unchanged["items"][2] = list(unchanged["items"][2])
        assert result.redacted == unchanged
    assert len({entry.rule for entry in result.manifest}) > 1


def test_manifest_lists_the_entries_of_each_rule_in_policy_order() -> None:
    policy = get_default_policy()

    result = redact(_payload(), policy)

    order = [rule.name for rule in policy.rules]
    positions = [order.index(entry.rule) for entry in result.manifest]
    assert positions == sorted(positions)
