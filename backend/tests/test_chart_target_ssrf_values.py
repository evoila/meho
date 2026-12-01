# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The chart renders the target guard's protected ranges into the config map.

``config.targetSsrfProtectedRanges`` becomes
``MEHO_TARGET_SSRF_PROTECTED_RANGES`` next to ``MEHO_TARGET_SSRF_ALLOWLIST``
(#6869). Skips when ``helm`` is absent; CI sets ``MEHO_REQUIRE_HELM=1`` so
there it fails instead.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from meho_backplane.targets.ssrf_guard import (
    TARGET_SSRF_ALLOWLIST_ENV,
    TARGET_SSRF_PROTECTED_RANGES_ENV,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CHART_DIR = _REPO_ROOT / "deploy" / "charts" / "meho"
_BASE_OVERRIDES = [
    # Bring-your-own, so the render needs no built-in part.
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


def _config_map_data(*extra: str) -> dict[str, Any]:
    result = subprocess.run(
        ["helm", "template", "test", str(_CHART_DIR), *_BASE_OVERRIDES, *extra],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    for doc in yaml.safe_load_all(result.stdout):
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap":
            data = doc.get("data") or {}
            if TARGET_SSRF_ALLOWLIST_ENV in data:
                return dict(data)
    raise AssertionError(f"no ConfigMap with {TARGET_SSRF_ALLOWLIST_ENV} rendered")


def test_protected_ranges_are_empty_by_default() -> None:
    data = _config_map_data()

    assert data[TARGET_SSRF_PROTECTED_RANGES_ENV] == ""


def test_protected_ranges_reach_the_config_map() -> None:
    data = _config_map_data(
        "--set-string",
        r"config.targetSsrfProtectedRanges=10.42.0.0/16\,10.43.0.0/16",
        "--set-string",
        "config.targetSsrfAllowlist=vcenter.example.test",
    )

    assert data[TARGET_SSRF_PROTECTED_RANGES_ENV] == "10.42.0.0/16,10.43.0.0/16"
    assert data[TARGET_SSRF_ALLOWLIST_ENV] == "vcenter.example.test"


def test_a_protected_range_that_is_not_text_is_refused() -> None:
    result = subprocess.run(
        [
            "helm",
            "template",
            "test",
            str(_CHART_DIR),
            *_BASE_OVERRIDES,
            "--set-json",
            'config.targetSsrfProtectedRanges=["10.42.0.0/16"]',
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "targetSsrfProtectedRanges" in result.stderr
