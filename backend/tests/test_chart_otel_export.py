# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Chart values for the export of audit events (``otelExport``), and its docs.

* Empty (the default) renders nothing about the export.
* The token comes from a Secret only and needs an ``https://`` endpoint.
* The examples of ``docs/deploying.md`` render and open one collector only.

Skips the render tests where ``helm`` is absent unless ``MEHO_REQUIRE_HELM=1``.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from meho_backplane.otel_export.endpoint import check_bearer_token, check_endpoint
from tests.test_chart_network_policy_extra_egress import (
    _BASE_OVERRIDES,
    _CHART_DIR,
    _REPO_ROOT,
    _egress,
    _run,
)
from tests.test_chart_network_policy_extra_egress import pytestmark as _needs_helm

_ENDPOINT = "http://otel-collector.monitoring.svc:4318"
_DOC = (_REPO_ROOT / "docs" / "deploying.md").read_text(encoding="utf-8")
_RECIPES = ("splunk", "sentinel", "clickhouse")


def _render(*extra: str) -> list[dict[str, Any]]:
    result = _run(*extra)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _env(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The export variables of the backplane container and of its ConfigMap."""
    pod = next(
        d["spec"]["template"]["spec"]
        for d in docs
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "test-meho"
    )
    settings = next(d["data"] for d in docs if d["metadata"]["name"] == "test-meho-settings")
    found = {name: {"value": value} for name, value in settings.items()}
    found |= {env["name"]: env for env in pod["containers"][0]["env"]}
    return {name: value for name, value in found.items() if name.startswith("OTEL_")}


def _set(endpoint: object = _ENDPOINT, **token: object) -> tuple[str, str]:
    values: dict[str, object] = {"endpoint": endpoint}
    if token:
        values["bearerToken"] = token
    return ("--set-json", f"otelExport={json.dumps(values)}")


def _doc_block(marker: str) -> str:
    found = re.search(rf"<!-- {re.escape(marker)} -->\n```yaml\n(.*?)```", _DOC, re.DOTALL)
    assert found is not None, marker
    return found.group(1)


@_needs_helm
def test_the_default_render_has_no_export() -> None:
    assert _env(_render()) == {}


@_needs_helm
def test_the_endpoint_alone_turns_the_export_on_and_opens_no_network() -> None:
    assert _env(_render(*_set())) == {"OTEL_EXPORTER_OTLP_ENDPOINT": {"value": _ENDPOINT}}
    assert _egress(*_set()) == _egress()


@_needs_helm
def test_the_token_comes_from_the_named_secret() -> None:
    env = _env(_render(*_set("https://otel.example.com:4318", secretName="my-token")))
    assert env["OTEL_EXPORT_BEARER_TOKEN"] == {
        "name": "OTEL_EXPORT_BEARER_TOKEN",
        "valueFrom": {"secretKeyRef": {"name": "my-token", "key": "token"}},
    }


@_needs_helm
def test_an_upgrade_that_reuses_values_without_the_key_renders(tmp_path: Path) -> None:
    """``--reuse-values`` from an older release has no ``otelExport`` at all."""
    values = tmp_path / "old.yaml"
    values.write_text("otelExport: null\n", encoding="utf-8")
    assert _env(_render("-f", str(values))) == {}


@_needs_helm
@pytest.mark.parametrize(
    "endpoint",
    [
        "collector.test:4318",
        "ftp://collector.test",
        "http://",
        "http://:4318",
        "http://collector .test",
        "https://user:" + "made-up" + "@collector.test",
        "https://collector.test/?token=made-up",
        "https://collector.test/#made-up",
        4318,
        None,
    ],
)
def test_the_schema_refuses_a_wrong_endpoint(endpoint: object) -> None:
    if endpoint is None:
        # Helm drops a null, so the key falls back to the chart's default.
        assert _env(_render(*_set(None))) == {}
        return
    result = _run(*_set(endpoint))
    assert result.returncode != 0
    assert "otelExport" in result.stderr


@_needs_helm
@pytest.mark.parametrize(
    "values",
    [
        {"endpoint": _ENDPOINT, "bearerToken": {"secretName": "my-token"}},
        {"bearerToken": {"secretName": "my-token"}},
        {"endpoint": "https://c.test", "bearerToken": {"secretName": "a", "secretKey": ""}},
        {"endpoint": "https://c.test", "bearerToken": {"token": "made-up"}},
        {"endpoint": "https://c.test", "bearerToken": "made-up"},
        {"endpoint": "https://c.test", "headers": {"Authorization": "made-up"}},
        {"enabled": True},
    ],
    ids=["plain-http", "no-endpoint", "no-key", "plain-token", "text", "headers", "no-switch"],
)
def test_the_schema_refuses_an_unsafe_or_unknown_value(values: object) -> None:
    result = _run("--set-json", f"otelExport={json.dumps(values)}")
    assert result.returncode != 0
    assert "otelExport" in result.stderr


@_needs_helm
@pytest.mark.parametrize(
    ("marker", "peer"),
    [
        (
            "otel-egress-in-cluster",
            {
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}},
                "podSelector": {
                    "matchLabels": {"app.kubernetes.io/name": "opentelemetry-collector"}
                },
            },
        ),
        ("otel-egress-outside", {"ipBlock": {"cidr": "192.0.2.50/32"}}),
    ],
)
def test_the_examples_in_the_docs_open_one_collector_and_port(
    tmp_path: Path, marker: str, peer: dict[str, Any]
) -> None:
    values = tmp_path / "otel.yaml"
    values.write_text(_doc_block(marker), encoding="utf-8")
    default = _egress()
    added = [rule for rule in _egress("-f", str(values)) if rule not in default]
    assert added == [{"to": [peer], "ports": [{"port": 4318, "protocol": "TCP"}]}]
    # MEHO itself accepts the address and the token of the example.
    export = yaml.safe_load(_doc_block(marker))["otelExport"]
    token = "made-up" if "bearerToken" in export else ""
    check_bearer_token(token, check_endpoint(export["endpoint"]))


@_needs_helm
def test_the_chart_linter_accepts_the_export() -> None:
    result = subprocess.run(
        ["helm", "lint", str(_CHART_DIR), *_BASE_OVERRIDES, *_set()],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("name", _RECIPES)
def test_a_siem_recipe_uses_what_it_defines_and_holds_no_secret(name: str) -> None:
    recipe = yaml.safe_load(_doc_block(f"otel-recipe-{name}"))
    logs = recipe["service"]["pipelines"]["logs"]
    assert logs == {"receivers": ["otlp"], "exporters": list(recipe["exporters"])}
    assert recipe["service"].get("extensions", []) == list(recipe.get("extensions", {}))
    for exporter in recipe["exporters"].values():
        for key in ("token", "password"):
            assert re.fullmatch(r"\$\{env:[A-Z_]+\}", exporter.get(key, "${env:NONE}"))
