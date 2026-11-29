# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The approval card of ``k8s.apply`` walks each node of a manifest a fixed number of times.

The card copy of the manifest passes the shared redaction, whose engine
walks the copy. These tests pin:

* the walk of the engine runs at most a small, fixed number of times per
  map of the manifest, for a manifest of many small maps, at two sizes;
* the card of a normal large manifest is the same as when each redaction
  rule walks the copy on its own: the same values are hidden.

No test here measures time or memory: the walk is counted.
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from meho_backplane.connectors.kubernetes.ops_write_preview import (
    apply_manifest_echo,
    apply_run_commands,
)
from meho_backplane.operations import _preview
from meho_backplane.redaction import engine, middleware
from meho_backplane.redaction.engine import RedactionResult
from meho_backplane.redaction.policy import RedactionPolicy

#: The most walk calls one map of the manifest may cost the card's
#: manifest echo: one for the map itself, one for the list entry around it,
#: and room for the few fixed parts of the document.
_CALLS_PER_MAP = 3

# Fake values built from parts, so no secret scanner reads them as real.
_JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiJ0ZXN0In0" + ".c2lnbmF0dXJlLXBhcnQ"
_BEARER = "Bearer " + "abcdefghijklmnop" + "qrstuvwxyz012345"
_URL = "postgres://app:" + "not-a-real" + "-value@db.example:5432/app"
_PEM_ROWS = [
    "-----BEGIN " + "RSA PRIVATE KEY-----",
    "MIIEow" + "IBAAKCAQEA" + "x" * 40,
    "y" * 48,
    "-----END " + "RSA PRIVATE KEY-----",
]


def _redactor() -> Callable[[list[dict[str, Any]]], list[dict[str, Any]]]:
    ctx = SimpleNamespace(
        operator=SimpleNamespace(tenant_id=uuid.UUID("00000000-0000-0000-0000-00000000a0a2")),
        connector_id="kubernetes",
        descriptor=SimpleNamespace(op_id="k8s.apply"),
    )
    return _preview._k8s_apply_redactor(ctx)  # type: ignore[arg-type]


def _small_maps_manifest(count: int) -> str:
    maps = ", ".join("{}" for _ in range(count))
    return f"apiVersion: v1\nkind: ConfigMap\nmetadata: {{name: many-maps}}\nextra: [{maps}]\n"


@pytest.mark.parametrize("count", [200, 2000])
def test_card_walks_each_small_map_a_fixed_number_of_times(
    count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    walk = engine._walk_and_apply

    @functools.wraps(walk)
    def counting_walk(*args: Any, **kwargs: Any) -> object:
        nonlocal calls
        calls += 1
        return walk(*args, **kwargs)

    monkeypatch.setattr(engine, "_walk_and_apply", counting_walk)

    echo = apply_manifest_echo(_small_maps_manifest(count), redact=_redactor())

    assert echo[0]["extra"] == [{}] * count
    assert calls <= _CALLS_PER_MAP * count


def _redact_one_rule_at_a_time(payload: object, policy: RedactionPolicy, **labels: Any) -> Any:
    """The engine's result when each rule walks the whole payload on its own, in policy order."""
    current = payload
    manifest: list[Any] = []
    for rule in policy.rules:
        result = engine.redact(current, policy.model_copy(update={"rules": (rule,)}), **labels)
        current = result.redacted
        manifest.extend(result.manifest)
    return RedactionResult(redacted=current, manifest=tuple(manifest))


def _deployment(index: int) -> dict[str, Any]:
    container = {
        "name": f"app-{index}",
        "image": f"registry.example/app:{index}",
        "command": ["sh", "-c", f"run --token {_JWT}"],
        "args": ["--db", _URL],
        "env": [
            {"name": "LOG_LEVEL", "value": "info"},
            {"name": "API_TOKEN", "value": _BEARER},
        ],
        "ports": [{"containerPort": 8080 + index}],
    }
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": f"web-{index}",
            "namespace": "shop",
            "labels": {"app": f"web-{index}", "tier": "front"},
            "annotations": {"note": f"called with {_BEARER}", "owner": "team-a"},
        },
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": {"app": f"web-{index}"}},
            "template": {
                "metadata": {"labels": {"app": f"web-{index}"}},
                "spec": {"containers": [container], "volumes": [{"name": "tmp", "emptyDir": {}}]},
            },
        },
    }


def _large_manifest() -> str:
    docs: list[dict[str, Any]] = [_deployment(index) for index in range(40)]
    docs.append(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "settings", "namespace": "shop"},
            "data": {
                "dsn": _URL,
                "auth": f"Authorization: {_BEARER}",
                "jwt": _JWT,
                "plain": "hello",
            },
            "rows": _PEM_ROWS,
        }
    )
    docs.append(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "db", "namespace": "shop"},
            "stringData": {"password": "not-a-real" + "-value"},
        }
    )
    return yaml.safe_dump_all(docs, sort_keys=False)


def test_card_of_a_large_manifest_hides_the_same_values_as_one_walk_per_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = _large_manifest()
    redactor = _redactor()
    card = (
        apply_manifest_echo(manifest, redact=redactor),
        apply_run_commands(manifest, redact=redactor),
    )

    monkeypatch.setattr(middleware, "redact", _redact_one_rule_at_a_time)
    reference = (
        apply_manifest_echo(manifest, redact=redactor),
        apply_run_commands(manifest, redact=redactor),
    )

    assert card == reference
    shown = repr(card)
    assert _JWT not in shown
    assert _BEARER not in shown
    assert "[REDACTED:" in shown
