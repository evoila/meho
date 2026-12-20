# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A script run as root is its own operation, ``linux.script.run_as_root`` (#3551).

Before, root was the ``use_sudo`` parameter of ``linux.script.run``, which no
level, grant or approval rule could see. These tests check:

* the two operations have the same parameters, none of them ``use_sudo``,
  and their own level: ``dangerous`` for the run as the SSH login,
  ``destructive`` for the run as root;
* only the root run carries the root-shell mark, and its card has a
  well-formed ``blast_radius`` block, so it stays ``destructive``;
* a grant allows one and refuses the other, both ways, and a grant of a
  second tenant changes nothing;
* ``linux.script.run`` refuses a ``use_sudo`` that a request kept from
  before the split, before it reads Vault or opens SSH.
"""

from __future__ import annotations

import types
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import jsonschema
import pytest

import meho_backplane.connectors.linux  # noqa: F401 -- import for registry side-effects
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.permissions import resolve_verdict
from meho_backplane.broadcast.events import classify_op
from meho_backplane.connectors.linux import LinuxSshConnector
from meho_backplane.connectors.linux.ops_write import (
    WRITE_OPS,
    LinuxWriteSafetyError,
    _linux_script_run_as_root_preview,
    _linux_script_run_preview,
    linux_script_run,
    linux_script_run_as_root,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentPermission, PermissionVerdict, Tenant
from meho_backplane.op_classes import is_root_shell
from meho_backplane.operations._preview import (
    blast_radius_missing_reason,
    has_blast_radius_preview,
)
from meho_backplane.operations.attribute_rules import LEVELS
from meho_backplane.settings import get_settings

_PLAIN = "linux.script.run"
_ROOT = "linux.script.run_as_root"
_TENANT_A = uuid.UUID("35510000-0000-0000-0000-00000000000a")
_TENANT_B = uuid.UUID("35510000-0000-0000-0000-00000000000b")
_AGENT = "agent:script-split-test"
_SUDO_VALUE = "made-up-sudo-value-3551-zzq"  # gitleaks:allow -- synthetic
_TARGET = types.SimpleNamespace(
    name="linux-split-test", host="linux-split.test.invalid", port=22, secret_ref="s/x"
)


def _op(op_id: str) -> Any:
    return next(op for op in WRITE_OPS if op.op_id == op_id)


def _proc(stdout: str = "ok\n") -> Any:
    proc = MagicMock()
    proc.stdout = stdout
    proc.stderr = ""
    proc.exit_status = 0
    return proc


def _connector() -> Any:
    connector = LinuxSshConnector()
    connector._resolve_secret = AsyncMock(  # type: ignore[method-assign]
        return_value={"username": "ops", "sudo_password": _SUDO_VALUE}
    )
    connector._run_command = AsyncMock(return_value=_proc())  # type: ignore[method-assign]
    return connector


def _ctx(params: dict[str, Any], op_id: str) -> Any:
    return types.SimpleNamespace(
        params=params,
        target=_TARGET,
        agent_preview=False,
        descriptor=types.SimpleNamespace(op_id=op_id),
    )


# --- The two operations ------------------------------------------------------


def test_both_operations_take_the_same_parameters_and_neither_takes_use_sudo() -> None:
    plain, root = _op(_PLAIN), _op(_ROOT)
    assert plain.parameter_schema == root.parameter_schema
    assert "use_sudo" not in plain.parameter_schema["properties"]
    for op in (plain, root):
        validator = jsonschema.Draft202012Validator(op.parameter_schema)
        assert validator.is_valid({"script": "echo ok"})
        assert not validator.is_valid({"script": "echo ok", "use_sudo": True})
        assert not validator.is_valid({"script": "echo ok", "use_sudo": False})
        assert not validator.is_valid({})
        assert not validator.is_valid({"script": None})


def test_the_root_run_has_a_stricter_level_and_the_same_facts() -> None:
    plain, root = _op(_PLAIN), _op(_ROOT)
    assert (plain.safety_level, root.safety_level) == ("dangerous", "destructive")
    assert LEVELS.index(root.safety_level) > LEVELS.index(plain.safety_level)
    assert plain.requires_approval is root.requires_approval is True
    for fact in (
        "effect",
        "credential",
        "changes_rights",
        "caller_address",
        "cannot_be_undone",
        "runs_caller_code",
        "turns_off_safeguard",
        "interrupts_service",
        "deletes",
    ):
        assert getattr(plain, fact) == getattr(root, fact), fact
    assert classify_op(_PLAIN) == classify_op(_ROOT) == "credential_write"


def test_only_the_root_run_carries_the_root_shell_mark_and_a_blast_radius_preview() -> None:
    assert is_root_shell(_ROOT)
    assert not is_root_shell(_PLAIN)
    # Without the block MEHO would treat the root run as dangerous with every
    # call waiting; with it, the root run stays destructive.
    assert has_blast_radius_preview(_ROOT)
    assert not has_blast_radius_preview(_PLAIN)


# --- The card ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_root_card_says_use_sudo_and_names_the_whole_host() -> None:
    card = await _linux_script_run_as_root_preview(_ctx({"script": "id -u\n"}, _ROOT))
    assert card is not None
    assert card["use_sudo"] is True
    assert card["blast_radius"] == {
        "object": {"target": "linux-split-test", "runs_as": "root"},
        "children": [],
        "irreversibility": "permanent",
    }
    assert blast_radius_missing_reason({"blast_radius": card["blast_radius"]}) is None


@pytest.mark.asyncio
async def test_the_plain_card_says_no_sudo_and_has_no_blast_radius() -> None:
    card = await _linux_script_run_preview(_ctx({"script": "id -u\n"}, _PLAIN))
    assert card is not None
    assert card["use_sudo"] is False
    assert "blast_radius" not in card


@pytest.mark.asyncio
@pytest.mark.parametrize("script", [None, 7, ["echo"], b"echo"])
async def test_the_root_card_declines_a_script_that_is_not_text(script: Any) -> None:
    assert await _linux_script_run_as_root_preview(_ctx({"script": script}, _ROOT)) is None


# --- The handlers --------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_plain_run_never_uses_sudo() -> None:
    connector = _connector()
    sudo = AsyncMock()
    with patch("meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo", sudo):
        result = await linux_script_run(connector, _TARGET, {"script": "id -u"})
    sudo.assert_not_awaited()
    connector._run_command.assert_awaited_once()
    connector._resolve_secret.assert_not_awaited()
    assert result["used_sudo"] is False


@pytest.mark.asyncio
async def test_the_root_run_uses_sudo_with_the_targets_password() -> None:
    connector = _connector()
    sudo = AsyncMock(return_value=_proc("0\n"))
    with patch("meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo", sudo):
        result = await linux_script_run_as_root(connector, _TARGET, {"script": "id -u"})
    sudo.assert_awaited_once()
    assert sudo.await_args.kwargs["sudo_password"] == _SUDO_VALUE
    connector._run_command.assert_not_awaited()
    assert result["used_sudo"] is True
    assert result["stdout"] == ["0"]
    assert _SUDO_VALUE not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_sudo", [True, 1, "yes"])
async def test_the_plain_run_refuses_use_sudo_kept_from_before_the_split(use_sudo: Any) -> None:
    connector = _connector()
    sudo = AsyncMock()
    with (
        patch("meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo", sudo),
        pytest.raises(LinuxWriteSafetyError, match=r"linux\.script\.run_as_root") as refused,
    ):
        await linux_script_run(connector, _TARGET, {"script": "id -u", "use_sudo": use_sudo})
    sudo.assert_not_awaited()
    connector._run_command.assert_not_awaited()
    connector._resolve_secret.assert_not_awaited()
    assert _SUDO_VALUE not in str(refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_sudo", [False, None, 0, ""])
async def test_the_plain_run_accepts_an_unset_use_sudo_kept_from_before_the_split(
    use_sudo: Any,
) -> None:
    connector = _connector()
    result = await linux_script_run(connector, _TARGET, {"script": "id -u", "use_sudo": use_sudo})
    assert result["used_sudo"] is False
    connector._run_command.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("script", [None, 7, ["echo"]])
async def test_the_root_run_refuses_a_script_that_is_not_text_before_sudo(script: Any) -> None:
    connector = _connector()
    sudo = AsyncMock()
    with (
        patch("meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo", sudo),
        pytest.raises(LinuxWriteSafetyError),
    ):
        await linux_script_run_as_root(connector, _TARGET, {"script": script})
    sudo.assert_not_awaited()
    connector._resolve_secret.assert_not_awaited()


# --- Grants --------------------------------------------------------------------


@pytest.fixture
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the env vars Settings needs for the grant checks."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _seed(rows: list[tuple[uuid.UUID, str, str]]) -> None:
    async with get_sessionmaker()() as session:
        for tenant_id in (_TENANT_A, _TENANT_B):
            session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[-4:]}", name="Split test"))
        await session.flush()
        for tenant_id, op_pattern, verdict in rows:
            session.add(
                AgentPermission(
                    tenant_id=tenant_id,
                    principal_sub=_AGENT,
                    op_pattern=op_pattern,
                    verdict=verdict,
                    target_scope=None,
                    created_by_sub="admin:split-test",
                )
            )
        await session.commit()


async def _verdict(op_id: str, tenant_id: uuid.UUID = _TENANT_A) -> PermissionVerdict:
    operator = Operator(
        sub=_AGENT,
        name="Split test agent",
        email=None,
        raw_jwt="<test-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )
    async with get_sessionmaker()() as session:
        verdict, _reason = await resolve_verdict(
            session=session,
            operator=operator,
            op_id=op_id,
            safety_level=_op(op_id).safety_level,
            target_id=None,
        )
    return verdict


@pytest.mark.asyncio
@pytest.mark.usefixtures("_settings_env")
async def test_a_grant_allows_the_plain_run_and_refuses_the_root_run() -> None:
    await _seed(
        [
            (_TENANT_A, _PLAIN, "needs-approval"),
            (_TENANT_A, _ROOT, "deny"),
        ]
    )
    assert await _verdict(_PLAIN) == PermissionVerdict.NEEDS_APPROVAL
    assert await _verdict(_ROOT) == PermissionVerdict.DENY


@pytest.mark.asyncio
@pytest.mark.usefixtures("_settings_env")
async def test_a_grant_allows_the_root_run_and_refuses_the_plain_run() -> None:
    await _seed(
        [
            (_TENANT_A, _PLAIN, "deny"),
            (_TENANT_A, _ROOT, "needs-approval"),
        ]
    )
    assert await _verdict(_PLAIN) == PermissionVerdict.DENY
    assert await _verdict(_ROOT) == PermissionVerdict.NEEDS_APPROVAL


@pytest.mark.asyncio
@pytest.mark.usefixtures("_settings_env")
async def test_a_grant_that_matches_both_runs_never_runs_the_root_run_without_a_person() -> None:
    await _seed([(_TENANT_A, "linux.script.*", "auto-execute")])
    # The level caps the grant: both wait for a person, neither runs at once.
    assert await _verdict(_PLAIN) == PermissionVerdict.NEEDS_APPROVAL
    assert await _verdict(_ROOT) == PermissionVerdict.NEEDS_APPROVAL


@pytest.mark.asyncio
@pytest.mark.usefixtures("_settings_env")
async def test_a_second_tenants_grant_changes_nothing_for_the_first() -> None:
    await _seed([(_TENANT_B, _ROOT, "deny"), (_TENANT_B, _PLAIN, "deny")])
    assert await _verdict(_ROOT, _TENANT_A) == PermissionVerdict.NEEDS_APPROVAL
    assert await _verdict(_PLAIN, _TENANT_A) == PermissionVerdict.NEEDS_APPROVAL
    assert await _verdict(_ROOT, _TENANT_B) == PermissionVerdict.DENY
