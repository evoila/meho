# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Chart-render assertions for the MCP audience defaults (G0.8-T4, #633).

The Helm chart must derive ``BACKPLANE_URL`` from the Ingress host when the
operator does not set it. MEHO makes the MCP audience from it:
``${BACKPLANE_URL}/mcp``. Without it the resolved MCP audience is empty
and every ``/mcp`` request 401s — the consumer dogfood signal this Task
fixes.

The authoritative chart gate is ``.github/workflows/chart.yml`` (lint +
``helm template`` + ``kubeconform`` + the grep assertions added by this
Task). This test mirrors the grep assertion at the unit layer so the
regression is also catchable from ``pytest`` on any machine that has
``helm`` installed; it skips cleanly where ``helm`` is absent. CI's unit
shards install ``helm`` and set ``MEHO_REQUIRE_HELM=1``, so there a
missing ``helm`` fails instead.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

# backend/tests/<this> → parents[2] == repo root
_REPO_ROOT = Path(__file__).resolve().parents[2]
_CHART_DIR = _REPO_ROOT / "deploy" / "charts" / "meho"

# The same minimal override set the chart.yml workflow uses, minus the
# MCP-specific knobs (left unset on purpose — that is what exercises the
# Ingress-derived default).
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


def _render(*extra: str) -> str:
    """Return ``helm template`` output for the chart with the given overrides."""
    result = subprocess.run(
        ["helm", "template", "test", str(_CHART_DIR), *_BASE_OVERRIDES, *extra],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_backplane_url_derived_from_ingress_host_when_unset() -> None:
    """No address set → ``BACKPLANE_URL`` comes from the Ingress host."""
    rendered = _render()
    assert 'BACKPLANE_URL: "https://meho.test"' in rendered
    assert "MCP_RESOURCE_URI" not in rendered


def test_explicit_backplane_url_overrides_ingress_derivation() -> None:
    """``config.backplaneUrl`` wins over the Ingress host."""
    rendered = _render("--set", "config.backplaneUrl=https://meho.example.com/")
    assert 'BACKPLANE_URL: "https://meho.example.com"' in rendered
    assert "MCP_RESOURCE_URI" not in rendered


def test_the_old_mcp_resource_uri_key_is_refused() -> None:
    """``config.mcpResourceUri`` is gone: a values file that still sets it does not render."""
    result = subprocess.run(
        [
            "helm",
            "template",
            "test",
            str(_CHART_DIR),
            *_BASE_OVERRIDES,
            "--set",
            "config.mcpResourceUri=https://meho.test/mcp",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "mcpResourceUri" in result.stderr
    assert "additional propert" in result.stderr.lower()


def test_render_fails_when_ingress_disabled_and_nothing_set() -> None:
    """No Ingress + nothing set → ``helm template`` refuses to render (#2394).

    With no Ingress host and no ``config.backplaneUrl``, the MCP audience
    would be empty. The chart stops at render time with a message that
    names the two ways to fix it. Before that guard, the pod started and then crash-looped on the
    backend startup check.
    """
    result = subprocess.run(
        [
            "helm",
            "template",
            "test",
            str(_CHART_DIR),
            *_BASE_OVERRIDES,
            "--set",
            "ingress.enabled=false",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "BACKPLANE_URL is unresolvable" in result.stderr
    for fix in ("config.backplaneUrl", "ingress.host"):
        assert fix in result.stderr
