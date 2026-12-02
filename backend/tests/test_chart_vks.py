# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``deploy/values-examples/values-vks.yaml`` is the file a VKS install starts from (#5833).

A VKS cluster brings no ingress controller, so the file names Traefik, and its
network layer (Antrea) enforces network rules. The network rules of the
built-in OpenBao and Keycloak are off by default; the file turns them on, and
lets Traefik into Keycloak so logins work. It also turns on the web console
(off by default) and keeps Traefik on HTTPS only: the lab Traefik served MEHO
and the Keycloak login on plain HTTP too. This test keeps the file valid and
those settings on.

Skips where ``helm`` is absent unless ``MEHO_REQUIRE_HELM=1``.
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest
import yaml

from tests.test_chart_image_registry import _CHART_DIR

_VALUES_VKS = _CHART_DIR.parents[1] / "values-examples" / "values-vks.yaml"
_FROM_TRAEFIK = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik"}}}

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None and os.environ.get("MEHO_REQUIRE_HELM") != "1",
    reason="helm not installed; set MEHO_REQUIRE_HELM=1 to fail instead of skip",
)


@pytest.mark.parametrize("release", ["meho", "meho-two"])
def test_values_vks_renders_the_built_in_core_behind_traefik(release: str) -> None:
    """The file works for any release name, also a second MEHO in one cluster (#7613).

    Another release sets the web console's Secret in its own values file, as
    form-3-vks.md says: values-vks.yaml names `meho-core-ui-auth`, because
    chart 0.45.0 refuses an empty name.
    """
    own_values = (
        [] if release == "meho" else ["--set", f"uiConsole.secretName={release}-core-ui-auth"]
    )
    result = subprocess.run(
        [
            "helm",
            "template",
            release,
            str(_CHART_DIR),
            "-f",
            str(_VALUES_VKS),
            "--set",
            "image.tag=test",
            "--set",
            "ingress.host=meho.test",
            "--set",
            "coreKeycloak.hostname=meho.test",
            "--set",
            "coreKeycloak.firstTenantId=00000000-0000-0000-0000-000000000001",
            *own_values,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    docs = {
        f"{doc['kind']}/{doc['metadata']['name']}": doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc
    }
    core = {
        f"StatefulSet/{release}-postgres",
        f"StatefulSet/{release}-keycloak",
        f"StatefulSet/{release}-vault",
    }
    assert core <= set(docs)
    assert docs[f"Ingress/{release}"]["spec"]["ingressClassName"] == "traefik"
    assert _FROM_TRAEFIK in docs[f"NetworkPolicy/{release}"]["spec"]["ingress"][0]["from"]
    keycloak_policy = docs[f"NetworkPolicy/{release}-keycloak"]
    assert _FROM_TRAEFIK in keycloak_policy["spec"]["ingress"][0]["from"]
    vault_policy = docs[f"NetworkPolicy/{release}-vault"]
    assert _FROM_TRAEFIK not in vault_policy["spec"]["ingress"][0]["from"]
    annotations = docs[f"Ingress/{release}"]["metadata"]["annotations"]
    assert annotations["traefik.ingress.kubernetes.io/router.entrypoints"] == "websecure"
    env = {
        e["name"]: e
        for e in docs[f"Deployment/{release}"]["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    for name in ("UI_KEYCLOAK_CLIENT_SECRET", "UI_SESSION_ENCRYPTION_KEY"):
        assert env[name]["valueFrom"]["secretKeyRef"]["name"] == f"{release}-core-ui-auth"
