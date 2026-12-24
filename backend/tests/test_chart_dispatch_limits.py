# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The chart renders the per-person request limits into the config map.

Skips when ``helm`` is absent; CI sets ``MEHO_REQUIRE_HELM=1`` so there
it fails instead.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CHART_DIR = _REPO_ROOT / "deploy" / "charts" / "meho"
_BASE_OVERRIDES = [
    # Bring-your-own unless a test turns a built-in part on (#4047).
    "--set",
    "corePostgres.enabled=false",
    "--set",
    "coreKeycloak.enabled=false",
    "--set",
    "coreVault.enabled=false",
    "--set",
    "image.tag=test",
    "--set",
    "ingress.host=meho.test",
    "--set",
    "ingress.tls.secretName=meho-tls",
    "--set",
    "postgres.credentialsSecret=meho-postgres",
    "--set",
    "vault.address=https://vault.test",
    "--set",
    "config.vaultAddr=https://vault.test",
    "--set",
    "keycloak.issuer=https://keycloak.test/realms/meho",
    "--set",
    "config.keycloakIssuerUrl=https://keycloak.test/realms/meho",
    "--set",
    "config.keycloakAudience=meho-backplane",
    "--set",
    "networkPolicy.enabled=false",
]

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None and os.environ.get("MEHO_REQUIRE_HELM") != "1",
    reason="helm not installed; set MEHO_REQUIRE_HELM=1 to fail instead of skip",
)


def _helm_template(*extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "test", str(_CHART_DIR), *_BASE_OVERRIDES, *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def _config_map_data(rendered: str) -> dict[str, Any]:
    # Locate the backplane env ConfigMap via an always-rendered key
    # (APPROVAL_TOUCH_START_LIMIT), since the three request limits are omitted
    # when left at their empty default.
    for doc in yaml.safe_load_all(rendered):
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap":
            data = doc.get("data") or {}
            if "APPROVAL_TOUCH_START_LIMIT" in data:
                return dict(data)
    raise AssertionError("no ConfigMap with APPROVAL_TOUCH_START_LIMIT rendered")


def test_limits_use_code_defaults_when_chart_values_empty() -> None:
    result = _helm_template()
    assert result.returncode == 0, result.stderr
    data = _config_map_data(result.stdout)
    assert "DISPATCH_RATE_LIMIT_PER_MINUTE" not in data
    assert "DISPATCH_MAX_CONCURRENT_OPS" not in data
    assert "MCP_SESSION_START_LIMIT_PER_MINUTE" not in data


def test_limits_render_when_explicitly_set() -> None:
    result = _helm_template(
        "--set-string",
        "config.dispatchRateLimitPerMinute=100",
        "--set-string",
        "config.dispatchMaxConcurrentOps=8",
        "--set-string",
        "config.mcpSessionStartLimitPerMinute=30",
    )
    assert result.returncode == 0, result.stderr
    data = _config_map_data(result.stdout)
    assert data["DISPATCH_RATE_LIMIT_PER_MINUTE"] == "100"
    assert data["DISPATCH_MAX_CONCURRENT_OPS"] == "8"
    assert data["MCP_SESSION_START_LIMIT_PER_MINUTE"] == "30"


def test_limits_can_be_turned_off() -> None:
    result = _helm_template(
        "--set-string",
        "config.dispatchRateLimitPerMinute=0",
        "--set-string",
        "config.dispatchMaxConcurrentOps=0",
        "--set-string",
        "config.mcpSessionStartLimitPerMinute=0",
    )
    assert result.returncode == 0, result.stderr
    data = _config_map_data(result.stdout)
    assert data["DISPATCH_RATE_LIMIT_PER_MINUTE"] == "0"
    assert data["DISPATCH_MAX_CONCURRENT_OPS"] == "0"
    assert data["MCP_SESSION_START_LIMIT_PER_MINUTE"] == "0"


def test_null_limits_are_omitted_not_rendered_empty() -> None:
    result = _helm_template(
        "--set",
        "config.dispatchRateLimitPerMinute=null",
        "--set",
        "config.dispatchMaxConcurrentOps=null",
        "--set",
        "config.mcpSessionStartLimitPerMinute=null",
    )
    assert result.returncode == 0, result.stderr
    data = _config_map_data(result.stdout)
    assert "DISPATCH_RATE_LIMIT_PER_MINUTE" not in data
    assert "DISPATCH_MAX_CONCURRENT_OPS" not in data
    assert "MCP_SESSION_START_LIMIT_PER_MINUTE" not in data


@pytest.mark.parametrize(
    "name",
    [
        "dispatchRateLimitPerMinute",
        "dispatchMaxConcurrentOps",
        "mcpSessionStartLimitPerMinute",
    ],
)
@pytest.mark.parametrize("value", ["many", "-1", "1.5", " "])
def test_non_numeric_limit_fails_at_install(name: str, value: str) -> None:
    result = _helm_template("--set-string", f"config.{name}={value}")
    assert result.returncode != 0
    assert name in result.stderr


# The two per-person limits on approval steps. The defaults are the
# defaults of the settings (``tests/test_approval_rate_limit.py``).


def test_the_approval_step_limits_have_the_defaults_of_the_settings() -> None:
    result = _helm_template()
    assert result.returncode == 0, result.stderr
    data = _config_map_data(result.stdout)
    assert data["APPROVAL_TOUCH_START_LIMIT"] == "10"
    assert data["APPROVAL_DECIDE_LIMIT"] == "60"


def test_the_approval_step_limits_can_be_changed_and_turned_off() -> None:
    result = _helm_template(
        "--set-string",
        "config.approvalTouchStartLimit=3",
        "--set-string",
        "config.approvalDecideLimit=0",
    )
    assert result.returncode == 0, result.stderr
    data = _config_map_data(result.stdout)
    assert data["APPROVAL_TOUCH_START_LIMIT"] == "3"
    assert data["APPROVAL_DECIDE_LIMIT"] == "0"


@pytest.mark.parametrize("name", ["approvalTouchStartLimit", "approvalDecideLimit"])
@pytest.mark.parametrize("value", ["many", "-1", "1.5", ""])
def test_an_approval_step_limit_that_is_not_a_whole_number_stops_the_render(
    name: str, value: str
) -> None:
    result = _helm_template("--set-string", f"config.{name}={value}")
    assert result.returncode != 0
    assert name in result.stderr
