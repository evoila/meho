# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Chart-render checks for the built-in core's ``secrets`` Job (#4041).

With every built-in part off the chart renders none of these objects, so
bring-your-own installs do not change. With a part on it renders the hook
ServiceAccount, Role and RoleBinding (weight -40) and the ``secrets`` Job
(weight -30), and the Job's plan matches the Python model in
``meho_backplane.core.secrets``. While the chart makes the TLS Secret it
also renders the CA ConfigMap and the ``ca-publish`` Job that fills it
(``test_core_ca_config_map.py`` holds the Python side). The test skips where ``helm`` is absent;
CI sets ``MEHO_REQUIRE_HELM=1`` so there it fails.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from meho_backplane.core.secrets import Plan

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CHART_DIR = _REPO_ROOT / "deploy" / "charts" / "meho"
_RELEASE = "rel"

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

# The Keycloak subchart (#4040) needs its host name and first tenant id
# whenever coreKeycloak is on.
# The chart then derives the issuer, so the hand-set one is cleared (#4591).
_CORE_ON = [
    "--set",
    "keycloak.issuer=",
    "--set",
    "config.keycloakIssuerUrl=",
    "--set",
    "corePostgres.enabled=true",
    "--set",
    "postgres.credentialsSecret=",
    "--set",
    "coreKeycloak.enabled=true",
    "--set",
    "coreKeycloak.hostname=meho.test",
    "--set",
    "coreKeycloak.firstTenantId=3f1c2a7e-9b4d-4e2a-8c1f-5d6e7f8a9b0c",  # gitleaks:allow
]

_HOOK_PHASES = "pre-install,pre-upgrade,post-install,post-upgrade"
_CA_PUBLISH = f"{_RELEASE}-core-ca-publish"
_CA_MAP = f"{_RELEASE}-core-ca"
# The chart makes the TLS Secret `<release>-core-tls` itself.
_MADE_TLS = ["--set", f"ingress.tls.secretName={_RELEASE}-core-tls"]
_CORE_NAMES = [
    f"{_RELEASE}-core-{kind}"
    for kind in (
        "postgres-superuser",
        "postgres-meho",
        "postgres-meho-app",
        "postgres-keycloak",
        "keycloak-bootstrap",
        "keycloak-admin",
        "ui-auth",
        "check-runner",
        "approval-handoff",
        "params-hash",
        "web-push",
        "broadcast-auth",
        "tls",
        "first-login",
        "console-admin",
        "ci-login",
    )
]

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None and os.environ.get("MEHO_REQUIRE_HELM") != "1",
    reason="helm not installed; set MEHO_REQUIRE_HELM=1 to fail instead of skip",
)


def _render(*extra: str) -> list[dict[str, Any]]:
    result = subprocess.run(
        ["helm", "template", _RELEASE, str(_CHART_DIR), *_BASE_OVERRIDES, *extra],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _core_objects(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        doc["kind"]: doc
        for doc in docs
        if doc["kind"] in {"ServiceAccount", "Role", "RoleBinding", "Job"}
        and "-core-" in doc["metadata"]["name"]
        and doc["metadata"]["name"] != _CA_PUBLISH
    }


def _ca_objects(docs: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Kind and name of the CA ConfigMap and its publish Job in a render."""
    return [
        (doc["kind"], doc["metadata"]["name"])
        for doc in docs
        if doc["metadata"]["name"] in {_CA_PUBLISH, _CA_MAP}
    ]


def _configmap_rules(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        rule
        for doc in docs
        if doc["kind"] == "Role"
        for rule in doc["rules"]
        if "configmaps" in rule["resources"]
    ]


def _plan(docs: list[dict[str, Any]]) -> Plan:
    job = _core_objects(docs)["Job"]
    env = {e["name"]: e for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    return Plan.model_validate_json(env["MEHO_CORE_SECRETS_PLAN"]["value"])


def _made(plan: Plan) -> dict[str, str]:
    return {entry.name: entry.kind for entry in plan.make}


def test_core_off_renders_no_core_object() -> None:
    """Bring-your-own (every built-in part off) gets none of the new objects."""
    docs = _render()
    assert _core_objects(docs) == {}
    assert not [d for d in docs if "-core-" in d["metadata"]["name"]]


def test_secrets_job_is_a_pre_install_hook_after_the_rights() -> None:
    objects = _core_objects(_render(*_CORE_ON))

    job = objects["Job"]
    assert job["metadata"]["name"] == f"{_RELEASE}-core-secrets"
    annotations = job["metadata"]["annotations"]
    assert annotations["helm.sh/hook"] == "pre-install,pre-upgrade"
    assert annotations["helm.sh/hook-weight"] == "-30"
    assert annotations["helm.sh/hook-delete-policy"] == "before-hook-creation,hook-succeeded"
    assert job["spec"]["backoffLimit"] == 3
    assert job["spec"]["ttlSecondsAfterFinished"] == 600

    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == f"{_RELEASE}-core-bootstrap"
    assert pod["automountServiceAccountToken"] is True
    container = pod["containers"][0]
    assert container["command"] == ["python", "-m", "meho_backplane.core.secrets"]
    assert container["image"] == "ghcr.io/evoila/meho:test"

    for kind in ("ServiceAccount", "Role", "RoleBinding"):
        meta = objects[kind]["metadata"]
        assert meta["name"] == f"{_RELEASE}-core-bootstrap"
        assert meta["annotations"]["helm.sh/hook"] == _HOOK_PHASES
        assert meta["annotations"]["helm.sh/hook-weight"] == "-40"
        assert "helm.sh/hook-delete-policy" not in meta["annotations"]
    assert objects["ServiceAccount"]["automountServiceAccountToken"] is False


def test_job_pod_is_outside_the_backplane_network_policy() -> None:
    """The backplane NetworkPolicy allows no Kubernetes API egress."""
    docs = _render(*_CORE_ON)
    labels = _core_objects(docs)["Job"]["spec"]["template"]["metadata"]["labels"]
    assert labels.get("app.kubernetes.io/name") != "meho"


def test_role_grants_exactly_the_designed_rights() -> None:
    docs = _render(*_CORE_ON, "--set", "approvalHandoff.secretName=my-handoff")
    rules = _core_objects(docs)["Role"]["rules"]

    by_verbs = {tuple(rule["verbs"]): rule for rule in rules}
    # The vault-init Job's rights are on its own Role (#4044).
    assert set(by_verbs) == {("create",), ("get", "patch"), ("get",)}
    for rule in rules:
        assert rule["apiGroups"] == [""]
        assert rule["resources"] == ["secrets"]
    assert "resourceNames" not in by_verbs[("create",)]
    assert by_verbs[("get", "patch")]["resourceNames"] == _CORE_NAMES
    assert by_verbs[("get",)]["resourceNames"] == ["my-handoff"]
    assert not any(
        kind in {"ClusterRole", "ClusterRoleBinding"} for kind in [d["kind"] for d in docs]
    )


def test_role_has_no_operator_rule_when_nothing_is_named() -> None:
    docs = _render(*_CORE_ON, "--set", f"postgres.credentialsSecret={_RELEASE}-core-postgres-meho")
    verbs = [tuple(rule["verbs"]) for rule in _core_objects(docs)["Role"]["rules"]]
    assert ("get",) not in verbs


def test_postgres_plan_makes_the_four_database_secrets() -> None:
    plan = _plan(
        _render(
            "--set",
            "corePostgres.enabled=true",
            "--set",
            f"postgres.credentialsSecret={_RELEASE}-core-postgres-meho",
        )
    )
    made = _made(plan)
    assert made == {
        f"{_RELEASE}-core-postgres-superuser": "postgres-superuser",
        f"{_RELEASE}-core-postgres-meho": "postgres-meho",
        f"{_RELEASE}-core-postgres-meho-app": "postgres-meho-app",
        f"{_RELEASE}-core-postgres-keycloak": "postgres-keycloak",
        f"{_RELEASE}-core-approval-handoff": "approval-handoff",
        f"{_RELEASE}-core-params-hash": "params-hash",
        f"{_RELEASE}-core-broadcast-auth": "broadcast-auth",
    }
    for kind in ("postgres-meho", "postgres-meho-app"):
        entry = next(e for e in plan.make if e.kind == kind)
        assert entry.host == f"{_RELEASE}-postgres"
    assert plan.check == ()


def test_keycloak_plan_makes_the_bootstrap_and_three_client_secrets() -> None:
    made = _made(
        _plan(
            _render(
                *_CORE_ON,
                "--set",
                f"postgres.credentialsSecret={_RELEASE}-core-postgres-meho",
            )
        )
    )
    assert set(made.values()) == {
        "postgres-superuser",
        "postgres-meho",
        "postgres-meho-app",
        "postgres-keycloak",
        "keycloak-bootstrap",
        "keycloak-admin",
        "ui-auth",
        "check-runner",
        "approval-handoff",
        "params-hash",
        "broadcast-auth",
    }


def test_operator_named_secrets_are_checked_with_the_keys_meho_reads() -> None:
    plan = _plan(
        _render(
            *_CORE_ON,
            "--set",
            "corePostgres.existingSecrets.superuser=my-su",
            "--set",
            "coreKeycloak.existingSecrets.bootstrap=my-boot",
            "--set",
            "approvalHandoff.secretName=my-handoff",
            "--set",
            "paramsHashKey.secretName=my-hash-key",
            "--set",
            "broadcast.auth.existingSecret=my-valkey",
        )
    )
    checks = {entry.name: (entry.values_key, entry.keys) for entry in plan.check}
    assert checks == {
        "my-su": ("corePostgres.existingSecrets.superuser", ("password",)),
        "my-boot": ("coreKeycloak.existingSecrets.bootstrap", ("client_id", "client_secret")),
        "my-handoff": ("approvalHandoff.secretName", ("approval_handoff_encryption_key",)),
        "my-hash-key": ("paramsHashKey.secretName", ("params_hash_key",)),
        "my-valkey": ("broadcast.auth.existingSecret", ("requirepass",)),
    }
    made = set(_made(plan).values())
    # The backplane reads only the made database Secret (#4047), so
    # `postgres.credentialsSecret` cannot name another one.
    assert "postgres-meho" in made
    assert made.isdisjoint({"postgres-superuser", "keycloak-bootstrap"})
    assert made.isdisjoint({"approval-handoff", "params-hash", "broadcast-auth", "tls"})


def test_tls_secret_is_made_only_when_the_core_name_is_used() -> None:
    named = _plan(_render(*_CORE_ON))
    assert "tls" not in _made(named).values()
    assert all(entry.name != "meho-tls" for entry in named.check)

    core = _plan(_render(*_CORE_ON, *_MADE_TLS))
    tls = next(e for e in core.make if e.kind == "tls")
    assert (tls.name, tls.host) == (f"{_RELEASE}-core-tls", "meho.test")

    no_tls = _plan(
        _render(*_CORE_ON, "--set", "ingress.tls.enabled=false", "--set", "ingress.tls.secretName=")
    )
    assert "tls" not in _made(no_tls).values()


def _publisher(docs: list[dict[str, Any]]) -> dict[str, Any]:
    (job,) = [d for d in docs if d["kind"] == "Job" and d["metadata"]["name"] == _CA_PUBLISH]
    return job


def test_publisher_runs_after_install_upgrade_and_rollback_only() -> None:
    """A rollback runs the publisher. The secrets Job and the hook rights keep main's phases."""
    docs = _render(*_CORE_ON, *_MADE_TLS)
    objects = _core_objects(docs)
    job = _publisher(docs)

    annotations = job["metadata"]["annotations"]
    assert annotations["helm.sh/hook"] == "post-install,post-upgrade,post-rollback"
    assert annotations["helm.sh/hook-weight"] == "-30"
    assert objects["Job"]["metadata"]["annotations"]["helm.sh/hook"] == "pre-install,pre-upgrade"
    for kind in ("ServiceAccount", "Role", "RoleBinding"):
        assert objects[kind]["metadata"]["annotations"]["helm.sh/hook"] == _HOOK_PHASES


def test_publisher_has_the_pod_account_and_clean_up_of_the_secrets_job() -> None:
    docs = _render(*_CORE_ON, *_MADE_TLS)
    secrets_job = _core_objects(docs)["Job"]
    job = _publisher(docs)

    assert job["spec"] == {
        **secrets_job["spec"],
        "template": job["spec"]["template"],
    }
    for key in ("helm.sh/hook-weight", "helm.sh/hook-delete-policy"):
        assert job["metadata"]["annotations"][key] == secrets_job["metadata"]["annotations"][key]
    pod, secrets_pod = job["spec"]["template"]["spec"], secrets_job["spec"]["template"]["spec"]
    assert {**pod, "containers": None} == {**secrets_pod, "containers": None}
    (container,), (secrets_container,) = pod["containers"], secrets_pod["containers"]
    differs = {"name", "command", "env"}
    assert {k: v for k, v in container.items() if k not in differs} == {
        k: v for k, v in secrets_container.items() if k not in differs
    }
    (script,) = container["command"][2:]
    assert container["command"][:2] == ["python", "-c"]
    assert "from meho_backplane.core.ca_publish import main" in script
    assert "except ImportError:" in script
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env == {
        "POD_NAMESPACE": None,
        "MEHO_CORE_TLS_SECRET": f"{_RELEASE}-core-tls",
        "MEHO_CORE_CA_CONFIG_MAP": _CA_MAP,
        "MEHO_CORE_CA_HOST": "meho.test",
    }
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert labels.get("app.kubernetes.io/name") != "meho"


def test_making_the_tls_adds_exactly_one_right_in_a_release_role_of_its_own() -> None:
    """One rule, patch on the one CA ConfigMap, in a Role that Helm removes with the ConfigMap."""
    own_tls = _core_objects(_render(*_CORE_ON))["Role"]["rules"]
    # A named namespace: helm otherwise takes the one of its surroundings.
    docs = _render(*_CORE_ON, *_MADE_TLS, "--namespace", "meho-ns")

    assert _core_objects(docs)["Role"]["rules"] == own_tls
    ca_rights = {d["kind"]: d for d in docs if d["metadata"]["name"] == _CA_PUBLISH}
    role, binding = ca_rights["Role"], ca_rights["RoleBinding"]
    assert role["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["configmaps"],
            "verbs": ["patch"],
            "resourceNames": [_CA_MAP],
        }
    ]
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": _CA_PUBLISH,
    }
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": f"{_RELEASE}-core-bootstrap", "namespace": "meho-ns"}
    ]
    for obj in (role, binding):
        assert not any(
            k.startswith("helm.sh/hook") for k in obj["metadata"].get("annotations") or {}
        )


def test_chart_makes_the_ca_config_map_with_no_data_as_a_release_object() -> None:
    """Not a hook, so Helm removes it when the install stops making the certificate."""
    (config_map,) = [d for d in _render(*_CORE_ON, *_MADE_TLS) if d["metadata"]["name"] == _CA_MAP]

    assert config_map["kind"] == "ConfigMap"
    meta = config_map["metadata"]
    assert not any(key.startswith("helm.sh/hook") for key in meta.get("annotations") or {})
    # No data in the chart, so an upgrade keeps what the publisher wrote.
    assert "data" not in config_map
    assert "binaryData" not in config_map
    assert meta["labels"]["app.kubernetes.io/instance"] == _RELEASE


@pytest.mark.parametrize(
    "values",
    [
        pytest.param(_CORE_ON, id="own-tls-secret"),
        pytest.param([*_CORE_ON, "--set", "ingress.tls.enabled=false"], id="tls-off"),
        pytest.param(
            [
                *_CORE_ON,
                *_MADE_TLS,
                "--set",
                "ingress.enabled=false",
                "--set",
                "config.backplaneUrl=https://meho.test",
            ],
            id="ingress-off",
        ),
        pytest.param(_MADE_TLS, id="every-built-in-part-off"),
    ],
)
def test_no_ca_config_map_publisher_or_right_without_a_made_tls(
    values: list[str],
) -> None:
    """With your own TLS Secret, or a part turned off, nothing is made."""
    docs = _render(*values)

    assert _ca_objects(docs) == []
    assert _configmap_rules(docs) == []


def test_made_tls_renders_the_ca_config_map_its_publisher_and_its_right() -> None:
    assert sorted(_ca_objects(_render(*_CORE_ON, *_MADE_TLS))) == [
        ("ConfigMap", _CA_MAP),
        ("Job", _CA_PUBLISH),
        ("Role", _CA_PUBLISH),
        ("RoleBinding", _CA_PUBLISH),
    ]


def test_the_ca_config_map_name_is_reserved_for_the_install() -> None:
    """The operator's PostgreSQL CA ConfigMap cannot take the install's name."""
    reserved = ["--set", f"coreKeycloak.database.caBundle.configMapName={_CA_MAP}"]
    values = [*_BASE_OVERRIDES, *_CORE_ON, *_MADE_TLS, *reserved]
    result = subprocess.run(
        ["helm", "template", _RELEASE, str(_CHART_DIR), *values],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert (
        f'coreKeycloak.database.caBundle.configMapName must not be "{_CA_MAP}": the install '
        "keeps that name for the CA of its own certificate."
    ) in result.stderr


def test_broadcast_secret_follows_the_subchart_switches() -> None:
    off = _plan(_render(*_CORE_ON, "--set", "broadcast.auth.enabled=false"))
    assert "broadcast-auth" not in _made(off).values()


def test_no_template_function_makes_a_secret() -> None:
    """Values come from the Job; the render carries no Secret object of the core."""
    docs = _render(*_CORE_ON, "--set", f"ingress.tls.secretName={_RELEASE}-core-tls")
    assert not [d for d in docs if d["kind"] == "Secret" and "-core-" in d["metadata"]["name"]]
    for path in (_CHART_DIR / "templates").glob("*core-secrets*"):
        text = path.read_text(encoding="utf-8")
        assert "randAlphaNum" not in text
        assert "lookup" not in text
    rendered = json.dumps(docs)
    assert "argocd.argoproj.io" not in rendered


def test_schema_rejects_an_unknown_core_key() -> None:
    result = subprocess.run(
        [
            "helm",
            "template",
            _RELEASE,
            str(_CHART_DIR),
            *_BASE_OVERRIDES,
            "--set",
            "corePostgres.existingSecrets.admin=x",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "admin" in result.stderr


def test_web_push_key_is_made_only_with_web_push_on() -> None:
    assert "web-push" not in _made(_plan(_render(*_CORE_ON))).values()
    plan = _plan(_render(*_CORE_ON, "--set", "webPush.enabled=true"))
    assert _made(plan)[f"{_RELEASE}-core-web-push"] == "web-push"


def test_web_push_named_secret_is_checked_for_its_key() -> None:
    plan = _plan(
        _render(*_CORE_ON, "--set", "webPush.enabled=true", "--set", "webPush.secretName=my-push")
    )
    checks = {entry.name: (entry.values_key, entry.keys) for entry in plan.check}
    assert checks["my-push"] == ("webPush.secretName", ("vapid_private_key",))
    assert "web-push" not in _made(plan).values()


def _backplane_env(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    deployment = next(
        d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == f"{_RELEASE}-meho"
    )
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {entry["name"]: entry for entry in container.get("env", [])}


def test_web_push_is_off_by_default() -> None:
    env = _backplane_env(_render(*_CORE_ON))
    assert "WEB_PUSH_ENABLED" not in env
    assert "WEB_PUSH_VAPID_PRIVATE_KEY" not in env


def test_web_push_on_reads_the_key_from_the_made_secret() -> None:
    env = _backplane_env(_render(*_CORE_ON, "--set", "webPush.enabled=true"))
    assert env["WEB_PUSH_ENABLED"]["value"] == "true"
    ref = env["WEB_PUSH_VAPID_PRIVATE_KEY"]["valueFrom"]["secretKeyRef"]
    assert (ref["name"], ref["key"]) == (f"{_RELEASE}-core-web-push", "vapid_private_key")


def test_web_push_without_core_needs_a_named_secret() -> None:
    result = subprocess.run(
        [
            "helm",
            "template",
            _RELEASE,
            str(_CHART_DIR),
            *_BASE_OVERRIDES,
            "--set",
            "webPush.enabled=true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "webPush.secretName is empty" in result.stderr
    env = _backplane_env(
        _render("--set", "webPush.enabled=true", "--set", "webPush.secretName=my-push")
    )
    ref = env["WEB_PUSH_VAPID_PRIVATE_KEY"]["valueFrom"]["secretKeyRef"]
    assert (ref["name"], ref["key"]) == ("my-push", "vapid_private_key")


def _meho_deployment(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return next(
        d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == f"{_RELEASE}-meho"
    )


def test_core_ca_is_mounted_and_console_ca_file_set_when_chart_makes_tls() -> None:
    """Form 3 installs with chart-made TLS mount `<release>-core-ca` into backplane (#8181)."""
    docs = _render(*_CORE_ON, *_MADE_TLS)
    deployment = _meho_deployment(docs)
    pod_spec = deployment["spec"]["template"]["spec"]
    backplane = pod_spec["containers"][0]

    env = {entry["name"]: entry for entry in backplane.get("env", [])}
    assert env["CONSOLE_CA_FILE"]["value"] == "/var/run/meho/core-ca/ca.crt"

    mounts = {m["name"]: m for m in backplane.get("volumeMounts", [])}
    assert mounts["core-ca"] == {
        "name": "core-ca",
        "mountPath": "/var/run/meho/core-ca",
        "readOnly": True,
    }
    assert "subPath" not in mounts["core-ca"]

    volumes = {v["name"]: v for v in pod_spec.get("volumes", [])}
    assert volumes["core-ca"] == {
        "name": "core-ca",
        "configMap": {"name": _CA_MAP, "optional": True},
    }

    # The migrate init container does not need CONSOLE_CA_FILE or core-ca.
    for init_c in pod_spec.get("initContainers", []):
        assert all(e["name"] != "CONSOLE_CA_FILE" for e in init_c.get("env", []))
        assert all(m["name"] != "core-ca" for m in init_c.get("volumeMounts", []))


def test_core_ca_is_skipped_when_extra_env_sets_console_ca_file() -> None:
    """Operator or Form 2 `extraEnv` CONSOLE_CA_FILE wins without duplicate entries (#8181)."""
    docs = _render(
        *_CORE_ON,
        *_MADE_TLS,
        "--set",
        "extraEnv[0].name=CONSOLE_CA_FILE",
        "--set",
        "extraEnv[0].value=/var/run/meho/console-trust/ca.crt",
    )
    deployment = _meho_deployment(docs)
    pod_spec = deployment["spec"]["template"]["spec"]
    backplane = pod_spec["containers"][0]

    ca_envs = [e for e in backplane.get("env", []) if e["name"] == "CONSOLE_CA_FILE"]
    assert ca_envs == [{"name": "CONSOLE_CA_FILE", "value": "/var/run/meho/console-trust/ca.crt"}]
    assert all(m["name"] != "core-ca" for m in backplane.get("volumeMounts", []))
    assert all(v["name"] != "core-ca" for v in pod_spec.get("volumes", []))


def test_core_ca_is_not_mounted_when_chart_does_not_make_tls() -> None:
    """Bring-your-own TLS or no built-in core does not mount core-ca (#8181)."""
    for extra in (_CORE_ON, ()):
        docs = _render(*extra)
        deployment = _meho_deployment(docs)
        pod_spec = deployment["spec"]["template"]["spec"]
        backplane = pod_spec["containers"][0]
        assert all(e["name"] != "CONSOLE_CA_FILE" for e in backplane.get("env", []))
        assert all(m["name"] != "core-ca" for m in backplane.get("volumeMounts", []))
        assert all(v["name"] != "core-ca" for v in pod_spec.get("volumes", []))
