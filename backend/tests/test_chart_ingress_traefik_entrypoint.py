# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Ingress serves MEHO on Traefik's HTTPS entry point only.

With ``ingress.className: traefik`` and ``ingress.tls.enabled: true``, the
chart adds the annotation
``traefik.ingress.kubernetes.io/router.entrypoints: websecure``. A value that
is not empty, set for the same key in ``ingress.annotations``, wins. An empty
value counts as not set. With TLS off, or with another class, the chart adds
nothing. The values file of the Linux server install uses the class
``traefik`` with TLS, so its render holds ``websecure`` too.

The tests call ``helm`` directly. Without ``helm`` they fail.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import yaml

_REPO = Path(__file__).resolve().parents[2]
_CHART_DIR = _REPO / "deploy" / "charts" / "meho"
# The two values files the Linux server download build renders with.
_LINUX_SERVER_VALUES = [
    _REPO / "deploy" / "linux-server" / "packaging" / "render-values.yaml",
    _REPO / "deploy" / "linux-server" / "values-single-node.yaml",
]
_ENTRYPOINTS = "traefik.ingress.kubernetes.io/router.entrypoints"

# The bring-your-own base of the other chart tests, in a named namespace.
_BASE = [
    "--namespace",
    "meho-ingress",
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


def _ingress_annotations(*sets: str) -> dict[str, Any]:
    args = ["helm", "template", "meho", str(_CHART_DIR), *_BASE]
    for item in sets:
        args += ["--set", item]
    return _rendered_ingress_annotations(args)


def _rendered_ingress_annotations(args: list[str]) -> dict[str, Any]:
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    ingresses = [
        doc for doc in yaml.safe_load_all(result.stdout) if doc and doc["kind"] == "Ingress"
    ]
    assert len(ingresses) == 1
    return ingresses[0]["metadata"].get("annotations") or {}


def test_traefik_with_tls_serves_on_the_https_entry_point_only() -> None:
    annotations = _ingress_annotations("ingress.className=traefik")
    assert annotations[_ENTRYPOINTS] == "websecure"


def test_traefik_without_tls_sets_no_entry_point() -> None:
    annotations = _ingress_annotations("ingress.className=traefik", "ingress.tls.enabled=false")
    assert _ENTRYPOINTS not in annotations


def test_another_class_sets_no_entry_point() -> None:
    annotations = _ingress_annotations("ingress.className=nginx")
    assert _ENTRYPOINTS not in annotations


def test_a_hand_set_entry_point_wins() -> None:
    annotations = _ingress_annotations(
        "ingress.className=traefik",
        r"ingress.annotations.traefik\.ingress\.kubernetes\.io/router\.entrypoints=https-alt",
        r"ingress.annotations.example\.com/team=platform",
    )
    assert annotations[_ENTRYPOINTS] == "https-alt"
    assert annotations["example.com/team"] == "platform"


def test_an_empty_entry_point_counts_as_not_set() -> None:
    annotations = _ingress_annotations(
        "ingress.className=traefik",
        r"ingress.annotations.traefik\.ingress\.kubernetes\.io/router\.entrypoints=",
    )
    assert annotations[_ENTRYPOINTS] == "websecure"


def test_the_linux_server_values_serve_on_the_https_entry_point_only() -> None:
    # The same files and flags as the render of the Linux server download build.
    args = ["helm", "template", "meho", str(_CHART_DIR), "--namespace", "meho"]
    for path in _LINUX_SERVER_VALUES:
        args += ["-f", str(path)]
    args += ["--set", "image.tag=test"]
    annotations = _rendered_ingress_annotations(args)
    assert annotations[_ENTRYPOINTS] == "websecure"
