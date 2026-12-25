# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``winsrv.forest.create`` and ``winsrv.forest.status``.

The server is a fake that answers each script. The tests check the order of
the steps, that a bad state stops before anything changes, that the recovery
password reaches only standard input, and that an unclear answer is never
shown as success.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import asyncssh
import pytest

from meho_backplane.broadcast.events import classify_op
from meho_backplane.connectors._shared.vault_creds import TargetSecretForbiddenError
from meho_backplane.connectors.base import ConnectorInvalidParamsError
from meho_backplane.connectors.winsrv import WINSRV_OPS, WinsrvConnector
from meho_backplane.connectors.winsrv.ops_forest import (
    CREATE_OP_ID,
    STATUS_OP_ID,
    ForestCreateError,
    winsrv_forest_create,
    winsrv_forest_status,
)
from meho_backplane.operations._errors import result_connector_error
from meho_backplane.operations._preview import _PREVIEW_BUILDERS, PreviewContext
from meho_backplane.operations._validate import validate_params
from meho_backplane.settings import get_settings

_PASSWORD = "Mäde-up'; Remove-Item x #\u2019"
_LOAD = "meho_backplane.connectors.winsrv.ops_forest.load_param_secret_data"
_PARAMS = {
    "domain_name": "ad.example.test",
    "netbios_name": "example",
    "recovery_password_ref": "tenants/a/forest#recovery",
}
_TARGET = SimpleNamespace(
    name="dc-1", host="dc.test.invalid", port=22, secret_ref="tenants/a/login", tenant_id="a"
)
_OPERATOR: Any = SimpleNamespace(sub="person-1", tenant_id="a")

_FRESH = {
    "computer_name": "DC1",
    "domain_role": 2,
    "part_of_domain": False,
    "domain": "WORKGROUP",
    "role_installed": True,
    "services": {},
    "sysvol_ready": False,
    "forest": None,
}
_READY = {
    **_FRESH,
    "domain_role": 5,
    "part_of_domain": True,
    "domain": "ad.example.test",
    "services": {"NTDS": "Running", "ADWS": "Running", "Netlogon": "Running", "DNS": "Running"},
    "sysvol_ready": True,
    "forest": {"root_domain": "ad.example.test", "mode": "Windows2016Forest"},
}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass
class _Server:
    """Answers the status, check and install script. An exception is raised."""

    status: Any = field(default_factory=lambda: dict(_FRESH))
    check: Any = field(default_factory=lambda: {"ok": True})
    install: Any = field(default_factory=lambda: {"ok": True, "restart": True})
    steps: list[str] = field(default_factory=list)
    scripts: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    stdin: list[str | None] = field(default_factory=list)

    async def run(self, _target: Any, command: str, **kwargs: Any) -> Any:
        script = base64.b64decode(command.rsplit(" ", 1)[1]).decode("utf-16-le")
        step = (
            "install"
            if "Install-ADDSForest" in script
            else "check"
            if "Test-ADDSForestInstallation" in script
            else "status"
        )
        self.steps.append(step)
        self.scripts.append(script)
        self.commands.append(command)
        self.stdin.append(kwargs.get("stdin"))
        answer = getattr(self, step)
        if isinstance(answer, BaseException):
            raise answer
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return SimpleNamespace(stdout=text, stderr="", exit_status=0)


async def _create(
    server: _Server,
    params: dict[str, Any] | None = None,
    *,
    secret: Any = None,
    operator: Any = _OPERATOR,
) -> dict[str, Any]:
    connector = WinsrvConnector()
    load = AsyncMock(return_value={"recovery": _PASSWORD} if secret is None else secret)
    if isinstance(secret, BaseException):
        load = AsyncMock(side_effect=secret)
    with patch.object(connector, "_run_command", server.run), patch(_LOAD, load):
        return await winsrv_forest_create(connector, _TARGET, params or _PARAMS, operator)


async def _status(server: _Server) -> dict[str, Any]:
    connector = WinsrvConnector()
    with patch.object(connector, "_run_command", server.run):
        return await winsrv_forest_status(connector, _TARGET, {}, _OPERATOR)


async def _preview(server: _Server) -> dict[str, Any] | None:
    connector = WinsrvConnector()
    context = PreviewContext(
        descriptor=SimpleNamespace(op_id=CREATE_OP_ID),  # type: ignore[arg-type]
        params=_PARAMS,
        target=_TARGET,
        connector_instance=connector,
        operator=_OPERATOR,
    )
    with patch.object(connector, "_run_command", server.run):
        return await _PREVIEW_BUILDERS[CREATE_OP_ID](context)


# --- create -----------------------------------------------------------------


async def test_create_reads_checks_installs_and_restarts() -> None:
    server = _Server()
    answer = await _create(server)
    assert server.steps == ["status", "check", "install"]
    assert answer["outcome"] == "restarting"
    assert answer["restart_in_seconds"] == 15
    assert answer["netbios_name"] == "EXAMPLE"
    assert answer["status_operation"] == STATUS_OP_ID
    for script in server.scripts[1:]:
        assert "DomainName = 'ad.example.test'" in script
        assert "NoRebootOnCompletion = $true" in script
    assert "shutdown.exe /r" not in server.scripts[1]
    assert "if ($ok) { & shutdown.exe /r /t 15" in server.scripts[2]


async def test_password_goes_only_on_standard_input() -> None:
    server = _Server()
    answer = await _create(server)
    encoded = base64.b64encode(_PASSWORD.encode()).decode()
    assert server.stdin == [None, encoded + "\n", encoded + "\n"]
    for text in (*server.scripts, *server.commands, json.dumps(answer, ensure_ascii=False)):
        assert _PASSWORD not in text
        assert encoded not in text


async def test_create_again_on_the_same_forest_changes_nothing() -> None:
    server = _Server(status={**_READY, "domain": "AD.Example.Test"})
    answer = await _create(server)
    assert answer["outcome"] == "already_done"
    assert server.steps == ["status"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"domain_role": 5, "part_of_domain": True, "domain": "other.test"}, "another domain"),
        ({"domain_role": 4, "part_of_domain": True, "domain": None}, "another domain"),
        ({"domain_role": 3, "part_of_domain": True, "domain": "other.test"}, "member of a domain"),
        ({"part_of_domain": None}, "member of a domain"),
        ({"role_installed": False}, "not installed"),
        ({"role_installed": None}, "not installed"),
        ({"domain_role": None}, "did not say"),
        ({"domain_role": True}, "did not say"),
        ({"domain_role": 9}, "did not say"),
    ],
)
async def test_a_wrong_or_unreadable_server_is_refused_before_any_change(
    changes: dict[str, Any], message: str
) -> None:
    server = _Server(status={**_FRESH, **changes})
    with pytest.raises(ForestCreateError, match=message):
        await _create(server)
    assert server.steps == ["status"]


@pytest.mark.parametrize("answer", [{"ok": False}, {"ok": "True"}, {}, [], None])
async def test_a_failed_check_stops_before_the_install(answer: Any) -> None:
    server = _Server(check=answer)
    with pytest.raises(ForestCreateError, match="Nothing was changed") as error:
        await _create(server)
    assert server.steps == ["status", "check"]
    assert "dcpromo.log" in str(error.value.remediation)


@pytest.mark.parametrize("answer", [{"ok": False}, {"restart": True}, [], None])
async def test_a_failed_install_is_an_error(answer: Any) -> None:
    with pytest.raises(ForestCreateError, match="half changed"):
        await _create(_Server(install=answer))


@pytest.mark.parametrize(
    "answer", [TimeoutError(), OSError("gone"), asyncssh.ConnectionLost("gone"), "", "not json"]
)
async def test_a_lost_answer_says_the_outcome_is_unknown(answer: Any) -> None:
    with pytest.raises(ForestCreateError, match="may exist or not") as error:
        await _create(_Server(install=answer))
    assert STATUS_OP_ID in str(error.value.remediation)


@pytest.mark.parametrize("restart", [False, None])
async def test_a_restart_that_did_not_start_is_said(restart: Any) -> None:
    answer = await _create(_Server(install={"ok": True, "restart": restart}))
    assert answer["outcome"] == "restart_needed"
    assert answer["restart_in_seconds"] is None


@pytest.mark.parametrize(
    "data", [{}, {"recovery": ""}, {"recovery": "\n"}, {"recovery": 5}, {"other": "x"}]
)
async def test_a_secret_without_a_password_stops_before_the_check(data: dict[str, Any]) -> None:
    server = _Server()
    with pytest.raises(ConnectorInvalidParamsError):
        await _create(server, secret=data)
    assert server.steps == ["status"]


async def test_a_secret_of_another_tenant_stops_before_the_check() -> None:
    server = _Server()
    refused = TargetSecretForbiddenError(
        target_name="dc-1", secret_ref="tenants/b/forest", refused_by="tenant_scope"
    )
    with pytest.raises(TargetSecretForbiddenError):
        await _create(
            server,
            {**_PARAMS, "recovery_password_ref": "tenants/b/forest#recovery"},
            secret=refused,
        )
    assert server.steps == ["status"]


async def test_the_secret_is_read_as_the_caller_from_the_named_path() -> None:
    connector = WinsrvConnector()
    load = AsyncMock(return_value={"recovery": _PASSWORD})
    with patch.object(connector, "_run_command", _Server().run), patch(_LOAD, load):
        await winsrv_forest_create(connector, _TARGET, _PARAMS, _OPERATOR)
    asked, operator = load.await_args.args  # type: ignore[union-attr]
    assert asked.secret_ref == "tenants/a/forest"
    assert operator is _OPERATOR


async def test_without_a_login_the_secret_is_not_read() -> None:
    with pytest.raises(ConnectorInvalidParamsError):
        await _create(_Server(), operator=None)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("domain_name", ""),
        ("domain_name", None),
        ("domain_name", "single"),
        ("domain_name", "ad.example.test\n"),
        ("domain_name", "ad.example.test'; Stop-Computer"),
        ("domain_name", "a" * 60 + ".test"),
        ("netbios_name", "SIXTEENCHARSLONG"),
        ("netbios_name", "A.B"),
        ("netbios_name", 5),
        ("recovery_password_ref", "Only-A-Password"),
        ("recovery_password_ref", "a#b#c"),
        ("recovery_password_ref", None),
    ],
)
async def test_a_bad_input_is_refused_and_not_repeated(name: str, value: Any) -> None:
    server = _Server()
    params = {**_PARAMS, name: value}
    with pytest.raises(ConnectorInvalidParamsError) as error:
        await _create(server, params)
    assert server.steps == []
    if isinstance(value, str) and value:
        assert value not in str(error.value)
    schema = next(op.parameter_schema for op in WINSRV_OPS if op.op_id == CREATE_OP_ID)
    if not str(value).endswith("\n"):  # JSON Schema's $ also matches before a last newline.
        assert validate_params(schema, params)


async def test_the_error_answer_holds_no_password_and_no_server_text() -> None:
    server = _Server(install={"ok": False, "text": f"bad password {_PASSWORD}"})
    with pytest.raises(ForestCreateError) as error:
        await _create(server)
    answer = result_connector_error(CREATE_OP_ID, error.value, 1.0).model_dump_json()
    assert "half changed" in answer
    assert "bad password" not in answer
    assert "Remove-Item" not in answer


# --- approval ---------------------------------------------------------------


async def test_the_approval_card_shows_the_server_and_changes_nothing() -> None:
    server = _Server()
    card = await _preview(server)
    assert card is not None
    radius = card["blast_radius"]
    assert radius["object"]["computer_name"] == "DC1"
    assert radius["object"]["target"] == "dc-1"
    assert radius["object"]["new_forest"] == "ad.example.test"
    assert radius["irreversibility"] == "permanent"
    assert {child["kind"] for child in radius["children"]} >= {"restart", "dns_server"}
    assert server.steps == ["status"]


@pytest.mark.parametrize(
    "status", [_READY, {**_FRESH, "role_installed": False}, OSError("gone"), "not json"]
)
async def test_no_approval_card_for_a_server_that_cannot_take_the_forest(status: Any) -> None:
    with pytest.raises((ForestCreateError, OSError, RuntimeError)):
        await _preview(_Server(status=status))


def test_create_is_destructive_and_waits_for_a_person() -> None:
    op = next(op for op in WINSRV_OPS if op.op_id == CREATE_OP_ID)
    assert (op.safety_level, op.requires_approval) == ("destructive", True)
    assert classify_op(CREATE_OP_ID) == "credential_write"
    assert op.parameter_schema["properties"]["recovery_password_ref"]["x-meho-secret-ref"] is True


# --- status -----------------------------------------------------------------


async def test_status_of_a_working_controller_is_ready() -> None:
    answer = await _status(_Server(status=_READY))
    assert answer["ready"] is True
    assert answer["role"] == "primary_domain_controller"
    assert answer["forest_root_domain"] == "ad.example.test"


@pytest.mark.parametrize(
    "changes",
    [
        {"sysvol_ready": False},
        {"sysvol_ready": None},
        {"forest": None},
        {"forest": []},
        {"services": None},
        {"services": {**_READY["services"], "ADWS": "Stopped"}},  # type: ignore[dict-item]
    ],
)
async def test_status_is_not_ready_when_one_part_is_missing(changes: dict[str, Any]) -> None:
    answer = await _status(_Server(status={**_READY, **changes}))
    assert answer["reachable"] is True
    assert answer["ready"] is False


async def test_status_of_a_new_server() -> None:
    answer = await _status(_Server())
    assert answer["is_domain_controller"] is False
    assert answer["domain"] is None
    assert answer["ready"] is False


@pytest.mark.parametrize("lost", [TimeoutError(), OSError("x"), asyncssh.ConnectionLost("x")])
async def test_status_during_the_restart_says_not_reachable(lost: Exception) -> None:
    answer = await _status(_Server(status=lost))
    assert answer == {"reachable": False, "ready": False, "is_domain_controller": None}


async def test_a_refused_login_is_an_error_not_a_restart() -> None:
    with pytest.raises(asyncssh.PermissionDenied):
        await _status(_Server(status=asyncssh.PermissionDenied("no")))
