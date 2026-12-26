# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The chart ``deploy/charts/meho-runner`` and the compose example of a runner.

The runner refuses a private key that its group can read, and a lost key needs
a new runner name. So these tests keep the volume settings that protect the
key. The CI workflow ``runner-packages.yml`` starts both packages for real.

Skips where ``helm`` is absent unless ``MEHO_REQUIRE_HELM=1``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
_CHART = _DEPLOY / "charts" / "meho-runner"
_COMPOSE_DIR = _DEPLOY / "linux-server" / "runner"
_REQUIRED = {
    "centralUrl": "https://meho.example.com",
    "runnerId": "edge-dc-a",
    "image.tag": "v1.2.3",
}
_DATA_DIR = "/var/lib/meho"
# Written out: this file runs with the light tests, which import no product code.
_LOCAL_SECRETS_DIR_ENV = "MEHO_RUNNER_LOCAL_SECRETS_DIR"

needs_helm = pytest.mark.skipif(
    shutil.which("helm") is None and os.environ.get("MEHO_REQUIRE_HELM") != "1",
    reason="helm not installed; set MEHO_REQUIRE_HELM=1 to fail instead of skip",
)


def _helm(
    values: dict[str, str], release: str = "edge", *args: str
) -> subprocess.CompletedProcess[str]:
    sets = [arg for key, value in values.items() for arg in ("--set-string", f"{key}={value}")]
    return subprocess.run(
        ["helm", "template", release, str(_CHART), *sets, *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _render(release: str = "edge", **values: str) -> dict[str, dict[str, Any]]:
    result = _helm({**_REQUIRED, **values}, release)
    assert result.returncode == 0, result.stderr
    return {doc["kind"]: doc for doc in yaml.safe_load_all(result.stdout) if doc}


def _pod(docs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    spec: dict[str, Any] = docs["Deployment"]["spec"]["template"]["spec"]
    return spec


def _env(docs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {entry["name"]: entry for entry in _pod(docs)["containers"][0]["env"]}


@needs_helm
def test_the_chart_opens_no_inbound_port() -> None:
    docs = _render()
    assert set(docs) == {"Deployment", "PersistentVolumeClaim"}
    assert "ports" not in _pod(docs)["containers"][0]


@needs_helm
def test_one_runner_uses_the_key_at_a_time() -> None:
    spec = _render()["Deployment"]["spec"]
    assert spec["replicas"] == 1
    assert spec["strategy"] == {"type": "Recreate"}


@needs_helm
def test_the_key_and_the_spool_are_on_the_kept_volume() -> None:
    docs = _render()
    pod = _pod(docs)
    mounts = {mount["mountPath"]: mount for mount in pod["containers"][0]["volumeMounts"]}
    # The whole volume, not the key folder: see the comment in the template.
    assert mounts[_DATA_DIR] == {"name": "data", "mountPath": _DATA_DIR}
    assert not [path for path in mounts if path.startswith(f"{_DATA_DIR}/")]
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    claim = docs["PersistentVolumeClaim"]["metadata"]
    assert volumes["data"]["persistentVolumeClaim"] == {"claimName": claim["name"]}
    assert claim["annotations"]["helm.sh/resource-policy"] == "keep"


@needs_helm
def test_kubernetes_leaves_the_rights_of_the_key_file_alone() -> None:
    assert _pod(_render())["securityContext"]["fsGroupChangePolicy"] == "OnRootMismatch"


@needs_helm
def test_the_code_comes_from_a_secret_that_can_be_deleted_after_use() -> None:
    code = _env(_render())["MEHO_RUNNER_ENROLLMENT_CODE"]
    assert code["valueFrom"]["secretKeyRef"] == {
        "name": "meho-runner-enrollment",
        "key": "code",
        "optional": True,
    }


@needs_helm
def test_a_ca_bundle_is_mounted_and_trusted_only_when_it_is_set() -> None:
    assert "SSL_CERT_FILE" not in _env(_render())
    docs = _render(**{"caBundle.configMapName": "site-ca", "caBundle.key": "bundle.pem"})
    path = Path(_env(docs)["SSL_CERT_FILE"]["value"])
    pod = _pod(docs)
    mounts = {mount["name"]: mount["mountPath"] for mount in pod["containers"][0]["volumeMounts"]}
    assert mounts["ca-bundle"] == str(path.parent)
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert volumes["ca-bundle"]["configMap"] == {
        "name": "site-ca",
        "items": [{"key": "bundle.pem", "path": path.name}],
    }


@needs_helm
def test_the_site_can_mount_its_secret_store() -> None:
    docs = _render(
        **{
            "extraVolumes[0].name": "site-secrets",
            "extraVolumes[0].secret.secretName": "site",
            "extraVolumeMounts[0].name": "site-secrets",
            "extraVolumeMounts[0].mountPath": "/run/site-secrets",
            "extraEnv[0].name": "HTTPS_PROXY",
            "extraEnv[0].value": "http://proxy.example.com:3128",
        }
    )
    pod = _pod(docs)
    assert {"name": "site-secrets", "secret": {"secretName": "site"}} in pod["volumes"]
    mount = {"name": "site-secrets", "mountPath": "/run/site-secrets"}
    assert mount in pod["containers"][0]["volumeMounts"]
    assert _env(docs)["HTTPS_PROXY"]["value"] == "http://proxy.example.com:3128"


@needs_helm
def test_the_values_of_the_guide_mount_the_site_passwords_read_only(tmp_path: Path) -> None:
    guide = (_DEPLOY.parent / "docs-site/guides/satellite-gateway.md").read_text(encoding="utf-8")
    section = guide.split("## Passwords kept at the site", 1)[1].split("\n## ", 1)[0]
    values = tmp_path / "values.yaml"
    values.write_text(section.split("```yaml\n", 1)[1].split("```", 1)[0], encoding="utf-8")
    result = _helm(_REQUIRED, "edge", "-f", str(values))
    assert result.returncode == 0, result.stderr
    docs = {doc["kind"]: doc for doc in yaml.safe_load_all(result.stdout) if doc}
    pod = _pod(docs)
    (mount,) = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "site-secrets"]
    (volume,) = [v for v in pod["volumes"] if v["name"] == "site-secrets"]
    assert mount["readOnly"] is True
    assert _env(docs)[_LOCAL_SECRETS_DIR_ENV]["value"] == mount["mountPath"]
    # The runner refuses a file that others can read or that its group can change.
    assert volume["secret"]["defaultMode"] == 0o440


@needs_helm
def test_the_longest_release_name_still_fits_kubernetes() -> None:
    docs = _render("a" * 53)
    names = {doc["metadata"]["name"] for doc in docs.values()}
    assert len(names) == 1
    assert all(len(name) <= 63 for name in names)


@needs_helm
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("centralUrl", ""),
        ("centralUrl", "http://meho.example.com"),
        ("centralUrl", "https://"),
        ("centralUrl", "https://admin@meho.example.com"),
        ("runnerId", ""),
        ("runnerId", "edge dc"),
        ("runnerId", "edge/../other"),
        ("image.tag", ""),
        ("image.tag", "latest"),
        ("image.tag", "v1 --bad"),
        ("enrollment.secretName", ""),
        ("replicaCount", "2"),
        ("enrollment.code", "typed-into-the-values"),
    ],
)
def test_a_wrong_value_stops_the_install(key: str, value: str) -> None:
    result = _helm({**_REQUIRED, key: value})
    assert result.returncode != 0
    assert key.split(".")[-1] in result.stderr


@needs_helm
@pytest.mark.parametrize(
    ("name", "entry"),
    [
        ("MEHO_RUNNER_CENTRAL_URL", {"value": "http://meho.example.com"}),
        ("MEHO_RUNNER_ID", {"value": "other"}),
        ("MEHO_RUNNER_ENROLLMENT_CODE", {"value": "made-up-code"}),
        ("MEHO_RUNNER_TOKEN", {"value": "made-up-token"}),
        ("MEHO_RUNNER_TOKEN", {}),
        ("MEHO_RUNNER_TOKEN", {"valueFrom.configMapKeyRef.name": "a", "value": "made-up-token"}),
        ("MEHO_RUNNER_TOKEN", {"valueFrom.configMapKeyRef.name": "a"}),
    ],
)
def test_extra_env_cannot_go_around_the_checks(name: str, entry: dict[str, str]) -> None:
    extra = {f"extraEnv[0].{key}": value for key, value in {"name": name, **entry}.items()}
    result = _helm({**_REQUIRED, **extra})
    assert result.returncode != 0
    assert f"extraEnv sets {name}" in result.stderr
    assert "made-up" not in result.stdout + result.stderr


@needs_helm
def test_a_fixed_token_comes_from_a_secret() -> None:
    ref = "extraEnv[0].valueFrom.secretKeyRef"
    docs = _render(
        **{"extraEnv[0].name": "MEHO_RUNNER_TOKEN", f"{ref}.name": "site", f"{ref}.key": "token"}
    )
    token = _env(docs)["MEHO_RUNNER_TOKEN"]
    assert token["valueFrom"] == {"secretKeyRef": {"name": "site", "key": "token"}}


@needs_helm
def test_the_pod_has_no_more_rights_than_it_needs() -> None:
    pod = _pod(_render())
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert pod["containers"][0]["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }


def test_the_compose_example_keeps_the_key_and_opens_no_port() -> None:
    compose = yaml.safe_load((_COMPOSE_DIR / "compose.yaml").read_text(encoding="utf-8"))
    (runner,) = compose["services"].values()
    assert "ports" not in runner
    assert runner["command"] == ["python", "-m", "meho_backplane.runner"]
    assert runner["volumes"] == [f"/var/lib/meho-runner:{_DATA_DIR}:Z"]
    assert runner["env_file"] == "runner.env"
    assert runner["user"] == "1001:0"
    assert runner["read_only"] is True
    assert runner["cap_drop"] == ["ALL"]
    assert runner["security_opt"] == ["no-new-privileges:true"]
    assert not {"privileged", "network_mode", "cap_add"} & set(runner)


def test_the_compose_settings_file_has_no_code_in_it() -> None:
    text = (_COMPOSE_DIR / "runner.env.example").read_text(encoding="utf-8")
    values = dict(
        line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#")
    )
    assert values["MEHO_RUNNER_ENROLLMENT_CODE"] == ""
    assert {"MEHO_IMAGE", "MEHO_RUNNER_CENTRAL_URL", "MEHO_RUNNER_ID"} <= set(values)


def test_the_compose_example_has_the_site_passwords_ready_to_switch_on() -> None:
    text = (_COMPOSE_DIR / "compose.yaml").read_text(encoding="utf-8")
    switched_on = yaml.safe_load(text.replace("#- /etc/", "- /etc/"))
    (runner,) = switched_on["services"].values()
    source, folder, options = runner["volumes"][1].split(":")
    assert source == "/etc/meho-runner/secrets"
    assert "ro" in options.split(",")
    settings = (_COMPOSE_DIR / "runner.env.example").read_text(encoding="utf-8")
    assert f"#{_LOCAL_SECRETS_DIR_ENV}={folder}" in settings.splitlines()
