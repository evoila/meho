# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The chart renders the keep time of stored answers into the config map.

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


def _keep_days(*extra: str) -> str:
    result = _helm_template(*extra)
    assert result.returncode == 0, result.stderr
    for doc in yaml.safe_load_all(result.stdout):
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap":
            data: dict[str, Any] = doc.get("data") or {}
            if "OPERATION_RESULT_RETENTION_DAYS" in data:
                return str(data["OPERATION_RESULT_RETENTION_DAYS"])
    raise AssertionError("no ConfigMap with OPERATION_RESULT_RETENTION_DAYS rendered")


def test_the_default_is_30_days() -> None:
    assert _keep_days() == "30"


@pytest.mark.parametrize("days", ["0", "90"])
def test_the_value_sets_the_keep_time(days: str) -> None:
    assert _keep_days("--set", f"storedAnswers.retentionDays={days}") == days


def test_upgrade_without_the_block_keeps_the_default() -> None:
    # helm upgrade --reuse-values from a release older than this value.
    assert _keep_days("--set", "storedAnswers=null") == "30"


@pytest.mark.parametrize("days", ["-1", "3651", "many"])
def test_a_value_outside_the_range_fails_the_schema(days: str) -> None:
    result = _helm_template("--set", f"storedAnswers.retentionDays={days}")
    assert result.returncode != 0
    assert "retentionDays" in result.stderr
