# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Chart-render checks for the built-in core's ``bootstrap`` Job (#4043).

The Job renders only with ``coreKeycloak.enabled``. It is a post-install and
post-upgrade hook at weight 10 under the hook ServiceAccount of the
``secrets`` Job, runs the backplane image with the ``keycloak`` stage, gets
every secret by ``secretKeyRef``, mounts the realm ConfigMap, and its plan
matches the Python model. The install notes name the first-login Secret, the
Keycloak admin's Secret and console, and never a value. Skips where
``helm`` is absent unless ``MEHO_REQUIRE_HELM=1``.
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

from meho_backplane.core.keycloak import Plan

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CHART_DIR = _REPO_ROOT / "deploy" / "charts" / "meho"
_REALM_FILE = _CHART_DIR / "charts" / "keycloak" / "files" / "meho-realm.json"
_RELEASE = "rel"
_TENANT = "3f1c2a7e-9b4d-4e2a-8c1f-5d6e7f8a9b0c"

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
    f"coreKeycloak.firstTenantId={_TENANT}",
]

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None and os.environ.get("MEHO_REQUIRE_HELM") != "1",
    reason="helm not installed; set MEHO_REQUIRE_HELM=1 to fail instead of skip",
)


def _run(*extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", _RELEASE, str(_CHART_DIR), *_BASE_OVERRIDES, *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def _render(*extra: str) -> list[dict[str, Any]]:
    result = _run(*extra)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _job(docs: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next(
        (
            d
            for d in docs
            if d["kind"] == "Job" and d["metadata"]["name"] == f"{_RELEASE}-core-bootstrap"
        ),
        None,
    )


def _container(job: dict[str, Any]) -> dict[str, Any]:
    container: dict[str, Any] = job["spec"]["template"]["spec"]["containers"][0]
    return container


def _env(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["name"]: e for e in _container(job)["env"]}


def test_core_keycloak_off_renders_no_bootstrap_job() -> None:
    assert _job(_render()) is None
    assert (
        _job(_render("--set", "corePostgres.enabled=true", "--set", "postgres.credentialsSecret="))
        is None
    )


def test_bootstrap_job_is_a_post_install_hook_under_the_hook_account() -> None:
    job = _job(_render(*_CORE_ON))
    assert job is not None
    annotations = job["metadata"]["annotations"]
    assert annotations["helm.sh/hook"] == "post-install,post-upgrade"
    assert annotations["helm.sh/hook-weight"] == "10"
    assert annotations["helm.sh/hook-delete-policy"] == "before-hook-creation,hook-succeeded"
    assert job["spec"]["backoffLimit"] == 3
    # A failed Job keeps its log until the next install or upgrade (#6336).
    assert "ttlSecondsAfterFinished" not in job["spec"]

    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == f"{_RELEASE}-core-bootstrap"
    assert pod["automountServiceAccountToken"] is True
    assert pod["restartPolicy"] == "Never"
    assert pod["securityContext"]["runAsNonRoot"] is True
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert labels.get("app.kubernetes.io/name") != "meho"

    container = _container(job)
    assert container["command"] == ["python", "-m", "meho_backplane.core.bootstrap", "keycloak"]
    assert container["image"] == "ghcr.io/evoila/meho:test"
    assert container["terminationMessagePolicy"] == "FallbackToLogsOnError"


def test_plan_names_keycloak_the_realm_file_and_the_first_login_secret() -> None:
    job = _job(_render(*_CORE_ON))
    assert job is not None
    plan = Plan.model_validate_json(_env(job)["MEHO_CORE_KEYCLOAK_PLAN"]["value"])
    assert plan.keycloak_url == f"http://{_RELEASE}-keycloak:8080/auth"
    assert plan.realm_file == "/opt/meho/realm/meho-realm.json"
    assert plan.first_login_secret == f"{_RELEASE}-core-first-login"
    assert plan.admin_username == "admin"
    assert "approver_username" not in _env(job)["MEHO_CORE_KEYCLOAK_PLAN"]["value"]
    assert plan.console_admin_secret == f"{_RELEASE}-core-console-admin"
    assert plan.console_admin_username == "console-admin"
    assert plan.ci.enabled is False
    assert plan.ci.secret_name == f"{_RELEASE}-core-ci-login"
    assert plan.tenants == ()

    custom = _job(
        _render(
            *_CORE_ON,
            "--set",
            "coreKeycloak.firstLogin.adminUsername=root-person",
            "--set",
            "coreKeycloak.firstLogin.consoleAdminUsername=kc-root",
            "--set",
            "coreKeycloak.ci.enabled=true",
            "--set",
            f"coreKeycloak.ci.tenantId={_TENANT}",
        )
    )
    assert custom is not None
    plan = Plan.model_validate_json(_env(custom)["MEHO_CORE_KEYCLOAK_PLAN"]["value"])
    assert plan.admin_username == "root-person"
    assert plan.console_admin_username == "kc-root"
    assert plan.ci.enabled is True
    assert plan.ci.tenant_id == _TENANT


def test_an_old_values_file_with_the_approver_login_key_still_renders() -> None:
    job = _job(_render(*_CORE_ON, "--set", "coreKeycloak.firstLogin.approverUsername=second"))
    assert job is not None
    raw = _env(job)["MEHO_CORE_KEYCLOAK_PLAN"]["value"]
    assert "approver" not in raw
    assert Plan.model_validate_json(raw).admin_username == "admin"


def test_extra_tenants_reach_the_plan_and_the_first_tenant_name_the_env() -> None:
    lab_b = "5d0f7a3e-1c2b-4e8d-9f6a-7b3c2d1e0f9a"
    job = _job(
        _render(
            *_CORE_ON,
            "--set",
            "coreKeycloak.tenantName=lab-a",
            "--set",
            "coreKeycloak.tenants[0].name=lab-b",
            "--set",
            f"coreKeycloak.tenants[0].id={lab_b}",
        )
    )
    assert job is not None
    env = _env(job)
    assert env["MEHO_REALM_TENANT_NAME"]["value"] == "lab-a"
    plan = Plan.model_validate_json(env["MEHO_CORE_KEYCLOAK_PLAN"]["value"])
    assert [(t.name, str(t.id)) for t in plan.tenants] == [("lab-b", lab_b)]


def test_secrets_come_by_reference_and_the_placeholders_have_values() -> None:
    job = _job(_render(*_CORE_ON))
    assert job is not None
    env = _env(job)
    refs = {
        name: (
            e["valueFrom"]["secretKeyRef"]["name"],
            e["valueFrom"]["secretKeyRef"]["key"],
            e["valueFrom"]["secretKeyRef"].get("optional", False),
        )
        for name, e in env.items()
        if "secretKeyRef" in e.get("valueFrom", {})
    }
    assert refs == {
        "MEHO_REALM_ADMIN_CLIENT_SECRET": (
            f"{_RELEASE}-core-keycloak-admin",
            "client_secret",
            False,
        ),
        "MEHO_REALM_WEB_CLIENT_SECRET": (f"{_RELEASE}-core-ui-auth", "client_secret", False),
        "MEHO_REALM_CHECK_RUNNER_CLIENT_SECRET": (
            f"{_RELEASE}-core-check-runner",
            "client_secret",
            False,
        ),
        "MEHO_CORE_BOOTSTRAP_CLIENT_ID": (f"{_RELEASE}-core-keycloak-bootstrap", "client_id", True),
        "MEHO_CORE_BOOTSTRAP_CLIENT_SECRET": (
            f"{_RELEASE}-core-keycloak-bootstrap",
            "client_secret",
            True,
        ),
    }
    assert env["MEHO_REALM_PUBLIC_URL"]["value"] == "https://meho.test"
    assert env["MEHO_REALM_TENANT_ID"]["value"] == _TENANT
    assert env["MEHO_REALM_TENANT_NAME"]["value"] == "main"
    assert env["POD_NAMESPACE"]["valueFrom"] == {"fieldRef": {"fieldPath": "metadata.namespace"}}
    placeholders = set(re.findall(r"\$\{([^}]*)\}", _REALM_FILE.read_text()))
    assert placeholders
    assert placeholders <= set(env)
    # No value of a secret kind is rendered in the Job.
    for e in env.values():
        if "value" in e:
            assert "SECRET" not in e["name"]


def test_your_own_bootstrap_secret_is_read_by_the_job_too() -> None:
    job = _job(_render(*_CORE_ON, "--set", "coreKeycloak.existingSecrets.bootstrap=my-boot"))
    assert job is not None
    env = _env(job)
    for name in ("MEHO_CORE_BOOTSTRAP_CLIENT_ID", "MEHO_CORE_BOOTSTRAP_CLIENT_SECRET"):
        assert env[name]["valueFrom"]["secretKeyRef"]["name"] == "my-boot"


def test_realm_file_is_mounted_from_the_subchart_configmap() -> None:
    docs = _render(*_CORE_ON)
    job = _job(docs)
    assert job is not None
    mounts = {m["name"]: m for m in _container(job)["volumeMounts"]}
    assert mounts["realm"]["mountPath"] == "/opt/meho/realm"
    assert mounts["realm"]["readOnly"] is True
    volumes = {v["name"]: v for v in job["spec"]["template"]["spec"]["volumes"]}
    assert volumes["realm"]["configMap"]["name"] == f"{_RELEASE}-keycloak-realm"
    assert [
        d
        for d in docs
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == f"{_RELEASE}-keycloak-realm"
    ]


def test_hook_role_may_read_and_patch_the_first_login_console_and_ci_secrets() -> None:
    role = next(
        d
        for d in _render(*_CORE_ON)
        if d["kind"] == "Role" and d["metadata"]["name"] == f"{_RELEASE}-core-bootstrap"
    )
    rule = next(r for r in role["rules"] if r["verbs"] == ["get", "patch"])
    assert f"{_RELEASE}-core-first-login" in rule["resourceNames"]
    assert f"{_RELEASE}-core-console-admin" in rule["resourceNames"]
    assert f"{_RELEASE}-core-ci-login" in rule["resourceNames"]
    assert role["metadata"]["annotations"]["helm.sh/hook"] == (
        "pre-install,pre-upgrade,post-install,post-upgrade"
    )


def test_keycloak_network_policy_admits_the_job_pod() -> None:
    """With the subchart's NetworkPolicy on, the Job must still reach Keycloak."""
    docs = _render(*_CORE_ON, "--set", "coreKeycloak.networkPolicy.enabled=true")
    policy = next(
        d
        for d in docs
        if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == f"{_RELEASE}-keycloak"
    )
    (rule,) = policy["spec"]["ingress"]
    job = _job(docs)
    assert job is not None
    job_labels = job["spec"]["template"]["metadata"]["labels"]
    admitted = [
        peer["podSelector"]["matchLabels"]
        for peer in rule["from"]
        if "podSelector" in peer
        and peer["podSelector"]["matchLabels"].items() <= job_labels.items()
    ]
    assert admitted == [
        {"app.kubernetes.io/instance": _RELEASE, "app.kubernetes.io/component": "core-bootstrap"}
    ]
    assert rule["ports"] == [{"port": "http", "protocol": "TCP"}]


def test_notes_name_the_first_login_secret_and_the_command_but_no_value() -> None:
    notes = (_CHART_DIR / "templates" / "NOTES.txt").read_text(encoding="utf-8")
    block = notes[notes.index("First login (built-in Keycloak)") :]
    assert '{{ printf "%s-core-first-login" .Release.Name }}' in block
    assert "kubectl -n {{ .Release.Namespace }} get secret" in block
    assert "-o jsonpath='{.data.admin_username}' | base64 -d" in block
    # The Secret keeps the names of the first install, so the notes read
    # them from it and never print the ones from values.
    assert ".Values.coreKeycloak.firstLogin." not in block
    assert (
        "meho login{{ if $madeTls }} --ca-file meho-ca.crt{{ end }} "
        "https://{{ .Values.coreKeycloak.hostname }}"
    ) in block
    assert "new password, a name and an email at the first login" in block
    assert "MEHO-Admins" in block
    assert "MEHO-Platform-Admins" in block
    assert "approver" not in block
    assert "{{- if .Values.coreKeycloak.enabled }}" in notes[: notes.index("First login")]


_SECRET_KEY_RE = re.compile(r"\.data\.(?!(?:admin_)?username\})")
_CLIPBOARD_TOOLS = ("pbcopy", "xclip -selection clipboard", "wl-copy")


def test_notes_send_secret_values_to_the_clipboard_not_the_screen() -> None:
    notes = (_CHART_DIR / "templates" / "NOTES.txt").read_text(encoding="utf-8")
    secret_lines = [
        line.strip()
        for line in notes.splitlines()
        if "base64 -d" in line and _SECRET_KEY_RE.search(line)
    ]
    assert len(secret_lines) >= 6
    for line in secret_lines:
        assert line.endswith(_CLIPBOARD_TOOLS), line
    for tool in _CLIPBOARD_TOOLS:
        assert any(line.endswith(tool) for line in secret_lines)
    assert "{.data.admin_password}" in notes
    assert "{.data.password}" in notes
    assert "{.data.key}" not in notes
    assert "without the last pipe" in notes


def test_notes_name_the_console_admin_secret_and_console() -> None:
    notes = (_CHART_DIR / "templates" / "NOTES.txt").read_text(encoding="utf-8")
    block = notes[notes.index("Keycloak admin console (realm meho)") :]
    block = block[: block.index("{{- end }}\n{{- if and .Values.checkRunner")]
    assert ".Values.coreKeycloak.firstLogin." not in block
    assert '{{ printf "%s-core-console-admin" .Release.Name }}' in block
    assert "-o jsonpath='{.data.username}' | base64 -d" in block
    assert "https://{{ .Values.coreKeycloak.hostname }}/auth/admin/master/console/#/meho" in block
    assert "coreKeycloak.ingress.exposeAdmin=true" in block
    assert "a user of realm master" in block


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--set", "coreKeycloak.ci.enabled=true"], "tenantId"),
        (
            ["--set", "coreKeycloak.ci.enabled=true", "--set", "coreKeycloak.ci.tenantId=nope"],
            "tenantId",
        ),
        (["--set", "coreKeycloak.firstLogin.adminUsername="], "adminUsername"),
        (["--set", "coreKeycloak.firstLogin.consoleAdminUsername="], "consoleAdminUsername"),
        (
            ["--set", "coreKeycloak.firstLogin.consoleAdminUsername=service-account-meho-admin"],
            "consoleAdminUsername",
        ),
        (
            ["--set", "coreKeycloak.firstLogin.adminUsername=Service-Account-x"],
            "adminUsername",
        ),
        (["--set", "coreKeycloak.firstLogin.other=x"], "other"),
    ],
    ids=[
        "ci-needs-tenant",
        "ci-bad-tenant",
        "empty-username",
        "empty-console-admin-username",
        "service-account-console-admin",
        "service-account-admin",
        "unknown-key",
    ],
)
def test_bad_values_fail_at_render(extra: list[str], message: str) -> None:
    result = _run(*_CORE_ON, *extra)
    assert result.returncode != 0
    assert message in result.stderr, result.stderr


# --- The company login (#4592) -----------------------------------------------

_DISCOVERY = "https://idp.test/application/o/meho/.well-known/openid-configuration"
_COMPANY_ON = [
    "--set",
    "coreKeycloak.companyLogin.enabled=true",
    "--set",
    f"coreKeycloak.companyLogin.discoveryUrl={_DISCOVERY}",
    "--set",
    "coreKeycloak.companyLogin.clientId=meho-keycloak",
    "--set",
    "coreKeycloak.companyLogin.clientSecret.secretName=company-login",
]


def test_company_login_off_adds_nothing_to_the_job() -> None:
    job = _job(_render(*_CORE_ON))
    assert job is not None
    env = _env(job)
    assert "MEHO_COMPANY_LOGIN_CLIENT_SECRET" not in env
    assert not any(name.startswith("MEHO_TARGET_SSRF") for name in env)
    raw = env["MEHO_CORE_KEYCLOAK_PLAN"]["value"]
    assert "company_login" not in raw
    assert Plan.model_validate_json(raw).company_login.enabled is False


def test_company_login_job_gets_the_trusted_networks_of_the_install() -> None:
    lists = [
        "config.targetSsrfAllowlist=10.20.0.0/16",
        "config.targetSsrfProtectedRanges=10.42.0.1",
    ]
    job = _job(_render(*_CORE_ON, *_COMPANY_ON, "--set", lists[0], "--set", lists[1]))
    assert job is not None
    env = _env(job)
    assert env["MEHO_TARGET_SSRF_ALLOWLIST"]["value"] == "10.20.0.0/16"
    assert env["MEHO_TARGET_SSRF_PROTECTED_RANGES"]["value"] == "10.42.0.1"


def test_company_login_plan_and_secret_by_reference() -> None:
    job = _job(
        _render(
            *_CORE_ON,
            *_COMPANY_ON,
            "--set",
            "coreKeycloak.companyLogin.clientSecret.secretKey=secret",
            "--set",
            "coreKeycloak.companyLogin.groupMap.Ops=MEHO-Operators",
            "--set",
            "coreKeycloak.companyLogin.groupMap.Readers=MEHO-Readers",
            "--set",
            "coreKeycloak.companyLogin.autoRedirect=false",
        )
    )
    assert job is not None
    env = _env(job)
    assert env["MEHO_COMPANY_LOGIN_CLIENT_SECRET"] == {
        "name": "MEHO_COMPANY_LOGIN_CLIENT_SECRET",
        "valueFrom": {"secretKeyRef": {"name": "company-login", "key": "secret"}},
    }
    plan = Plan.model_validate_json(env["MEHO_CORE_KEYCLOAK_PLAN"]["value"]).company_login
    assert plan.enabled is True
    assert plan.alias == "company"
    assert plan.display_name == "Company login"
    assert plan.discovery_url == _DISCOVERY
    assert plan.client_id == "meho-keycloak"
    assert plan.scopes == "openid profile email"
    assert plan.groups_claim == "groups"
    assert plan.group_map == {"Ops": "MEHO-Operators", "Readers": "MEHO-Readers"}
    assert plan.auto_redirect is False


def test_notes_print_the_redirect_address_for_the_company_login() -> None:
    notes = (_CHART_DIR / "templates" / "NOTES.txt").read_text(encoding="utf-8")
    block = notes[notes.index("Company login (built-in Keycloak)") :]
    assert (
        "https://{{ .Values.coreKeycloak.hostname }}/auth/realms/meho/broker/"
        "{{ .Values.coreKeycloak.companyLogin.alias }}/endpoint"
    ) in block
    assert "autoRedirect=false" in block
    head = notes[: notes.index("Company login (built-in Keycloak)")]
    assert head.rstrip().endswith("{{- if .Values.coreKeycloak.companyLogin.enabled }}")


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--set", "coreKeycloak.companyLogin.enabled=true"], "discoveryUrl"),
        (
            [*_COMPANY_ON, "--set", "coreKeycloak.companyLogin.clientSecret.secretName="],
            "secretName",
        ),
        ([*_COMPANY_ON, "--set", "coreKeycloak.companyLogin.clientId="], "clientId"),
        (
            [*_COMPANY_ON, "--set", "coreKeycloak.companyLogin.discoveryUrl=http://idp.test/x"],
            "discoveryUrl",
        ),
        ([*_COMPANY_ON, "--set", "coreKeycloak.companyLogin.alias=a b"], "alias"),
        ([*_COMPANY_ON, "--set", "coreKeycloak.companyLogin.scopes=profile email"], "scopes"),
        ([*_COMPANY_ON, "--set", "coreKeycloak.companyLogin.other=x"], "other"),
    ],
    ids=["needs-url", "needs-secret", "needs-client", "https-only", "alias", "openid", "unknown"],
)
def test_bad_company_login_values_fail_at_render(extra: list[str], message: str) -> None:
    result = _run(*_CORE_ON, *extra)
    assert result.returncode != 0
    assert message in result.stderr, result.stderr
