# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Chart-render checks for sandbox mode, the old policy keys and test mode.

Sandbox mode (#4622): the default renders no sandbox setting. With
``sandboxMode.enabled=true`` the ConfigMap carries ``MEHO_SANDBOX_MODE`` and
``MEHO_SANDBOX_MODE_CONFIRM``, the render fails when ``confirmHost`` is
not ``ingress.host`` (or is missing), and the install notes warn.

The keys whose settings the policy and operations code still reads stay,
and render as before: the four ``config.policy.*`` switches,
``config.freshSignInMaxAgeSeconds`` and ``config.approvalSignInLevel``.

Two keys are gone, because no code reads their settings for a decision:
``config.approvalAllowSelfApproval`` and ``sandboxMode.deleteGrantsFromApi``.
Helm refuses a values file that still sets one of them ("additional
properties ... not allowed"), so an upgrade with such a file does not run.
Skips where ``helm`` is absent unless ``MEHO_REQUIRE_HELM=1``.

Test mode (``config.yoloMode``) renders ``YOLO_MODE`` and
``YOLO_MODE_ROBOT_SUB`` only when it is on, and the render fails without
a robot login or with the retired ``config.approvalAllowDelegatedDecision``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from itertools import takewhile
from pathlib import Path
from typing import Any

import pytest
import yaml

_CHART_DIR = Path(__file__).resolve().parents[2] / "deploy" / "charts" / "meho"
_HOST = "meho.sandbox.test"

#: What the install message and the values texts say about delete grants.
_NO_NEW_DELETE_GRANT = "MEHO makes no new delete grant"
_OLD_DELETE_GRANT_CLAIM = "may give a service principal"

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

_ON = ["--set", "sandboxMode.enabled=true", "--set", f"sandboxMode.confirmHost={_HOST}"]

_NOTES_PROBE = """apiVersion: v1
kind: ConfigMap
metadata:
  name: notes-probe
data:
  notes: {{ tpl (.Files.Get "notes-probe.txt") . | quote }}
"""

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


def _render_notes(tmp_path: Path, *extra: str) -> str:
    chart = tmp_path / "meho"
    shutil.copytree(_CHART_DIR, chart)
    shutil.copy(chart / "templates" / "NOTES.txt", chart / "notes-probe.txt")
    (chart / "templates" / "zz-notes-probe.yaml").write_text(_NOTES_PROBE, encoding="utf-8")
    result = _helm_template(chart, "--show-only", "templates/zz-notes-probe.yaml", *extra)
    assert result.returncode == 0, result.stderr
    notes: str = yaml.safe_load(result.stdout)["data"]["notes"]
    return notes


def test_default_renders_no_sandbox_setting(tmp_path: Path) -> None:
    data = _configmap_data()
    assert not [key for key in data if key.startswith("MEHO_SANDBOX")]
    assert "sandbox mode is ON" not in _render_notes(tmp_path)


def test_enabled_renders_both_settings_and_warns(tmp_path: Path) -> None:
    data = _configmap_data(*_ON)
    assert data["MEHO_SANDBOX_MODE"] == "true"
    assert data["MEHO_SANDBOX_MODE_CONFIRM"] == _HOST
    notes = _render_notes(tmp_path, *_ON)
    assert "WARNING: sandbox mode is ON" in notes
    assert "disposable" in notes
    assert _NO_NEW_DELETE_GRANT in " ".join(notes.split())
    assert _OLD_DELETE_GRANT_CLAIM not in " ".join(notes.split())


def test_the_values_texts_say_that_no_new_delete_grant_is_made() -> None:
    """``values.yaml`` and the values schema say what the console does with a delete grant."""
    schema = json.loads((_CHART_DIR / "values.schema.json").read_text(encoding="utf-8"))
    lines = (_CHART_DIR / "values.yaml").read_text(encoding="utf-8").splitlines()
    first = lines.index("sandboxMode:") + 1
    paragraph = takewhile(lambda line: line.strip() != "#", lines[first:])
    comment = " ".join(line.strip().lstrip("#").strip() for line in paragraph)
    for text in (schema["properties"]["sandboxMode"]["description"], comment):
        assert _NO_NEW_DELETE_GRANT in text
        assert "does not list it" in text
        assert _OLD_DELETE_GRANT_CLAIM not in text


def test_confirm_host_must_equal_ingress_host() -> None:
    result = _helm_template(
        _CHART_DIR,
        "--set",
        "sandboxMode.enabled=true",
        "--set",
        "sandboxMode.confirmHost=other.sandbox.test",
    )
    assert result.returncode != 0
    assert "sandboxMode.confirmHost" in result.stderr
    assert "must equal ingress.host" in result.stderr


def test_confirm_host_is_required_when_enabled() -> None:
    result = _helm_template(_CHART_DIR, "--set", "sandboxMode.enabled=true")
    assert result.returncode != 0
    assert "sandboxMode" in result.stderr


# ---------------------------------------------------------------------------
# The keys that stay: each still fills its install variable
# ---------------------------------------------------------------------------

#: Each key that stays, its install variable, the chart default and a set value.
_KEPT_KEYS: dict[str, tuple[str, str, str]] = {
    "config.policy.classification": ("POLICY_CLASSIFICATION", "false", "true"),
    "config.policy.engineShadow": ("POLICY_ENGINE_SHADOW", "false", "true"),
    "config.policy.approverRouting": ("POLICY_APPROVER_ROUTING", "false", "true"),
    "config.policy.customPolicy": ("CUSTOM_POLICY", "false", "true"),
    "config.freshSignInMaxAgeSeconds": ("FRESH_SIGN_IN_MAX_AGE_SECONDS", "900", "600"),
    "config.approvalSignInLevel": ("APPROVAL_SIGN_IN_LEVEL", "auto", "required"),
}


def _nested(key: str, value: Any) -> dict[str, Any]:
    """``a.b.c`` and a value as the nested mapping of a values file."""
    for part in reversed(key.split(".")):
        value = {part: value}
    nested: dict[str, Any] = value
    return nested


def _values_file(tmp_path: Path, values: dict[str, Any]) -> str:
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    return str(path)


def test_default_renders_the_defaults_of_the_keys_that_stay() -> None:
    data = _configmap_data()
    assert {variable: data.get(variable) for variable, _, _ in _KEPT_KEYS.values()} == {
        variable: default for variable, default, _ in _KEPT_KEYS.values()
    }


@pytest.mark.parametrize("key", sorted(_KEPT_KEYS))
def test_a_key_that_stays_fills_its_install_variable(tmp_path: Path, key: str) -> None:
    """A values file that sets the key renders, and only this variable changes."""
    variable, _default, value = _KEPT_KEYS[key]
    before = _configmap_data()
    after = _configmap_data("-f", _values_file(tmp_path, _nested(key, value)))
    assert after[variable] == value
    assert {
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    } == {variable}


# ---------------------------------------------------------------------------
# The two keys that are gone: Helm refuses them
# ---------------------------------------------------------------------------

#: Each removed key, a value an old values file could hold, and the name Helm must say.
_REMOVED_KEYS: dict[str, tuple[Any, str]] = {
    "config.approvalAllowSelfApproval": ("false", "approvalAllowSelfApproval"),
    "sandboxMode.deleteGrantsFromApi": (True, "deleteGrantsFromApi"),
}

#: The install variables that the removed keys filled.
_REMOVED_VARIABLES = ("APPROVAL_ALLOW_SELF_APPROVAL", "MEHO_SANDBOX_DELETE_GRANTS_FROM_API")

#: Helm's refusal of a key the schema does not know. The words differ by Helm version.
_NOT_ALLOWED = re.compile(r"additional propert(?:y|ies)\b.*\bnot allowed", re.IGNORECASE)


@pytest.mark.parametrize("extra", [[], _ON], ids=["default", "sandbox mode on"])
def test_no_render_has_an_install_variable_of_a_removed_key(extra: list[str]) -> None:
    data = _configmap_data(*extra)
    assert not [variable for variable in _REMOVED_VARIABLES if variable in data]


@pytest.mark.parametrize("key", sorted(_REMOVED_KEYS))
def test_a_values_file_with_a_removed_key_is_refused(tmp_path: Path, key: str) -> None:
    value, name = _REMOVED_KEYS[key]
    result = _helm_template(_CHART_DIR, "-f", _values_file(tmp_path, _nested(key, value)))
    assert result.returncode != 0, key
    assert result.stdout == "", key
    refusals = [line for line in result.stderr.splitlines() if _NOT_ALLOWED.search(line)]
    assert [line for line in refusals if name in line], result.stderr


@pytest.mark.parametrize("key", sorted(_REMOVED_KEYS))
def test_a_removed_key_on_the_command_line_is_refused(key: str) -> None:
    """``--set`` is refused like a values file, also for an upgrade script that passes it."""
    value, name = _REMOVED_KEYS[key]
    flag = "--set-string" if isinstance(value, str) else "--set"
    result = _helm_template(_CHART_DIR, flag, f"{key}={str(value).lower()}")
    assert result.returncode != 0, key
    assert name in result.stderr, result.stderr


def test_the_removed_sandbox_key_is_refused_next_to_the_keys_that_stay(tmp_path: Path) -> None:
    """Sandbox mode on, with the old key still in the file: refused, not rendered without it."""
    values = {"sandboxMode": {"enabled": True, "confirmHost": _HOST, "deleteGrantsFromApi": True}}
    result = _helm_template(_CHART_DIR, "-f", _values_file(tmp_path, values))
    assert result.returncode != 0
    assert "deleteGrantsFromApi" in result.stderr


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
