# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``linux.script.run`` hides a ``secret_env`` value the script prints.

The handler reads each ``secret_env`` value from Vault when the run starts.
A script can print such a value, on purpose or by mistake (``set -x``, a
tool that prints its config). These tests pin:

* the value is replaced in ``stdout`` and ``stderr`` before the handler
  returns, so the caller never gets it;
* the audit row of an approved run (``payload`` and ``raw_payload``) and the
  logs hold the replacement, never the value;
* each tenant's run hides its own value, and a second tenant's run with the
  same target name and env name gets the same treatment.

Every value here is made up.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.linux import LinuxSshConnector, ops_write
from meho_backplane.connectors.linux.ops_write import (
    _STDERR_CAP,
    SECRET_ENV_HIDDEN,
    LinuxWriteOwnMessageError,
    hide_secret_env_values,
    linux_script_run,
    linux_script_run_as_root,
)
from meho_backplane.settings import get_settings

_TENANT_A = UUID("0000aaaa-0000-0000-0000-00000000b122")
_TENANT_B = UUID("0000bbbb-0000-0000-0000-00000000b122")
_FIELD = "cred"
# Made-up values, shaped to stay clear of the suite's secret-pattern list.
_VALUE_A = "made-up-scrub-value-tenant-a-zzq"  # gitleaks:allow -- synthetic
_VALUE_B = "made-up-scrub-value-tenant-b-zzq"  # gitleaks:allow -- synthetic


def _path(tenant: UUID) -> str:
    return f"tenants/{tenant}/app/db"


_VALUES = {_path(_TENANT_A): _VALUE_A, _path(_TENANT_B): _VALUE_B}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("SENSOR_RUNNER_ENABLED", "false")
    monkeypatch.delenv("VAULT_KV_TENANT_SCOPE_PREFIX", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator(tenant: UUID) -> Operator:
    return Operator(
        sub="scrub-test",
        name=None,
        email=None,
        raw_jwt="op.jwt",
        tenant_id=tenant,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


def _proc(stdout: Any = "", stderr: Any = "", exit_status: int = 0) -> Any:
    proc = MagicMock()
    proc.stdout = stdout
    proc.stderr = stderr
    proc.exit_status = exit_status
    return proc


async def _resolve(target: Any, operator: Any = None) -> dict[str, Any]:
    """Answer a ``secret_env`` read from the made-up values; else a login."""
    ref = getattr(target, "secret_ref", None)
    if ref in _VALUES:
        return {_FIELD: _VALUES[ref]}
    return {"username": "root", "sudo_password": "made-up-sudo-zzq"}  # gitleaks:allow


def _connector(proc: Any) -> LinuxSshConnector:
    connector = LinuxSshConnector()
    connector._resolve_secret = AsyncMock(side_effect=_resolve)  # type: ignore[method-assign]
    connector._run_command = AsyncMock(return_value=proc)  # type: ignore[method-assign]
    return connector


class _Target:
    name = "scrub-host"
    host = "scrub-host.test.invalid"
    port = 22
    secret_ref = "tenants/0000aaaa-0000-0000-0000-00000000b122/scrub-host"


def _params(tenant: UUID = _TENANT_A, **extra: Any) -> dict[str, Any]:
    return {
        "script": 'echo "$APP_CRED"',
        "secret_env": {"APP_CRED": f"{_path(tenant)}#{_FIELD}"},
        **extra,
    }


async def _run(proc: Any, tenant: UUID = _TENANT_A) -> dict[str, Any]:
    return await linux_script_run(
        _connector(proc), _Target(), _params(tenant), operator=_operator(tenant)
    )


# ---------------------------------------------------------------------------
# The replace step on its own
# ---------------------------------------------------------------------------


def test_each_value_is_replaced_everywhere_in_the_text() -> None:
    text = f"a={_VALUE_A}\nb={_VALUE_A}{_VALUE_A}\n"
    assert hide_secret_env_values(text, [_VALUE_A]) == (
        f"a={SECRET_ENV_HIDDEN}\nb={SECRET_ENV_HIDDEN}{SECRET_ENV_HIDDEN}\n"
    )


def test_text_without_a_value_stays_as_it_is() -> None:
    assert hide_secret_env_values("ok\n", [_VALUE_A]) == "ok\n"
    assert hide_secret_env_values("ok\n", []) == "ok\n"
    assert hide_secret_env_values("", [_VALUE_A]) == ""


def test_an_empty_or_blank_value_changes_nothing() -> None:
    assert hide_secret_env_values("ok \n", ["", "\n", " ", "\r\n"]) == "ok \n"


def test_a_longer_value_that_holds_a_shorter_one_is_hidden_whole() -> None:
    short, long = "zzq-short", "zzq-short-and-longer"
    out = hide_secret_env_values(f"{long} {short}", [short, long])
    assert out == f"{SECRET_ENV_HIDDEN} {SECRET_ENV_HIDDEN}"
    assert "and-longer" not in out


def test_a_value_with_line_breaks_is_hidden_whole_and_line_by_line() -> None:
    key = "made-up-line-one-zzq\r\nmade-up-line-two-zzq"  # gitleaks:allow
    whole = hide_secret_env_values(f"[{key}]", [key])
    assert whole == f"[{SECRET_ENV_HIDDEN}]"
    one_line = hide_secret_env_values("got made-up-line-two-zzq\n", [key])
    assert one_line == f"got {SECRET_ENV_HIDDEN}\n"
    assert "\r" not in hide_secret_env_values("made-up-line-one-zzq\n", [key])


def test_a_value_with_pattern_characters_is_taken_as_plain_text() -> None:
    value = "made-up.*?[x]$(y)\\1"  # gitleaks:allow
    assert hide_secret_env_values(f"v={value};", [value]) == f"v={SECRET_ENV_HIDDEN};"
    assert hide_secret_env_values("v=made-upXX", [value]) == "v=made-upXX"


@pytest.mark.parametrize("value", ["env", "secret", "[", "]", ":", "REDACTED", SECRET_ENV_HIDDEN])
def test_a_value_that_is_part_of_the_replacement_leaves_each_replacement_whole(
    value: str,
) -> None:
    # The longer value is replaced first; the short one must not then be
    # found inside that replacement.
    longer = f"made-up-{value}-zzq"
    out = hide_secret_env_values(f"a {longer} b {value}", [value, longer])
    assert out == f"a {SECRET_ENV_HIDDEN} b {SECRET_ENV_HIDDEN}"


def test_many_values_that_are_parts_of_the_replacement_do_not_grow_the_output() -> None:
    # Each part, replaced one after the other, would also be found inside
    # the replacements made before it, and the text would grow each time.
    values = ["secret\nenv\n[\n]\nRED\nACT\nED\n:\n_", "s", "e", "c", "r", "t"]
    text = "secret env [x] REDACTED: _ " * 3
    out = hide_secret_env_values(text, values)
    assert len(out) <= len(text) * len(SECRET_ENV_HIDDEN)
    for part in ("secret", "env", "ACT", "RED"):
        assert part not in out.replace(SECRET_ENV_HIDDEN, "")


# ---------------------------------------------------------------------------
# The handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_printed_value_is_hidden_in_stdout_and_stderr() -> None:
    proc = _proc(stdout=f"start\n{_VALUE_A}\nend\n", stderr=f"+ echo {_VALUE_A}\n", exit_status=3)
    result = await _run(proc)

    assert result["stdout"] == ["start", SECRET_ENV_HIDDEN, "end"]
    assert result["total"] == 3
    assert result["stderr"] == f"+ echo {SECRET_ENV_HIDDEN}\n"
    assert result["exit_code"] == 3
    assert _VALUE_A not in json.dumps(result)


@pytest.mark.asyncio
async def test_a_value_at_the_stderr_cap_is_hidden_before_the_cut() -> None:
    # The value starts a few characters before the cap: a cut first would
    # leave its first part in the answer.
    stderr = "x" * (_STDERR_CAP - 5) + _VALUE_A + "y" * 100
    result = await _run(_proc(stderr=stderr))

    assert len(result["stderr"]) == _STDERR_CAP
    assert _VALUE_A[:5] not in result["stderr"]
    assert result["stderr"].endswith(SECRET_ENV_HIDDEN[:5])


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, b"bytes", 7])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
async def test_output_that_is_not_text_is_refused(bad: Any, stream: str) -> None:
    proc = _proc(stdout=f"{_VALUE_A}\n", stderr=f"{_VALUE_A}\n")
    setattr(proc, stream, bad)
    with pytest.raises(LinuxWriteOwnMessageError) as caught:
        await _run(proc)
    assert "not text" in str(caught.value)
    assert _VALUE_A not in str(caught.value)


@pytest.mark.asyncio
async def test_a_sudo_run_hides_the_value_too(monkeypatch: pytest.MonkeyPatch) -> None:
    sudo_run = AsyncMock(return_value=_proc(stdout=f"{_VALUE_A}\n", stderr=f"{_VALUE_A}\n"))
    monkeypatch.setattr(ops_write, "run_remote_bash_with_sudo", sudo_run)
    connector = _connector(_proc())
    params = _params()

    result = await linux_script_run_as_root(
        connector, _Target(), params, operator=_operator(_TENANT_A)
    )

    sudo_run.assert_awaited_once()
    connector._run_command.assert_not_awaited()  # type: ignore[attr-defined]
    assert result["used_sudo"] is True
    assert result["stdout"] == [SECRET_ENV_HIDDEN]
    assert result["stderr"] == f"{SECRET_ENV_HIDDEN}\n"


@pytest.mark.asyncio
async def test_without_secret_env_the_output_is_unchanged() -> None:
    connector = _connector(_proc(stdout=f"{SECRET_ENV_HIDDEN}\nplain\n", stderr="warn\n"))
    result = await linux_script_run(connector, _Target(), {"script": "true"})
    assert result["stdout"] == [SECRET_ENV_HIDDEN, "plain"]
    assert result["stderr"] == "warn\n"


@pytest.mark.asyncio
async def test_an_env_value_is_not_hidden() -> None:
    # env values are shown to the approver, so they are not secret.
    connector = _connector(_proc(stdout="shown-plain-zzq\n"))
    params = _params(env={"APP_PLAIN": "shown-plain-zzq"})
    result = await linux_script_run(connector, _Target(), params, operator=_operator(_TENANT_A))
    assert result["stdout"] == ["shown-plain-zzq"]


@pytest.mark.asyncio
async def test_a_tenant_run_hides_its_own_value() -> None:
    proc = _proc(stdout=f"{_VALUE_B}\n")
    result = await _run(proc, tenant=_TENANT_B)
    assert result["stdout"] == [SECRET_ENV_HIDDEN]


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs a local bash")
async def test_a_real_script_that_prints_the_value_returns_it_hidden() -> None:
    """Run the wrapper the way the host does: ``bash -s`` with the wrapper on stdin."""
    connector = _connector(_proc())

    async def _bash(target: Any, cmd: str, **kwargs: Any) -> Any:
        done = subprocess.run(
            cmd.split(),
            input=kwargs["stdin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return _proc(stdout=done.stdout, stderr=done.stderr, exit_status=done.returncode)

    connector._run_command = _bash  # type: ignore[method-assign]
    script = 'set -x\necho "cred=$APP_CRED"\necho "$APP_CRED" >&2\n'
    params = _params(script=script, interpreter="/bin/bash")

    result = await linux_script_run(connector, _Target(), params, operator=_operator(_TENANT_A))

    assert result["exit_code"] == 0, result["stderr"]
    assert result["stdout"] == [f"cred={SECRET_ENV_HIDDEN}"]
    assert SECRET_ENV_HIDDEN in result["stderr"]
    assert _VALUE_A not in json.dumps(result)


# ---------------------------------------------------------------------------
# An approved run through the dispatcher: the audit row and the logs
# ---------------------------------------------------------------------------


@pytest.fixture
async def _targets(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Register the Linux ops and seed a target with the same name in each tenant."""
    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import Target as TargetORM
    from meho_backplane.operations import reset_dispatcher_caches
    from meho_backplane.operations.dispatcher import set_default_reducer
    from meho_backplane.operations.reducer import PassThroughReducer

    reset_dispatcher_caches()
    set_default_reducer(PassThroughReducer())
    await LinuxSshConnector.register_operations()
    async with get_sessionmaker()() as session:
        for tenant in (_TENANT_A, _TENANT_B):
            session.add(
                TargetORM(
                    tenant_id=tenant,
                    name="scrub-host",
                    aliases=[],
                    product="linux",
                    host="scrub-host.test.invalid",
                    port=22,
                    fqdn=None,
                    secret_ref=f"tenants/{tenant}/scrub-host",
                    auth_model="shared_service_account",
                    vpn_required=False,
                    extras={},
                    fingerprint={"version": "1.x"},
                    notes="seeded by test_connectors_linux_script_run_hides_secret_env",
                )
            )
        await session.commit()
    monkeypatch.setattr(LinuxSshConnector, "_resolve_secret", staticmethod(_resolve))
    yield
    reset_dispatcher_caches()


async def _dispatch(
    tenant: UUID, monkeypatch: pytest.MonkeyPatch, proc: Any = None
) -> tuple[Any, str, Any]:
    """Run the approved op in *tenant*; return the result, the audit row text and the row."""
    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.db.models import AuditLog
    from meho_backplane.operations import dispatch
    from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
    from meho_backplane.targets.resolver import resolve_target

    value = _VALUES[_path(tenant)]
    if proc is None:
        proc = _proc(stdout=f"cred={value}\n", stderr=f"+ echo {value}\n")
    monkeypatch.setattr(LinuxSshConnector, "_run_command", AsyncMock(return_value=proc))
    async with get_sessionmaker()() as session:
        with bound_target_view(WHOLE_TENANT):
            target = await resolve_target(session, tenant, "scrub-host")
    result = await dispatch(
        operator=_operator(tenant),
        connector_id="linux-ssh-1.x",
        op_id="linux.script.run",
        target=target,
        params=_params(tenant),
        _approved=True,
    )
    assert result.audit_id is not None
    async with get_sessionmaker()() as session:
        row = await session.get(AuditLog, result.audit_id)
    assert row is not None
    stored = json.dumps([row.payload, row.raw_payload, row.redaction_manifest], default=str)
    return result, stored, row


@pytest.mark.asyncio
async def test_the_audit_row_and_logs_of_an_approved_run_hold_no_value(
    _targets: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with capture_logs() as logs:
        result, stored, row = await _dispatch(_TENANT_A, monkeypatch)

    dumped = json.dumps(result.model_dump(mode="json"), default=str)
    assert result.status == "ok", dumped
    assert result.result["stdout"] == [f"cred={SECRET_ENV_HIDDEN}"]
    assert SECRET_ENV_HIDDEN in json.dumps(row.raw_payload, default=str)
    for text in (dumped, stored, repr(logs), caplog.text):
        assert _VALUE_A not in text


@pytest.mark.asyncio
async def test_each_tenant_run_hides_its_own_value_in_its_own_row(
    _targets: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    result_a, stored_a, row_a = await _dispatch(_TENANT_A, monkeypatch)
    result_b, stored_b, row_b = await _dispatch(_TENANT_B, monkeypatch)

    assert row_a.tenant_id == _TENANT_A
    assert row_b.tenant_id == _TENANT_B
    for result, stored in ((result_a, stored_a), (result_b, stored_b)):
        assert result.result["stdout"] == [f"cred={SECRET_ENV_HIDDEN}"]
        for value in (_VALUE_A, _VALUE_B):
            assert value not in stored
            assert value not in json.dumps(result.model_dump(mode="json"), default=str)


@pytest.mark.asyncio
async def test_an_approved_run_whose_output_is_not_text_ends_in_an_error(
    _targets: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = _proc(stdout=None, stderr=f"{_VALUE_A}\n")
    result, stored, row = await _dispatch(_TENANT_A, monkeypatch, proc=proc)

    dumped = json.dumps(result.model_dump(mode="json"), default=str)
    assert result.status == "error", dumped
    assert result.result is None or not result.result.get("stdout"), dumped
    assert row.tenant_id == _TENANT_A
    assert _VALUE_A not in dumped
    assert _VALUE_A not in stored
