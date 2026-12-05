# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for the wsfc connector (SSH → PowerShell / FailoverClusters).

Mirrors the winsrv harness (``test_connectors_winsrv.py``): a ``_StubTarget``
dataclass, a ``_completed_process`` SSHCompletedProcess stub, and
``patch.object(connector, "_run_command", AsyncMock(...))`` so the cmdlet
handlers can be exercised without a real cluster. Because the transport is
``powershell -EncodedCommand <base64-utf16le>`` (Windows PowerShell 5.1), the
assertions decode the base64 payload back to the script and assert on the
cmdlet + quoted arguments the handler built — that decode is the injection-
safety check (an operator string must appear only inside a doubled
single-quoted literal).

There is no spec-reconcile lane — the cmdlet surface ships no OpenAPI (the
confirmed convention for SSH-typed connectors). Drift protection is this
ordinary unit suite.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
import hvac.exceptions
import pytest

import meho_backplane.connectors.wsfc  # noqa: F401 -- registers connector at import
from meho_backplane.connectors._shared.pwsh import PwshRunError
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
)
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.registry import product_impl_id_round_trips
from meho_backplane.connectors.wsfc import WSFC_OPS, WsfcConnector
from meho_backplane.connectors.wsfc.ops import WSFC_WHEN_TO_USE_BY_GROUP
from meho_backplane.connectors.wsfc.ops_cluster import (
    wsfc_cluster_get,
    wsfc_cluster_quorum,
    wsfc_cluster_test,
    wsfc_cluster_validation_report,
)
from meho_backplane.connectors.wsfc.ops_groups import (
    wsfc_group_list,
    wsfc_group_move,
    wsfc_group_offline,
    wsfc_group_online,
    wsfc_group_state,
)
from meho_backplane.connectors.wsfc.ops_nodes import (
    wsfc_node_evict,
    wsfc_node_list,
    wsfc_node_pause,
    wsfc_node_resume,
    wsfc_node_state,
)
from meho_backplane.connectors.wsfc.ops_resources import (
    wsfc_resource_dependency_report,
    wsfc_resource_list,
)
from meho_backplane.connectors.wsfc.ops_witness import (
    WitnessChangeRefusedError,
    _change_script,
    _last_check_condition,
    _state_is_allowed,
    wsfc_witness_get,
    wsfc_witness_set,
)
from meho_backplane.operations._errors import result_connector_error
from meho_backplane.settings import get_settings


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin every env var :class:`Settings` requires (mirrors the winsrv suite)."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass
class _StubTarget:
    name: str
    host: str
    port: int | None
    secret_ref: str


_TARGET = _StubTarget(
    name="wsfc-test",
    host="node1.test.invalid",
    port=22,
    secret_ref="meho/testing/wsfc/wsfc-test",
)


def _completed_process(stdout: str = "", stderr: str = "", exit_status: int = 0) -> Any:
    """Stub mimicking asyncssh's :class:`SSHCompletedProcess`."""
    proc = MagicMock()
    proc.stdout = stdout
    proc.stderr = stderr
    proc.exit_status = exit_status
    return proc


def _script_from_call(run_mock: AsyncMock) -> str:
    """Recover the PowerShell script from the mocked ``_run_command`` argv.

    ``pwsh_run`` builds ``powershell -NoProfile -NonInteractive -EncodedCommand
    <base64-utf16le>`` and passes it as the 2nd positional arg to
    ``_run_command``. Decode the base64 tail back to the script text (which
    carries the transport's prepended ``$ProgressPreference`` guard).
    """
    cmd: str = run_mock.await_args.args[1]
    assert cmd.startswith("powershell -NoProfile -NonInteractive -EncodedCommand ")
    encoded = cmd.rsplit(" ", 1)[1]
    return base64.b64decode(encoded).decode("utf-16-le")


def _run(stdout: str) -> AsyncMock:
    return AsyncMock(return_value=_completed_process(stdout=stdout))


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


async def test_transport_uses_windows_powershell_and_suppresses_progress() -> None:
    connector = WsfcConnector()
    assert connector.POWERSHELL_EXECUTABLE == "powershell"
    run_mock = _run('{"rows":[],"total":0}')
    with patch.object(connector, "_run_command", run_mock):
        await wsfc_node_list(connector, _TARGET, {})
    cmd: str = run_mock.await_args.args[1]
    assert cmd.startswith("powershell -NoProfile -NonInteractive -EncodedCommand ")
    assert not cmd.startswith("pwsh ")
    assert _script_from_call(run_mock).startswith("$ProgressPreference = 'SilentlyContinue';")


# ---------------------------------------------------------------------------
# Registration / metadata invariants
# ---------------------------------------------------------------------------


def test_connector_id_triple_round_trips() -> None:
    assert WsfcConnector.product == "wsfc"
    assert WsfcConnector.version == "2022.x"
    assert WsfcConnector.impl_id == "wsfc-ssh"
    assert product_impl_id_round_trips(product="wsfc", version="2022.x", impl_id="wsfc-ssh")


def test_op_surface_ids_and_safety_tiers() -> None:
    by_id = {op.op_id: op for op in WSFC_OPS}
    assert len(by_id) == 19
    safe = {k for k, v in by_id.items() if v.safety_level == "safe"}
    caution = {k for k, v in by_id.items() if v.safety_level == "caution"}
    dangerous = {k for k, v in by_id.items() if v.safety_level == "dangerous"}
    assert dangerous == {
        "wsfc.nodes.evict",
        "wsfc.groups.offline",
        "wsfc.groups.online",
    }
    # Every dangerous op requires approval, and so does the witness change (the
    # cluster connects to a file share the caller gives).
    assert {k for k, v in by_id.items() if v.requires_approval} == dangerous | {"wsfc.witness.set"}
    assert caution == {
        "wsfc.cluster.test",
        "wsfc.nodes.pause",
        "wsfc.nodes.resume",
        "wsfc.groups.move",
        "wsfc.witness.set",
    }
    assert {
        "wsfc.about",
        "wsfc.cluster.get",
        "wsfc.cluster.quorum",
        "wsfc.cluster.validation-report",
        "wsfc.nodes.list",
        "wsfc.groups.state",
        "wsfc.resources.dependency-report",
        "wsfc.witness.get",
    } <= safe


def test_every_group_has_a_curated_when_to_use() -> None:
    groups = {op.group_key for op in WSFC_OPS}
    assert groups == {"cluster", "nodes", "groups", "resources", "witness"}
    assert groups <= set(WSFC_WHEN_TO_USE_BY_GROUP)


def test_every_handler_attr_resolves_on_the_class() -> None:
    for op in WSFC_OPS:
        assert getattr(WsfcConnector, op.handler_attr, None) is not None, op.op_id


# ---------------------------------------------------------------------------
# cluster group
# ---------------------------------------------------------------------------


async def test_cluster_get_builds_health_rollup() -> None:
    connector = WsfcConnector()
    payload = (
        '{"name":"c1sql1","nodes_total":2,"nodes_up":2,"nodes_down":0,'
        '"groups_total":3,"groups_online":3,"groups_failed":0,'
        '"resources_total":8,"resources_online":8,"resources_failed":0}'
    )
    run_mock = _run(payload)
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_cluster_get(connector, _TARGET, {})
    script = _script_from_call(run_mock)
    assert "Get-Cluster" in script
    assert "Get-ClusterNode" in script
    assert "Get-ClusterGroup" in script
    assert "Get-ClusterResource" in script
    # Hashtable values are plain expressions (no inline-function calls), and the
    # per-state maps are precomputed variables.
    assert "nodes_up = @($nodes | Where-Object { \"$($_.State)\" -eq 'Up' }).Count" in script
    assert "nodes_by_state = $nbs" in script
    assert result["nodes_up"] == 2
    assert result["groups_failed"] == 0


async def test_cluster_quorum_builds_query() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"cluster":"c1sql1","quorum_type":"NodeAndFileShareMajority"}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_cluster_quorum(connector, _TARGET, {})
    assert "Get-ClusterQuorum" in _script_from_call(run_mock)
    assert result["quorum_type"] == "NodeAndFileShareMajority"


@pytest.mark.parametrize("rows_json", ["[]", "null"])
async def test_validation_report_empty(rows_json: str) -> None:
    connector = WsfcConnector()
    run_mock = _run(f'{{"rows":{rows_json},"total":0}}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_cluster_validation_report(connector, _TARGET, {})
    assert "Cluster\\Reports" in _script_from_call(run_mock)
    assert result == {"rows": [], "total": 0}


async def test_cluster_test_runs_with_raised_timeout_and_escapes_include() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"ok":true,"report_path":"C:\\\\x.mht"}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_cluster_test(connector, _TARGET, {"include": ["Inventory", "Net'work"]})
    script = _script_from_call(run_mock)
    assert "Test-Cluster -Include 'Inventory', 'Net''work'" in script
    assert "-Confirm:$false" in script
    # LONG-running: the handler forwards a raised timeout to _run_command.
    assert run_mock.await_args.kwargs["timeout"] == 900.0
    assert result == {"action": "test", "report_path": "C:\\x.mht", "op_class": "write"}


async def test_cluster_test_rejects_bad_include() -> None:
    connector = WsfcConnector()
    run_mock = _run("{}")
    with patch.object(connector, "_run_command", run_mock), pytest.raises(ValueError):
        await wsfc_cluster_test(connector, _TARGET, {"include": ["ok", ""]})
    run_mock.assert_not_awaited()


async def test_cluster_test_quotes_a_plain_report_name() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"ok":true,"report_path":"C:\\\\r.mht"}')
    with patch.object(connector, "_run_command", run_mock):
        await wsfc_cluster_test(connector, _TARGET, {"report_name": "Pre add node.v2"})
    assert "-ReportName 'Pre add node.v2'" in _script_from_call(run_mock)


@pytest.mark.parametrize(
    "report_name",
    [
        "C:\\Temp\\report",
        "\\\\fileserver\\share\\report",
        "//fileserver/share/report",
        "reports/run1",
        "..",
        "run..1",
        ".hidden",
        " leading-space",
        "run o'clock",
        "x" * 65,
        "run\nname",
        7,
    ],
)
async def test_cluster_test_refuses_a_report_name_that_is_not_a_plain_file_name(
    report_name: object,
) -> None:
    connector = WsfcConnector()
    run_mock = _run("{}")
    with patch.object(connector, "_run_command", run_mock), pytest.raises(ValueError):
        await wsfc_cluster_test(connector, _TARGET, {"report_name": report_name})
    run_mock.assert_not_awaited()


def test_cluster_test_schema_allows_only_a_plain_report_name() -> None:
    from jsonschema import Draft202012Validator

    op = next(o for o in WSFC_OPS if o.op_id == "wsfc.cluster.test")
    validator = Draft202012Validator(op.parameter_schema)
    assert validator.is_valid({"report_name": "Pre add node.v2"})
    for bad in ("C:\\Temp\\report", "\\\\fileserver\\share\\r", "reports/run1"):
        assert not validator.is_valid({"report_name": bad})


# ---------------------------------------------------------------------------
# nodes group
# ---------------------------------------------------------------------------


async def test_node_list_builds_envelope() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"rows":[{"Name":"SQL01","State":"Up"}],"total":1}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_node_list(connector, _TARGET, {})
    script = _script_from_call(run_mock)
    assert "Get-ClusterNode" in script
    assert "rows = $n; total = $n.Count" in script
    assert result["total"] == 1


async def test_node_state_escapes_name() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"name":"o\'db","state":"Up"}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_node_state(connector, _TARGET, {"name": "o'db"})
    assert "Get-ClusterNode -Name 'o''db'" in _script_from_call(run_mock)
    assert result["state"] == "Up"


async def test_node_pause_drains_and_escapes_target() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"ok":true,"name":"SQL01","state":"Paused"}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_node_pause(
            connector, _TARGET, {"name": "SQL01", "target_node": "SQL0'2"}
        )
    script = _script_from_call(run_mock)
    assert "Suspend-ClusterNode -Name 'SQL01' -Drain -TargetNode 'SQL0''2'" in script
    assert result == {
        "name": "SQL01",
        "action": "pause",
        "state": "Paused",
        "op_class": "write",
    }


async def test_node_pause_no_drain_omits_flag() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"ok":true,"name":"SQL01","state":"Paused"}')
    with patch.object(connector, "_run_command", run_mock):
        await wsfc_node_pause(connector, _TARGET, {"name": "SQL01", "drain": False})
    script = _script_from_call(run_mock)
    assert "Suspend-ClusterNode -Name 'SQL01'" in script
    assert "-Drain" not in script


async def test_node_pause_rejects_target_node_without_drain() -> None:
    """``-TargetNode`` is only valid with ``-Drain``; the contradictory combo is
    rejected fail-closed, never silently dropped."""
    connector = WsfcConnector()
    run_mock = _run("{}")
    with patch.object(connector, "_run_command", run_mock), pytest.raises(ValueError):
        await wsfc_node_pause(
            connector, _TARGET, {"name": "SQL01", "target_node": "SQL02", "drain": False}
        )
    run_mock.assert_not_awaited()


async def test_node_resume_validates_failback() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"ok":true,"name":"SQL01","state":"Up"}')
    with patch.object(connector, "_run_command", run_mock):
        await wsfc_node_resume(connector, _TARGET, {"name": "SQL01", "failback": "Immediate"})
    assert "Resume-ClusterNode -Name 'SQL01' -Failback Immediate" in _script_from_call(run_mock)


async def test_node_resume_rejects_bad_failback() -> None:
    connector = WsfcConnector()
    run_mock = _run("{}")
    with patch.object(connector, "_run_command", run_mock), pytest.raises(ValueError):
        await wsfc_node_resume(connector, _TARGET, {"name": "SQL01", "failback": "later"})
    run_mock.assert_not_awaited()


async def test_node_evict_builds_remove_force() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"ok":true}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_node_evict(connector, _TARGET, {"name": "SQL0'2"})
    assert "Remove-ClusterNode -Name 'SQL0''2' -Force" in _script_from_call(run_mock)
    assert result == {"name": "SQL0'2", "action": "evict", "op_class": "write"}


# ---------------------------------------------------------------------------
# groups group
# ---------------------------------------------------------------------------


async def test_group_list_builds_envelope() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"rows":[{"Name":"SQL Server (MSSQLSERVER)","State":"Online"}],"total":1}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_group_list(connector, _TARGET, {})
    assert "Get-ClusterGroup" in _script_from_call(run_mock)
    assert result["total"] == 1


async def test_group_state_escapes_and_reads_owner() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"name":"SQL Server (MSSQLSERVER)","state":"Online","owner_node":"SQL01"}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_group_state(connector, _TARGET, {"name": "SQL Server (MSSQLSERVER)"})
    assert "Get-ClusterGroup -Name 'SQL Server (MSSQLSERVER)'" in _script_from_call(run_mock)
    assert result["state"] == "Online"
    assert result["owner_node"] == "SQL01"


async def test_group_move_builds_and_escapes_node() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"ok":true,"name":"role","state":"Online","owner_node":"SQL02"}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_group_move(connector, _TARGET, {"name": "role", "node": "SQL0'2"})
    script = _script_from_call(run_mock)
    assert "Move-ClusterGroup -Name 'role' -Node 'SQL0''2'" in script
    assert result["action"] == "move"
    assert result["owner_node"] == "SQL02"


@pytest.mark.parametrize(
    ("handler", "cmdlet", "action"),
    [
        (wsfc_group_offline, "Stop-ClusterGroup", "offline"),
        (wsfc_group_online, "Start-ClusterGroup", "online"),
    ],
)
async def test_group_power_builds_cmdlet(handler: Any, cmdlet: str, action: str) -> None:
    connector = WsfcConnector()
    run_mock = _run(f'{{"ok":true,"name":"role","state":"{action}"}}')
    with patch.object(connector, "_run_command", run_mock):
        result = await handler(connector, _TARGET, {"name": "ro'le"})
    assert f"{cmdlet} -Name 'ro''le'" in _script_from_call(run_mock)
    assert result["action"] == action
    assert result["op_class"] == "write"


# ---------------------------------------------------------------------------
# resources group
# ---------------------------------------------------------------------------


async def test_resource_list_builds_projection() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"rows":[{"Name":"IP","State":"Online"}],"total":1}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_resource_list(connector, _TARGET, {})
    script = _script_from_call(run_mock)
    assert "Get-ClusterResource" in script
    assert "ResourceType" in script
    assert result["total"] == 1


async def test_dependency_report_builds_per_resource_query() -> None:
    connector = WsfcConnector()
    run_mock = _run('{"rows":[{"resource":"Name","dependency_expression":"([IP])"}],"total":1}')
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_resource_dependency_report(connector, _TARGET, {})
    script = _script_from_call(run_mock)
    assert "Get-ClusterResourceDependency -Resource $_.Name" in script
    assert result["total"] == 1


# ---------------------------------------------------------------------------
# witness group — incl. the secret-hygiene invariant
# ---------------------------------------------------------------------------


async def test_witness_get_resolves_resource_state() -> None:
    connector = WsfcConnector()
    run_mock = _run(
        '{"cluster":"c1sql1","quorum_type":"NodeAndFileShareMajority",'
        '"witness_resource":"File Share Witness","witness_state":"Online","online":true}'
    )
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_witness_get(connector, _TARGET, {})
    script = _script_from_call(run_mock)
    assert "Get-ClusterQuorum" in script
    assert "Get-ClusterResource -Name $wname" in script
    assert result["online"] is True


#: Answers of the witness read that ``wsfc.witness.set`` sends first.
_NO_WITNESS = '{"cluster":"c1","quorum_type":"NodeMajority","witness_resource":null}'
_DISK_WITNESS = (
    '{"cluster":"c1","quorum_type":"NodeAndDiskMajority","witness_resource":"Disk",'
    '"witness_type":"Physical Disk","witness_state":"Online","online":true}'
)
_FILE_SHARE_WITNESS = (
    '{"cluster":"c1","quorum_type":"NodeAndFileShareMajority","witness_resource":"FSW",'
    '"witness_type":"File Share Witness","witness_state":"Online","online":true}'
)
_CLOUD_WITNESS = (
    '{"cluster":"c1","quorum_type":"NodeAndCloudMajority","witness_resource":"Cloud Witness",'
    '"witness_type":"Cloud Witness","witness_state":"Online","online":true}'
)


def _run_read_then_set(current: str, set_answer: str) -> AsyncMock:
    """Answer the witness read with *current*, then the change with *set_answer*."""
    return AsyncMock(
        side_effect=[_completed_process(stdout=current), _completed_process(stdout=set_answer)]
    )


def _scripts_sent(run_mock: AsyncMock) -> list[str]:
    """Decode the script of every request the mock received, in order."""
    scripts = []
    for call in run_mock.await_args_list:
        encoded = call.args[1].rsplit(" ", 1)[1]
        scripts.append(base64.b64decode(encoded).decode("utf-16-le"))
    return scripts


async def test_witness_set_disk_escapes_resource() -> None:
    connector = WsfcConnector()
    run_mock = _run_read_then_set(
        _NO_WITNESS, '{"ok":true,"quorum_type":"NodeAndDiskMajority","quorum_resource":"Disk"}'
    )
    with patch.object(connector, "_run_command", run_mock):
        result = await wsfc_witness_set(
            connector, _TARGET, {"witness_type": "disk", "resource": "Cluster Disk 'W'"}
        )
    script = _script_from_call(run_mock)
    assert "Set-ClusterQuorum -DiskWitness 'Cluster Disk ''W'''" in script
    assert result == {
        "action": "set",
        "witness_type": "disk",
        "quorum_type": "NodeAndDiskMajority",
        "quorum_resource": "Disk",
        "op_class": "write",
    }


async def test_witness_set_file_share_escapes_path() -> None:
    connector = WsfcConnector()
    run_mock = _run_read_then_set(
        _DISK_WITNESS,
        '{"ok":true,"quorum_type":"NodeAndFileShareMajority","quorum_resource":"FSW"}',
    )
    with patch.object(connector, "_run_command", run_mock):
        await wsfc_witness_set(
            connector, _TARGET, {"witness_type": "file_share", "path": "\\\\fs\\w'x"}
        )
    assert "Set-ClusterQuorum -FileShareWitness '\\\\fs\\w''x'" in _script_from_call(run_mock)


async def test_witness_set_node_majority_uses_no_witness() -> None:
    connector = WsfcConnector()
    run_mock = _run_read_then_set(
        _FILE_SHARE_WITNESS, '{"ok":true,"quorum_type":"NodeMajority","quorum_resource":null}'
    )
    with patch.object(connector, "_run_command", run_mock):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    assert "Set-ClusterQuorum -NoWitness" in _script_from_call(run_mock)


async def test_witness_set_reads_the_current_state_before_the_change() -> None:
    connector = WsfcConnector()
    run_mock = _run_read_then_set(
        _DISK_WITNESS, '{"ok":true,"quorum_type":"NodeMajority","quorum_resource":null}'
    )
    with patch.object(connector, "_run_command", run_mock):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    read, change = _scripts_sent(run_mock)
    assert "Get-ClusterResource -Name $wname" in read
    assert "Set-ClusterQuorum" not in read
    # The last check runs first, with the condition made from the list, and
    # the refusal branch holds no Set-ClusterQuorum.
    condition = f"if (-not ({_last_check_condition()})) {{"
    assert condition in change
    refusal_branch = change[change.index(condition) : change.index("} else {")]
    assert "Set-ClusterQuorum" not in refusal_branch
    assert change.index(condition) < change.index("Set-ClusterQuorum -NoWitness")


_ABSENT = object()


def _first_read(quorum_type: Any, witness: Any, kind: Any) -> str:
    """Answer of the first read with these three values."""
    return json.dumps(
        {"cluster": "c1", "quorum_type": quorum_type, "witness_resource": witness}
        | ({} if kind is _ABSENT else {"witness_type": kind})
    )


#: First reads that wsfc.witness.set accepts: the states of its own options.
_ALLOWED_READS = [
    pytest.param(_NO_WITNESS, id="no-witness"),
    pytest.param(_DISK_WITNESS, id="disk-witness"),
    pytest.param(_FILE_SHARE_WITNESS, id="file-share-witness"),
    pytest.param(
        _first_read("nodeanddiskmajority", "Disk", "physical disk"), id="disk-witness-lower-case"
    ),
]

#: First reads that wsfc.witness.set refuses, with the reason code.
_REFUSED_READS = [
    pytest.param(_CLOUD_WITNESS, "state-not-allowed", id="cloud-witness"),
    pytest.param(
        _first_read("NodeAndCloudMajority", "Cloud Witness", "Cloud Witness"),
        "state-not-allowed",
        id="cloud-witness-other-mode",
    ),
    pytest.param(
        _first_read("DiskOnly", "Disk", "Physical Disk"),
        "state-not-allowed",
        id="disk-only-with-physical-disk",
    ),
    pytest.param(
        _first_read("NodeMajority", "Disk", "Physical Disk"),
        "state-not-allowed",
        id="node-majority-with-a-witness",
    ),
    pytest.param(
        _first_read("NodeAndDiskMajority", None, _ABSENT),
        "state-not-allowed",
        id="disk-mode-without-a-witness",
    ),
    pytest.param(
        _first_read("NodeAndDiskMajority", "W", "Other Type"),
        "state-not-allowed",
        id="unknown-witness-kind",
    ),
    # Get-ClusterQuorum gave no object: the read script answers this shape.
    pytest.param(
        '{"cluster":"","quorum_type":"","witness_resource":null,"witness_type":null,'
        '"witness_state":null,"online":false}',
        "quorum-mode-missing",
        id="empty-quorum-lookup",
    ),
    pytest.param("{}", "read-empty", id="empty-object"),
    pytest.param("[]", "read-empty", id="not-an-object"),
    pytest.param("null", "read-empty", id="json-null"),
    pytest.param('{"witness_resource":null}', "quorum-mode-missing", id="quorum-mode-missing"),
    pytest.param(_first_read(None, None, _ABSENT), "quorum-mode-missing", id="quorum-mode-null"),
    pytest.param(
        '{"cluster":"c1","quorum_type":"NodeMajority"}', "witness-missing", id="witness-missing"
    ),
    pytest.param(
        _first_read("NodeAndDiskMajority", "", "Physical Disk"),
        "witness-missing",
        id="witness-name-empty",
    ),
    pytest.param(
        _first_read("NodeAndDiskMajority", "Disk", None),
        "witness-kind-missing",
        id="witness-kind-null",
    ),
    pytest.param(
        _first_read("NodeAndDiskMajority", "Disk", _ABSENT),
        "witness-kind-missing",
        id="witness-kind-absent",
    ),
    pytest.param(
        _first_read("NodeAndDiskMajority", "Disk", " "),
        "witness-kind-missing",
        id="witness-kind-blank",
    ),
]


def _nothing_changed(code: str) -> str:
    return (
        "MEHO changed nothing: wsfc.witness.set stopped before it sent a change "
        f"to the quorum witness (reason: {code})."
    )


def _caller_text(exc: BaseException) -> tuple[str | None, str]:
    """The error text and message a caller of ``call_operation`` sees."""
    result = result_connector_error("wsfc.witness.set", exc, 1.0)
    return result.error, result.extras["exception_message"]


@pytest.mark.parametrize("current", _ALLOWED_READS)
async def test_witness_set_proceeds_from_a_state_it_can_set_again(current: str) -> None:
    connector = WsfcConnector()
    run_mock = _run_read_then_set(current, '{"ok":true,"quorum_type":"NodeMajority"}')
    with patch.object(connector, "_run_command", run_mock):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    assert run_mock.await_count == 2
    assert "Set-ClusterQuorum -NoWitness" in _scripts_sent(run_mock)[1]


@pytest.mark.parametrize(("current", "code"), _REFUSED_READS)
async def test_witness_set_refuses_every_other_first_read(current: str, code: str) -> None:
    connector = WsfcConnector()
    run_mock = _run_read_then_set(current, '{"ok":true}')
    with (
        patch.object(connector, "_run_command", run_mock),
        pytest.raises(WitnessChangeRefusedError) as raised,
    ):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    assert run_mock.await_count == 1
    assert "Set-ClusterQuorum" not in _scripts_sent(run_mock)[0]
    error, message = _caller_text(raised.value)
    assert message == _nothing_changed(code)
    assert error is not None and error.endswith(_nothing_changed(code))


@pytest.mark.parametrize(
    "read_answer",
    [
        pytest.param(_completed_process(stdout="", exit_status=1), id="read-exits-not-0"),
        pytest.param(_completed_process(stdout=""), id="read-gives-nothing"),
        pytest.param(_completed_process(stdout="not json"), id="read-not-json"),
        pytest.param(OSError("connection lost"), id="read-raises"),
    ],
)
async def test_witness_set_refuses_when_the_first_read_fails(read_answer: Any) -> None:
    connector = WsfcConnector()
    run_mock = AsyncMock(side_effect=[read_answer, _completed_process(stdout='{"ok":true}')])
    with (
        patch.object(connector, "_run_command", run_mock),
        pytest.raises(WitnessChangeRefusedError) as raised,
    ):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    assert run_mock.await_count == 1
    assert "Set-ClusterQuorum" not in _scripts_sent(run_mock)[0]
    assert _caller_text(raised.value)[1] == _nothing_changed("read-failed")


_LAST_CHECK_CLAUSE = re.compile(
    r"\(\(\$cqt -eq '(?P<mode>[^']+)'\) -and "
    r"(?:\(\$null -eq \$crt\)|\(\$crt -eq '(?P<kind>[^']+)'\))\)"
)


def _last_check_allows(quorum_mode: str, witness_kind: str | None) -> bool:
    """Evaluate the PowerShell last-check condition the way PowerShell does.

    The condition must be only ``-or``-joined clauses of the one shape the
    regex reads; ``-eq`` on strings ignores case, and ``$null -eq ''`` is false.
    """
    clauses = _last_check_condition().split(" -or ")
    matches = [_LAST_CHECK_CLAUSE.fullmatch(clause) for clause in clauses]
    assert all(matches), _last_check_condition()
    for match in matches:
        assert match is not None
        kind = match["kind"]
        mode_ok = quorum_mode.casefold() == match["mode"].casefold()
        kind_ok = (
            witness_kind is None
            if kind is None
            else witness_kind is not None and witness_kind.casefold() == kind.casefold()
        )
        if mode_ok and kind_ok:
            return True
    return False


@pytest.mark.parametrize(
    ("quorum_mode", "witness_kind", "allowed"),
    [
        pytest.param("NodeMajority", None, True, id="no-witness"),
        pytest.param("NodeAndDiskMajority", "Physical Disk", True, id="disk-witness"),
        pytest.param("NodeAndFileShareMajority", "File Share Witness", True, id="file-share"),
        pytest.param("NodeAndCloudMajority", "Cloud Witness", False, id="cloud-witness"),
        pytest.param("DiskOnly", "Physical Disk", False, id="disk-only-with-physical-disk"),
        # Get-ClusterQuorum gave no object: $cqt is '' and $crt stays $null.
        pytest.param("", None, False, id="empty-quorum-lookup"),
        pytest.param("NodeMajority", "", False, id="witness-without-a-kind"),
        pytest.param("NodeAndDiskMajority", "Other Type", False, id="unknown-witness-kind"),
    ],
)
def test_last_check_uses_the_same_list_as_the_first_read(
    quorum_mode: str, witness_kind: str | None, allowed: bool
) -> None:
    assert _last_check_allows(quorum_mode, witness_kind) is allowed
    assert _state_is_allowed(quorum_mode, witness_kind) is allowed


async def test_witness_set_refuses_when_the_last_check_refuses() -> None:
    connector = WsfcConnector()
    run_mock = _run_read_then_set(_DISK_WITNESS, '{"refused":"last-check-refused"}')
    with (
        patch.object(connector, "_run_command", run_mock),
        pytest.raises(WitnessChangeRefusedError) as raised,
    ):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    assert _caller_text(raised.value)[1] == _nothing_changed("last-check-refused")


async def test_witness_set_refuses_when_a_lookup_of_the_last_check_fails() -> None:
    connector = WsfcConnector()
    run_mock = _run_read_then_set(_DISK_WITNESS, '{"refused":"last-check-failed"}')
    with (
        patch.object(connector, "_run_command", run_mock),
        pytest.raises(WitnessChangeRefusedError) as raised,
    ):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    assert run_mock.await_count == 2
    error, message = _caller_text(raised.value)
    assert message == _nothing_changed("last-check-failed")
    assert error is not None and error.endswith(_nothing_changed("last-check-failed"))


def test_the_last_check_catches_a_failed_lookup_before_the_change() -> None:
    script = _change_script("-NoWitness")
    try_block = script[script.index("try {") : script.index("catch {")]
    assert "Get-ClusterQuorum" in try_block
    assert "Get-ClusterResource" in try_block
    assert "Set-ClusterQuorum" not in try_block
    failed_branch = script[script.index("if (-not $lookup_ok) {") : script.index("elseif")]
    assert "refused = 'last-check-failed'" in failed_branch
    assert "Set-ClusterQuorum" not in failed_branch
    # The change and its readback come after the catch, in the last branch.
    change_branch = script[script.index("} else {") :]
    assert "Set-ClusterQuorum -NoWitness" in change_branch
    assert "catch" not in change_branch


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(hvac.exceptions.Forbidden("permission denied"), id="secret-store-refuses"),
        pytest.param(
            TargetSecretForbiddenError(target_name="wsfc-test", secret_ref="meho/testing/x"),
            id="secret-store-refuses-target-ref",
        ),
        pytest.param(
            ConnectorAuthError("sign-in refused", status_code=401, cause="credential_refused"),
            id="sign-in-fails",
        ),
        pytest.param(
            TargetSecretNotFoundError(target_name="wsfc-test", secret_ref="meho/testing/x"),
            id="target-secret-missing",
        ),
    ],
)
async def test_witness_set_passes_the_dispatcher_errors_of_the_first_read(
    error: Exception,
) -> None:
    connector = WsfcConnector()
    run_mock = AsyncMock(side_effect=[error, _completed_process(stdout='{"ok":true}')])
    with (
        patch.object(connector, "_run_command", run_mock),
        pytest.raises(type(error)) as raised,
    ):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    assert raised.value is error
    assert not isinstance(raised.value, WitnessChangeRefusedError)
    assert run_mock.await_count == 1
    assert "Set-ClusterQuorum" not in _scripts_sent(run_mock)[0]


async def test_a_failure_after_the_change_was_sent_keeps_its_own_message() -> None:
    connector = WsfcConnector()
    run_mock = AsyncMock(
        side_effect=[
            _completed_process(stdout=_DISK_WITNESS),
            _completed_process(stdout="", stderr="Set-ClusterQuorum failed", exit_status=1),
        ]
    )
    with (
        patch.object(connector, "_run_command", run_mock),
        pytest.raises(PwshRunError) as raised,
    ):
        await wsfc_witness_set(connector, _TARGET, {"witness_type": "node_majority"})
    assert run_mock.await_count == 2
    error, message = _caller_text(raised.value)
    assert "MEHO changed nothing" not in message
    assert error is not None and "MEHO changed nothing" not in error


def test_witness_set_declares_that_it_can_be_undone() -> None:
    op = next(op for op in WSFC_OPS if op.op_id == "wsfc.witness.set")
    assert op.cannot_be_undone is False


@pytest.mark.parametrize(
    ("params", "code"),
    [
        # cloud witness excluded (secret can't ride the transport)
        pytest.param({"witness_type": "cloud"}, "witness-type-unknown", id="cloud"),
        pytest.param({"witness_type": "disk"}, "resource-missing", id="disk-without-resource"),
        pytest.param(
            {"witness_type": "disk", "resource": " "}, "resource-missing", id="disk-blank"
        ),
        pytest.param({"witness_type": "file_share"}, "path-missing", id="file-share-without-path"),
        pytest.param(
            {"witness_type": "file_share", "path": ""}, "path-missing", id="file-share-empty"
        ),
    ],
)
async def test_witness_set_rejects_bad_params(params: dict[str, Any], code: str) -> None:
    connector = WsfcConnector()
    run_mock = _run("{}")
    with (
        patch.object(connector, "_run_command", run_mock),
        pytest.raises(WitnessChangeRefusedError) as raised,
    ):
        await wsfc_witness_set(connector, _TARGET, params)
    run_mock.assert_not_awaited()
    error, message = _caller_text(raised.value)
    assert message == _nothing_changed(code)
    assert error is not None and error.endswith(_nothing_changed(code))


def test_no_write_op_exposes_a_secret_value_field() -> None:
    """The secret-leak guard at the schema level: no op accepts a plaintext
    secret-value parameter (password / secret / cloud-witness access key), so a
    secret can never reach the ``-EncodedCommand`` argv. (The cloud witness,
    whose ``-AccessKey`` is a secret, is deliberately not offered.)"""
    secret_fields = {"password", "secret", "access_key", "accesskey", "accountkey"}
    for op in WSFC_OPS:
        props = op.parameter_schema.get("properties", {})
        leaked = secret_fields & {key.lower() for key in props}
        assert not leaked, (op.op_id, sorted(leaked))


# ---------------------------------------------------------------------------
# about (fingerprint wrapper) + probe
# ---------------------------------------------------------------------------


async def test_about_maps_fingerprint_into_identity_dict() -> None:
    connector = WsfcConnector()
    payload = (
        '{"Hostname":"SQL01","OsVersion":"10.0.20348","BuildNumber":"20348",'
        '"PowerShellVersion":"5.1.20348.1","FailoverClustersModule":true,'
        '"ClusterName":"c1sql1","ClusterFunctionalLevel":11}'
    )
    run_mock = _run(payload)
    with patch.object(connector, "_run_command", run_mock):
        result = await connector.about(_TARGET, {})
    assert "Get-Module -ListAvailable -Name FailoverClusters" in _script_from_call(run_mock)
    assert result["vendor"] == "microsoft"
    assert result["product"] == "windows-failover-cluster"
    assert result["version"] == "10.0.20348"
    assert result["build"] == "20348"
    assert result["hostname"] == "SQL01"
    assert result["cluster_name"] == "c1sql1"
    assert result["cluster_functional_level"] == 11
    assert result["failover_clusters_module"] is True
    assert result["powershell_version"] == "5.1.20348.1"


async def test_probe_failover_module_absent() -> None:
    connector = WsfcConnector()
    with (
        patch.object(connector, "_connect", AsyncMock(return_value=MagicMock())),
        patch.object(connector, "_run_command", _run('{"module":false,"cluster":null}')),
    ):
        result = await connector.probe(_TARGET)
    assert result.ok is False
    assert result.reason == "failover_module_absent"


async def test_probe_not_cluster_member() -> None:
    connector = WsfcConnector()
    with (
        patch.object(connector, "_connect", AsyncMock(return_value=MagicMock())),
        patch.object(connector, "_run_command", _run('{"module":true,"cluster":null}')),
    ):
        result = await connector.probe(_TARGET)
    assert result.ok is False
    assert result.reason == "not_cluster_member"


async def test_probe_ok_when_member() -> None:
    connector = WsfcConnector()
    with (
        patch.object(connector, "_connect", AsyncMock(return_value=MagicMock())),
        patch.object(connector, "_run_command", _run('{"module":true,"cluster":"c1sql1"}')),
    ):
        result = await connector.probe(_TARGET)
    assert result.ok is True
    assert result.reason is None


@pytest.mark.parametrize(
    "boom",
    [
        OSError("connection reset by peer"),
        asyncssh.ConnectionLost("channel closed mid-command"),
        TimeoutError("probe script timed out"),
    ],
)
async def test_probe_command_failed_when_run_command_raises_after_connect(boom: Exception) -> None:
    connector = WsfcConnector()
    with (
        patch.object(connector, "_connect", AsyncMock(return_value=MagicMock())),
        patch.object(connector, "_run_command", AsyncMock(side_effect=boom)),
    ):
        result = await connector.probe(_TARGET)
    assert result.ok is False
    assert result.reason == "command_failed"


async def test_probe_tcp_unreachable_and_auth_failed() -> None:
    connector = WsfcConnector()
    with patch.object(connector, "_connect", AsyncMock(side_effect=OSError("no route"))):
        assert (await connector.probe(_TARGET)).reason == "tcp_unreachable"
    with patch.object(
        connector, "_connect", AsyncMock(side_effect=asyncssh.PermissionDenied("no"))
    ):
        assert (await connector.probe(_TARGET)).reason == "ssh_auth_failed"


async def test_fingerprint_unreachable_is_not_an_exception() -> None:
    connector = WsfcConnector()
    with patch.object(connector, "_run_command", AsyncMock(side_effect=OSError("down"))):
        result = await connector.fingerprint(_TARGET)
    assert result.reachable is False
    assert result.vendor == "microsoft"
    assert result.product == "windows-failover-cluster"
    assert "error" in result.extras
