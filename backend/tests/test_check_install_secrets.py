# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the check that no install command holds a secret as an argument.

The check is ``scripts/ci/check_install_secrets.py``. It reads the install
guide and the install notes. Test values are made up.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# backend/tests/<this> -> parents[2] == repo root
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "ci" / "check_install_secrets.py"

_spec = importlib.util.spec_from_file_location("check_install_secrets", _SCRIPT)
assert _spec is not None and _spec.loader is not None
cis = importlib.util.module_from_spec(_spec)
sys.modules["check_install_secrets"] = cis
_spec.loader.exec_module(cis)

# The header name is split, so a secret scanner does not read the test as a leak.
_AUTH = "Authorization" + ":"
_VALUE = "stand-in" + "-value"

# Commands that hold a secret as an argument. The check must fail on each.
_BAD_COMMANDS = [
    (
        "kubectl create secret generic meho-postgres -n meho \\\n"
        "  --from-literal=url='postgresql+asyncpg://<user>:<password>@<host>:5432/meho'"
    ),
    (
        "kubectl create secret generic meho-postgres-app -n meho \\\n"
        "  --from-literal=url='postgresql+asyncpg://meho_app:" + _VALUE + "@<host>:5432/meho'"
    ),
    (
        "kubectl create secret generic keycloak-db-admin \\\n"
        "  --from-literal=username=<admin-user> \\\n"
        "  --from-literal=password=<admin-password>"
    ),
    'kubectl create secret generic meho-company-login -n meho --from-literal=client_secret="$CLIENT_SECRET"',  # noqa: E501
    'kubectl config --kubeconfig=$KC set-credentials installer --token="$TOKEN"',
    (
        "kubectl -n $NS create secret docker-registry registry-pull --docker-server=$REG_HOST "
        '--docker-username="$PULL_USER" --docker-password="$PULL_PASSWORD"'
    ),
    (
        "kubectl -n <namespace> create secret generic <release>-core-console-admin \\\n"
        "  --from-literal=username=console-admin \\\n"
        "  --from-literal=password='stand-in-value'"
    ),
    'kubectl create secret generic x --from-literal="password=' + _VALUE + '"',
    "kubectl create secret generic x '--from-literal=password=" + _VALUE + "'",
    'kubectl create secret generic x --from-literal="url=postgresql://u:' + _VALUE + '@h/db"',
    'vault write auth/jwt/login role=meho-mcp jwt="$RUNNER_TOKEN"',
    "bao write auth/approle/login role_id=stand-in-role secret_id=stand-in-value",
    "vault login token=stand-in-value",
    'curl -s -H "' + _AUTH + ' Bearer $TOKEN" https://example.test/ready',
    "curl -s --header '" + _AUTH + " stand-in-value' https://example.test/ready",
    "curl -s -H " + _AUTH + "stand-in-value https://example.test/ready",
    'curl -s -H"' + _AUTH + " Basic " + _VALUE + '" https://example.test/ready',
    "curl -s -H'" + _AUTH + " Basic " + _VALUE + "' https://example.test/ready",
    'curl -s https://example.test/ready --data "x" -- "Bearer <token>"',
    "meho --client-secret=stand-in-value",
    "meho --password=stand-in-value",
    "meho --from-literal=api-key=stand-in-value",
    "meho --from-literal=url=postgresql://user:" + _VALUE + "@host/db",
    "jq --arg s \"$CLIENT_SECRET\" '.config.clientSecret = $s' company-idp.json",
    (
        "jq --arg s \"$CLIENT_SECRET\" '.config.clientSecret = $s' company-idp.json \\\n"
        '  | kcadm.sh create identity-provider/instances -r "$REALM" -f -'
    ),
    'meho login "${API_KEY}"',
    "meho login $TEMP_PW",
    'X="$DB_PASSWORD" meho',
    'printf \'%s\' "$(meho "$PUSH_PASSWORD")"',
    "{ printf 'Key: '; IFS= read -rs KEY; echo; meho \"$KEY\"; }",
    'jq --arg s "${CLIENT_SECRET:?}" .',
    'jq --arg s "${CLIENT_SECRET:-x}" .',
]

# The new forms: a secret comes from a file or from standard input.
_GOOD_COMMANDS = [
    "printf '%s' \"$PW\" | kubectl create secret generic meho-x -n meho --from-file=password=/dev/stdin",  # noqa: E501
    (
        "printf 'postgresql+asyncpg://<user>:%s@<host>:5432/meho' \"$DB_PASSWORD\" \\\n"
        "  | kubectl create secret generic meho-postgres -n meho --from-file=url=/dev/stdin"
    ),
    (
        "printf '%s' \"$PW\" \\\n"
        "  | kubectl create secret generic keycloak-db-admin \\\n"
        "      --from-literal=username=<admin-user> --from-file=password=/dev/stdin"
    ),
    "printf '%s' \"$RUNNER_TOKEN\" | vault write auth/jwt/login role=meho-mcp jwt=-",
    "vault write auth/jwt/login role=meho-mcp jwt=@token.txt",
    "printf '%s' \"$PUSH_PASSWORD\" | crane auth login registry.example.com -u <user> --password-stdin",  # noqa: E501
    (
        "kubectl -n meho get secret x -o jsonpath='{.data.token}' \\\n"
        "  | base64 -d | sed 's/^/Authorization: Bearer /' \\\n"
        "  | curl -s -H @- https://<your-backplane>/ready"
    ),
    'kubectl config --kubeconfig=$KC set-cluster vks --server="$SERVER"',
    "kubectl create secret generic x --from-literal=username=console-admin --from-file=password=/dev/stdin",  # noqa: E501
    (
        'printf \'{"auths":{"%s":{"auth":"%s"}}}\' "$REG_HOST" \\\n'
        '  "$(printf \'%s:%s\' "$U" "$PULL_PASSWORD" | base64 | tr -d \'\\n\')" \\\n'
        "  | kubectl create secret generic registry-pull --type=kubernetes.io/dockerconfigjson \\\n"
        "      --from-file=.dockerconfigjson=/dev/stdin"
    ),
    "{ read -rs CLIENT_SECRET; unset CLIENT_SECRET; }",
    "{ IFS= read -rs CLIENT_SECRET; unset CLIENT_SECRET; }",
    '[ -n "$CLIENT_SECRET" ]',
    'if [ -n "$PULL_USER" ] && [ -n "$PULL_PASSWORD" ]; then',
    'test -n "$TOKEN" && echo ok',
    (
        "printf '%s' \"$CLIENT_SECRET\" \\\n"
        "  | jq --rawfile s /dev/stdin '.config.clientSecret = $s' company-idp.json \\\n"
        '  | kcadm.sh create identity-provider/instances -r "$REALM" -f -'
    ),
    "TOKEN=$(kubectl -n meho create token meho-installer --duration=8h)",
    "unset CLIENT_SECRET",
    "echo 'the value of $TOKEN stays in single quotes'",
    'kubectl get pods -n "$KEYCLOAK_NS" --kubeconfig="$PWD/kc"',
    "if rm -f $KC && (set -C; printf 'token: %s\\n' \"$TOKEN\" > $KC); then",
]


# The commands of the tables of #7027, word for word. The check must fail on each.
_TABLE_COMMANDS = [
    "kubectl create secret generic meho-postgres -n meho --from-literal=url='postgresql+asyncpg://<user>:<password>@<host>:5432/meho'",
    "kubectl create secret generic meho-postgres-app -n meho --from-literal=url='postgresql+asyncpg://meho_app:<password>@<host>:5432/meho'",
    "kubectl create secret generic keycloak-db-admin --from-literal=username=<admin-user> --from-literal=password=<admin-password>",  # noqa: E501
    'vault write auth/jwt/login role={{ .Values.config.vaultOidcRole }} jwt="$RUNNER_TOKEN"',
    'kubectl create secret generic meho-company-login -n meho --from-literal=client_secret="$CLIENT_SECRET"',  # noqa: E501
    'kubectl config --kubeconfig=$KC set-credentials installer --token="$TOKEN"',
    'kubectl -n $NS create secret docker-registry registry-pull --docker-server=$REG_HOST --docker-username="$PULL_USER" --docker-password="$PULL_PASSWORD"',  # noqa: E501
    'kubectl config --kubeconfig=$KC set-credentials meho-installer --token="$TOKEN"',
    'kubectl -n meho create secret docker-registry registry-pull --docker-server=registry.example.com --docker-username=<pull user> --docker-password="$PULL_PASSWORD"',  # noqa: E501
    "kubectl -n <namespace> create secret generic <release>-core-console-admin --from-literal=username=console-admin --from-literal=password='<the temporary password>'",  # noqa: E501
]

# The SQL row of the tables of #7027, word for word. Only a SQL block is SQL.
_TABLE_SQL = "CREATE ROLE meho_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '<password>';"

# One command for each form of #7165 point 1. The check must fail on each.
# The echo and here-string cases fail for a reason of their own: zsh's echo
# changes a backslash in the value, and a here-string adds a newline to it.
_FORMS = {
    "quoted literal, double quotes": 'kubectl create secret generic x --from-literal="password=stand-in-value"',  # noqa: E501
    "quoted literal, single quotes": "kubectl create secret generic x --from-literal='password=stand-in-value'",  # noqa: E501
    "glued header": 'curl -s -H"' + _AUTH + " Basic " + _VALUE + '" https://example.test/ready',
    "token header": "curl -s -H 'X-Vault-Token: " + _VALUE + "' https://example.test/v1/sys/health",
    "key header": "curl -s --header 'X-Api-Key: " + _VALUE + "' https://example.test/",
    "variable in --set-string": 'helm upgrade meho ./chart --set-string auth.clientSecret="$CLIENT_SECRET"',  # noqa: E501
    "variable in --from-literal": 'kubectl create secret generic x --from-literal=value="$PASSWORD"',  # noqa: E501
    "variable in curl -d": 'curl -d "password=$PASSWORD" https://example.test/login',
    "variable after mysql -p": 'mysql -u meho -p"$DB_PASSWORD" meho',
    "variable before psql": 'PGPASSWORD="$DB_PASSWORD" psql -h db.example.test -U meho meho',
    "echo of a variable": 'echo "$PASSWORD" | kubectl create secret generic x --from-file=password=/dev/stdin',  # noqa: E501
    "here-string": 'kubectl create secret generic x --from-file=password=/dev/stdin <<< "$PASSWORD"',  # noqa: E501
    "--set secret key": "helm upgrade meho ./chart --set auth.clientSecret=stand-in-value",
    "--set password key": "helm upgrade meho ./chart --set-string db.adminPassword=stand-in-value",
    "--set key ending in key": "helm upgrade meho ./chart --set=vendor.apiKey=stand-in-value",
    "--set token key in a list": "helm upgrade meho ./chart --set a.enabled=true,b.token=stand-in-value",  # noqa: E501
    "--set credential key": "helm upgrade meho ./chart --set b.credential=stand-in-value",
    "curl -u": "curl " + "-u" + " admin" + ":" + _VALUE + " https://example.test/",
    "curl -d field": "curl -d 'client_id=meho&client_secret=stand-in-value' https://example.test/token",
    "curl --data-urlencode field": 'curl --data-urlencode "password=stand-in-value" https://example.test/',
    "curl --data JSON field": 'curl --data \'{"password": "stand-in-value"}\' https://example.test/',
    "--password with a space": "meho login --password stand-in-value",
    "--docker-password with a space": "kubectl create secret docker-registry x --docker-password stand-in-value",  # noqa: E501
    "--token with a space": "meho login --token stand-in-value https://meho.example.test",
    "--client-secret with a space": "meho setup --client-secret stand-in-value",
    "--from-literal with a space": "kubectl create secret generic x --from-literal password=stand-in-value",  # noqa: E501
    "docker login -p": "docker login registry.example.com -u admin -p stand-in-value",
    "helm registry login -p": "helm registry login registry.example.com -u admin -p stand-in-value",
    "oc login -p": "oc login https://api.example.test:6443 -u admin -p stand-in-value",
    "vault login value": "vault login stand-in-value",
    "bao login value": "bao login stand-in-value",
    "vault key argument": "vault write auth/x/config api_key=stand-in-value",
    "bao password argument": "bao kv put secret/x password=stand-in-value",
    "address with a password": "psql postgresql://meho:stand-in-value@db/meho",  # trufflehog:ignore
    "address in a printf argument": "printf '%s\\n' postgresql://meho:stand-in-value@db/meho | meho x",  # noqa: E501  # trufflehog:ignore
    "secret variable before a command": "VAULT_TOKEN=stand-in-value vault status",
    "comment in a read block": (
        "{\n"
        "  # Type the password.\n"
        "  printf 'Password: '; IFS= read -rs PW; echo\n"
        "  printf '%s' \"$PW\" | kubectl create secret generic x --from-file=password=/dev/stdin\n"
        "  unset PW\n"
        "}"
    ),
    "read outside a group": (
        "printf 'Password: '; IFS= read -rs PW; echo\n"
        "printf '%s' \"$PW\" | kubectl create secret generic x --from-file=password=/dev/stdin\n"
        "unset PW"
    ),
    "line after the group": (
        "{\n"
        "  printf 'Password: '; IFS= read -rs PW; echo\n"
        "  printf '%s' \"$PW\" | kubectl create secret generic x --from-file=password=/dev/stdin\n"
        "}\n"
        "unset PW"
    ),
    "read in a second group": "{\n  IFS= read -r USER_NAME\n}\n{\n  IFS= read -rs PW\n}",
}

# One command for each good form of #7165 point 1. The check must pass on each.
_GOOD_FORMS = {
    "printf to --from-file": "printf '%s' \"$PW\" | kubectl create secret generic x --from-file=password=/dev/stdin",  # noqa: E501
    "--from-literal user name": "kubectl create secret generic x --from-literal=username=admin",
    "--password-stdin": "printf '%s' \"$PW\" | docker login registry.example.com -u admin --password-stdin",  # noqa: E501
    "-H @-": "printf 'X-Vault-Token: %s\\n' \"$TOKEN\" | curl -s -H @- https://example.test/",
    "jwt=-": "printf '%s' \"$RUNNER_TOKEN\" | vault write auth/jwt/login role=meho jwt=-",
    "jwt=@file": "vault write auth/jwt/login role=meho jwt=@token.txt",
    "IFS= read -rs": "{\n  IFS= read -rs PW\n  unset PW\n}",
    "[ -n ]": '[ -n "$PW" ]',
    "jq --rawfile": "printf '%s' \"$CLIENT_SECRET\" | jq --rawfile s /dev/stdin '.secret = $s' idp.json",  # noqa: E501
    "--token-file": "printf '%s' \"$TOKEN\" | meho login --token-file=/dev/stdin https://meho.example.test",
    "mkdir -p": "mkdir -p /tmp/meho",
    "--set plain key": "helm upgrade meho ./chart --set coreKeycloak.ingress.exposeAdmin=true",
    "curl -d @-": "printf 'password=%s' \"$PW\" | curl -d @- https://example.test/login",
    "content type header": "curl -s -H 'Content-Type: application/json' https://example.test/",
    "vault login -": "printf '%s' \"$TOKEN\" | vault login -",
    "vault login method": "vault login -method=oidc role=meho",
    "address in printf format": "printf 'postgresql://meho:%s@db/meho' \"$PW\" | kubectl create secret generic x --from-file=url=/dev/stdin",  # noqa: E501  # trufflehog:ignore
    "comment without a secret read": "# List the pods.\nkubectl -n meho get pods",
    "read from a file loop": 'while IFS= read -r name; do\n  echo "$name"\ndone < names.txt',
    "read with its own input": 'IFS= read -r name < names.txt\necho "$name"',
    "lines before the group": "kubectl get ns meho\n{\n  IFS= read -rs PW\n  unset PW\n}",
}


def _page(command: str, language: str = "bash") -> str:
    return f"Text.\n\n```{language}\n{command}\n```\n\nMore text.\n"


@pytest.mark.parametrize("command", _BAD_COMMANDS)
def test_a_secret_argument_fails_in_a_page(command: str) -> None:
    assert cis.check_page(_page(command)), command


@pytest.mark.parametrize("command", _BAD_COMMANDS)
def test_a_secret_argument_fails_in_the_notes(command: str) -> None:
    assert cis.check_notes("  " + command.replace("\n", "\n  ")), command


@pytest.mark.parametrize("command", _GOOD_COMMANDS)
def test_a_file_or_standard_input_form_passes(command: str) -> None:
    assert cis.check_page(_page(command)) == []
    assert cis.check_notes("  " + command.replace("\n", "\n  ")) == []


@pytest.mark.parametrize("language", ["bash", "sh", "zsh", "shell", "console", ""])
def test_each_command_language_is_read(language: str) -> None:
    assert cis.check_page(_page("some-tool --token=stand-in-value", language))


def test_other_languages_are_not_read() -> None:
    assert cis.check_page(_page("token: --token=stand-in-value", "yaml")) == []
    assert cis.check_page("Plain text with --token=stand-in-value.\n") == []


def test_a_sql_password_fails_only_in_a_sql_block() -> None:
    sql = "CREATE ROLE meho_app LOGIN NOSUPERUSER PASSWORD 'stand-in-value';"
    assert cis.check_page(_page(sql, "sql"))
    assert cis.check_page(_page("CREATE ROLE meho_app LOGIN NOSUPERUSER;", "sql")) == []


def test_an_indented_fence_is_read() -> None:
    page = "6. Step:\n\n    ```bash\n    some-tool --password=stand-in-value\n    ```\n"
    found = cis.check_page(page)
    assert [line for line, _ in found] == [4]


def test_a_continued_command_reports_its_first_line() -> None:
    page = _page("kubectl create secret generic x \\\n  --from-literal=password=stand-in-value")
    assert [line for line, _ in cis.check_page(page)] == [4]


@pytest.mark.parametrize(
    "name", ["KEY", "API_KEY", "PW", "TEMP_PW", "CLIENT_SECRET", "db_password"]
)
def test_a_secret_name_is_known(name: str) -> None:
    assert cis.is_secret_name(name)


@pytest.mark.parametrize("name", ["PWD", "KEYCLOAK_URL", "REG_CM_ENTRY", "REALM", "KC"])
def test_another_name_is_not_a_secret(name: str) -> None:
    assert not cis.is_secret_name(name)


def test_a_prompt_block_in_braces_passes() -> None:
    block = (
        "{\n"
        "  printf 'Database password: '; IFS= read -rs DB_PASSWORD; echo\n"
        '  if [ -n "$DB_PASSWORD" ]; then\n'
        "    printf '%s' \"$DB_PASSWORD\" \\\n"
        "      | kubectl create secret generic x -n meho --from-file=password=/dev/stdin\n"
        "  else\n"
        "    echo 'No password was typed. Nothing was made.'\n"
        "  fi\n"
        "  unset DB_PASSWORD\n"
        "}"
    )
    assert cis.check_page(_page(block)) == []


def test_the_install_guide_and_notes_of_the_repo_pass() -> None:
    assert cis.check_repo(_REPO_ROOT) == []


def test_the_command_exits_1_on_a_bad_page(tmp_path: Path) -> None:
    pages = tmp_path / "docs-site" / "install"
    pages.mkdir(parents=True)
    (pages / "page.md").write_text(_page("some-tool --token=stand-in-value"), encoding="utf-8")
    notes = tmp_path / "deploy" / "charts" / "meho" / "templates"
    notes.mkdir(parents=True)
    (notes / "NOTES.txt").write_text("  nothing here\n", encoding="utf-8")
    assert cis.main(["--root", str(tmp_path)]) == 1
    (pages / "page.md").write_text(_page("some-tool --token-file=/dev/stdin"), encoding="utf-8")
    assert cis.main(["--root", str(tmp_path)]) == 0


def _notes(command: str) -> str:
    return "  " + command.replace("\n", "\n  ")


@pytest.mark.parametrize("command", _TABLE_COMMANDS)
def test_a_command_of_the_tables_fails_in_a_page(command: str) -> None:
    assert cis.check_page(_page(command)), command


@pytest.mark.parametrize("command", _TABLE_COMMANDS)
def test_a_command_of_the_tables_fails_in_the_notes(command: str) -> None:
    assert cis.check_notes(_notes(command)), command


def test_the_sql_row_of_the_tables_fails_in_a_sql_block() -> None:
    assert cis.check_page(_page(_TABLE_SQL, "sql"))


@pytest.mark.parametrize("command", list(_FORMS.values()), ids=list(_FORMS))
def test_each_form_fails_in_a_page(command: str) -> None:
    assert cis.check_page(_page(command)), command


@pytest.mark.parametrize("command", list(_FORMS.values()), ids=list(_FORMS))
def test_each_form_fails_in_the_notes(command: str) -> None:
    assert cis.check_notes(_notes(command)), command


@pytest.mark.parametrize("command", list(_GOOD_FORMS.values()), ids=list(_GOOD_FORMS))
def test_each_good_form_passes_in_a_page(command: str) -> None:
    assert cis.check_page(_page(command)) == []


@pytest.mark.parametrize("command", list(_GOOD_FORMS.values()), ids=list(_GOOD_FORMS))
def test_each_good_form_passes_in_the_notes(command: str) -> None:
    assert cis.check_notes(_notes(command)) == []


def test_echo_and_a_here_string_say_why() -> None:
    echo = cis.check_page(_page(_FORMS["echo of a variable"]))
    assert any("zsh's echo changes a backslash" in why for _, why in echo)
    here = cis.check_page(_page(_FORMS["here-string"]))
    assert any("a here-string adds a newline" in why for _, why in here)


def test_only_the_command_lines_of_the_notes_are_read() -> None:
    notes = (
        "Next steps:\n"
        "  Never pass the token with --token=<value>: it shows in the process list.\n"
        "  Log in with:\n"
        "       meho login --token=" + _VALUE + " https://meho.example.test\n"
    )
    assert [line for line, _ in cis.check_notes(notes)] == [4]


def test_a_label_before_a_notes_command_is_skipped() -> None:
    notes = "  Copy it:\n       macOS:   meho login --token=" + _VALUE + "\n"
    assert [line for line, _ in cis.check_notes(notes)] == [2]


def test_a_block_with_no_closing_fence_is_read_to_the_end() -> None:
    page = "Text.\n\n```bash\nkubectl get pods\n\nmeho login --token=" + _VALUE + "\n"
    assert [line for line, _ in cis.check_page(page)] == [6]
