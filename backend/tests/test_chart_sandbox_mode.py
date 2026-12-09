# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Chart-render checks for the removed policy and sandbox keys, and for test mode.

The chart has no key for the four old policy switches, for self-approval,
for sandbox mode, or for the two approval sign-in settings. Helm refuses a
values file that still sets one of them ("additional properties ... not
allowed"), so an upgrade with such a file does not run. Without them the
chart renders, and the ConfigMap holds none of their install variables.
Skips where ``helm`` is absent unless ``MEHO_REQUIRE_HELM=1``.

Test mode (``config.yoloMode``) renders ``YOLO_MODE`` and
``YOLO_MODE_ROBOT_SUB`` only when it is on, and the render fails without
a robot login or with the retired ``config.approvalAllowDelegatedDecision``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_CHART_DIR = Path(__file__).resolve().parents[2] / "deploy" / "charts" / "meho"
_HOST = "meho.sandbox.test"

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
    f"ingress.host={_HOST}",
    "--set",
    "ingress.tls.secretName=meho-tls",
    "--set",
    "postgres.credentialsSecret=meho-postgres",
    "--set",
    "vault.address=https://vault.test",
    "--set",
    "keycloak.issuer=https://keycloak.test/realms/meho",
    "--set",
    "config.keycloakIssuerUrl=https://keycloak.test/realms/meho",
    "--set",
    "config.keycloakAudience=meho-backplane",
    "--set",
    "config.vaultAddr=https://vault.test",
    "--set",
    "networkPolicy.postgresCIDR=10.0.1.0/24",
    "--set",
    "networkPolicy.vaultCIDR=10.0.2.0/24",
    "--set",
    "networkPolicy.keycloakCIDR=10.0.3.0/24",
]

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None and os.environ.get("MEHO_REQUIRE_HELM") != "1",
    reason="helm not installed; set MEHO_REQUIRE_HELM=1 to fail instead of skip",
)


def _helm_template(chart: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "test", str(chart), *_BASE_OVERRIDES, *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def _configmap_data(*extra: str) -> dict[str, Any]:
    result = _helm_template(_CHART_DIR, *extra)
    assert result.returncode == 0, result.stderr
    for doc in yaml.safe_load_all(result.stdout):
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "test-meho-config":
            data: dict[str, Any] = doc["data"]
            return data
    raise AssertionError("backplane ConfigMap not found in the rendered chart")


#: Each removed key as a values file, and the name Helm must say is not allowed.
_REMOVED_KEYS: dict[str, tuple[dict[str, Any], str]] = {
    "config.policy.classification": ({"config": {"policy": {"classification": "true"}}}, "policy"),
    "config.policy.engineShadow": ({"config": {"policy": {"engineShadow": "true"}}}, "policy"),
    "config.policy.approverRouting": (
        {"config": {"policy": {"approverRouting": "true"}}},
        "policy",
    ),
    "config.policy.customPolicy": ({"config": {"policy": {"customPolicy": "true"}}}, "policy"),
    "config.approvalAllowSelfApproval": (
        {"config": {"approvalAllowSelfApproval": "false"}},
        "approvalAllowSelfApproval",
    ),
    "sandboxMode": ({"sandboxMode": {"enabled": False}}, "sandboxMode"),
    "sandboxMode.deleteGrantsFromApi": (
        {"sandboxMode": {"deleteGrantsFromApi": True}},
        "sandboxMode",
    ),
    "config.freshSignInMaxAgeSeconds": (
        {"config": {"freshSignInMaxAgeSeconds": "900"}},
        "freshSignInMaxAgeSeconds",
    ),
    "config.approvalSignInLevel": (
        {"config": {"approvalSignInLevel": "auto"}},
        "approvalSignInLevel",
    ),
}

#: The install variables that the removed keys filled.
_REMOVED_VARIABLES = (
    "POLICY_CLASSIFICATION",
    "POLICY_ENGINE_SHADOW",
    "POLICY_APPROVER_ROUTING",
    "CUSTOM_POLICY",
    "APPROVAL_ALLOW_SELF_APPROVAL",
    "FRESH_SIGN_IN_MAX_AGE_SECONDS",
    "APPROVAL_SIGN_IN_LEVEL",
)

#: Helm's refusal of a key the schema does not know. The words differ by Helm version.
_NOT_ALLOWED = re.compile(r"additional propert(?:y|ies)\b.*\bnot allowed", re.IGNORECASE)


def _values_file(tmp_path: Path, values: dict[str, Any]) -> str:
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    return str(path)


def test_default_renders_none_of_the_removed_install_variables() -> None:
    data = _configmap_data()
    assert not [key for key in data if key.startswith("MEHO_SANDBOX")]
    assert not [key for key in _REMOVED_VARIABLES if key in data]


def test_a_values_file_without_the_removed_keys_renders(tmp_path: Path) -> None:
    values = _values_file(tmp_path, {"config": {"mcpShortToolTexts": "false"}})
    result = _helm_template(_CHART_DIR, "-f", values)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("key", sorted(_REMOVED_KEYS))
def test_a_values_file_with_a_removed_key_is_refused(tmp_path: Path, key: str) -> None:
    values, name = _REMOVED_KEYS[key]
    result = _helm_template(_CHART_DIR, "-f", _values_file(tmp_path, values))
    assert result.returncode != 0, key
    assert result.stdout == "", key
    refusals = [line for line in result.stderr.splitlines() if _NOT_ALLOWED.search(line)]
    assert [line for line in refusals if name in line], result.stderr


@pytest.mark.parametrize("key", sorted(_REMOVED_KEYS))
def test_a_removed_key_on_the_command_line_is_refused(key: str) -> None:
    """``--set`` is refused like a values file, also for an upgrade script that passes it."""
    values, name = _REMOVED_KEYS[key]
    ((section, inner),) = values.items()
    ((leaf, value),) = inner.items()
    if isinstance(value, dict):
        ((last, value),) = value.items()
        leaf = f"{leaf}.{last}"
    result = _helm_template(_CHART_DIR, "--set-string", f"{section}.{leaf}={value}")
    assert result.returncode != 0, key
    assert name in result.stderr, result.stderr


# ---------------------------------------------------------------------------
# Test mode (YOLO_MODE): the other switch for a whole test install
# ---------------------------------------------------------------------------

_YOLO_ON = ["--set", "config.yoloMode.enabled=true", "--set", "config.yoloMode.robotSub=robot-sub"]


def test_default_renders_no_test_mode_setting() -> None:
    data = _configmap_data()
    assert "YOLO_MODE" not in data
    assert "YOLO_MODE_ROBOT_SUB" not in data


def test_test_mode_on_renders_both_settings() -> None:
    data = _configmap_data(*_YOLO_ON)
    assert data["YOLO_MODE"] == "true"
    assert data["YOLO_MODE_ROBOT_SUB"] == "robot-sub"


def test_test_mode_on_without_a_robot_login_fails_at_render() -> None:
    result = _helm_template(_CHART_DIR, "--set", "config.yoloMode.enabled=true")
    assert result.returncode != 0
    assert "robotSub" in result.stderr


def test_the_retired_delegated_decision_key_fails_at_render() -> None:
    result = _helm_template(
        _CHART_DIR, "--set-string", "config.approvalAllowDelegatedDecision=true"
    )
    assert result.returncode != 0
    assert "approvalAllowDelegatedDecision" in result.stderr
