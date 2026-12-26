# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A write operation takes every value its target can hold, so an old state can be set back.

Each test sends a value through the operation's own input check first, then through
the handler, and checks the call the handler builds. ``_run_command`` is a fake; no
Windows server is needed.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from meho_backplane.connectors.kubernetes.ops_write_meta import WRITE_CAUTION_OPS
from meho_backplane.connectors.msad import MsadConnector
from meho_backplane.connectors.msad.ops_domain_config import DOMAIN_CONFIG_OPS, exact_age_ticks
from meho_backplane.connectors.windows_dns import WindowsDnsConnector
from meho_backplane.connectors.windows_dns.ops_forwarder import FORWARDER_OPS, MAX_FORWARDERS
from meho_backplane.connectors.windows_dns.ops_zone_settings import ZONE_SETTINGS_OPS
from meho_backplane.connectors.winsrv import WinsrvConnector
from meho_backplane.connectors.winsrv.ops_time import TIME_OPS
from meho_backplane.operations._validate import validate_params
from meho_backplane.settings import get_settings

_OPS: dict[str, Any] = {
    op.op_id: op
    for op in (
        *FORWARDER_OPS,
        *ZONE_SETTINGS_OPS,
        *TIME_OPS,
        *DOMAIN_CONFIG_OPS,
        *WRITE_CAUTION_OPS,
    )
}
_TARGET = SimpleNamespace(
    name="dc-test", host="dc.test.invalid", port=22, secret_ref="meho/testing/dc/dc-test"
)
#: The longest command line ``cmd.exe`` takes, the default shell of the Windows SSH server.
_WINDOWS_COMMAND_LINE = 8191


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _refused(op_id: str, params: dict[str, Any]) -> bool:
    return validate_params(_OPS[op_id].parameter_schema, params) != []


async def _command(connector: Any, op_id: str, params: dict[str, Any], answer: Any) -> str:
    """Check *params* like the dispatcher, run the handler, return the command it sent."""
    assert validate_params(_OPS[op_id].parameter_schema, params) == []
    proc = MagicMock(stdout=json.dumps(answer), stderr="", exit_status=0)
    run = AsyncMock(return_value=proc)
    with patch.object(connector, "_run_command", run):
        await getattr(connector, _OPS[op_id].handler_attr)(_TARGET, params)
    command: str = run.await_args.args[1]
    return command


async def _script(connector: Any, op_id: str, params: dict[str, Any], answer: Any) -> str:
    command = await _command(connector, op_id, params, answer)
    return base64.b64decode(command.rsplit(" ", 1)[1]).decode("utf-16-le")


# ---------------------------------------------------------------------------
# windns
# ---------------------------------------------------------------------------


async def test_an_empty_forwarder_list_removes_every_forwarder() -> None:
    script = await _script(
        WindowsDnsConnector(),
        "windns.forwarder.set",
        {"ip_addresses": []},
        {"ip_addresses": []},
    )
    assert "Set-DnsServerForwarder" not in script
    assert (
        "$old = @((Get-DnsServerForwarder).IPAddress | Where-Object { $_ }); "
        "if ($old.Count -gt 0) { Remove-DnsServerForwarder -IPAddress $old -Force };"
    ) in script


async def test_the_root_hint_flag_is_set_before_the_forwarders_are_removed() -> None:
    script = await _script(
        WindowsDnsConnector(),
        "windns.forwarder.set",
        {"ip_addresses": [], "use_root_hint": True},
        {"ip_addresses": []},
    )
    flag = script.index("Set-DnsServerForwarder -UseRootHint $true;")
    assert flag < script.index("Remove-DnsServerForwarder")


async def test_the_longest_forwarder_list_fits_a_windows_command_line() -> None:
    addresses = [f"2001:db8:1111:2222:3333:4444:5555:{n:04x}" for n in range(0x1000, 0x1000 + 50)]
    assert len(addresses) == MAX_FORWARDERS
    command = await _command(
        WindowsDnsConnector(),
        "windns.forwarder.set",
        {"ip_addresses": addresses, "use_root_hint": False},
        {"ip_addresses": addresses},
    )
    assert len(command) < _WINDOWS_COMMAND_LINE


@pytest.mark.parametrize("answer", [{}, {"ip_addresses": None}, {"ip_addresses": [None]}, []])
@pytest.mark.parametrize("op_id", ["windns.forwarder.list", "windns.forwarder.set"])
async def test_an_unreadable_forwarder_answer_is_not_an_empty_list(op_id: str, answer: Any) -> None:
    params = {"ip_addresses": []} if op_id == "windns.forwarder.set" else {}
    with pytest.raises(ValueError, match="forwarder read"):
        await _script(WindowsDnsConnector(), op_id, params, answer)


@pytest.mark.parametrize("seconds", [86401, 604800, 4294967295])
async def test_zone_set_takes_a_ttl_longer_than_a_day(seconds: int) -> None:
    script = await _script(
        WindowsDnsConnector(),
        "windns.zone.set",
        {"zone": "example.test", "soa_minimum_ttl_seconds": seconds},
        {"zone": "example.test"},
    )
    assert f"[System.TimeSpan]::FromSeconds({seconds});" in script


# ---------------------------------------------------------------------------
# winsrv
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sync_from", "keyword", "shown"),
    [("domain", "domhier", "NT5DS"), ("all", "all", "AllSync"), ("none", "no", "NoSync")],
)
async def test_time_set_sets_every_source_type_back(
    sync_from: str, keyword: str, shown: str
) -> None:
    script = await _script(
        WinsrvConnector(),
        "winsrv.time.set",
        {"sync_from": sync_from},
        {"ntp_server": "", "type": shown, "announce_flags": 10},
    )
    # No peers in the call: the stored list is left alone.
    assert f"& w32tm /config /syncfromflags:{keyword} /update" in script
    assert "manualpeerlist" not in script


async def test_time_set_sets_the_stored_peers_with_another_source() -> None:
    script = await _script(
        WinsrvConnector(),
        "winsrv.time.set",
        {"sync_from": "domain", "peers": ["time.example.test,0x9"]},
        {"ntp_server": "time.example.test,0x9", "type": "NT5DS", "announce_flags": 10},
    )
    assert "$peers = 'time.example.test,0x9';" in script
    assert '/config "/manualpeerlist:$peers" /syncfromflags:domhier /update' in script


async def test_time_set_takes_more_than_five_peers() -> None:
    peers = [f"ntp{n}.example.test,0x8" for n in range(20)]
    command = await _command(
        WinsrvConnector(),
        "winsrv.time.set",
        {"peers": peers},
        {"ntp_server": " ".join(peers), "type": "NTP", "announce_flags": 10},
    )
    assert len(command) < _WINDOWS_COMMAND_LINE


@pytest.mark.parametrize("shown", ["NTP", "", None])
async def test_time_set_fails_when_the_server_shows_another_type(shown: str | None) -> None:
    with pytest.raises(ValueError, match="time source type"):
        await _script(
            WinsrvConnector(),
            "winsrv.time.set",
            {"sync_from": "domain"},
            {"ntp_server": "", "type": shown, "announce_flags": 10},
        )


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"reliable": True},
        {"sync_from": "manual"},
        {"sync_from": "domhier"},
        {"sync_from": None},
        {"sync_from": "none", "peers": []},
        {"sync_from": "domain", "peers": ["a b"]},
    ],
)
async def test_time_set_refuses_bad_input_twice(params: dict[str, Any]) -> None:
    """The input check refuses it before approval, and the handler before it runs."""
    assert _refused("winsrv.time.set", params)
    connector = WinsrvConnector()
    run = AsyncMock()
    with patch.object(connector, "_run_command", run), pytest.raises(ValueError):
        await connector.winsrv_time_set(_TARGET, params)
    run.assert_not_awaited()


# ---------------------------------------------------------------------------
# msad
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("age", "ticks"),
    [
        ("00:00:00", 0),
        ("00:00:00.0000001", 1),
        ("0.12:00:00", 432_000_000_000),
        ("41.23:59:30", 36_287_700_000_000),
        ("1.00:00:00.5", 864_005_000_000),
        ("10675199.02:48:05.4775807", 2**63 - 1),
    ],
)
async def test_password_policy_set_takes_an_age_that_is_not_whole_days(
    age: str, ticks: int
) -> None:
    assert exact_age_ticks("max_age", age) == ticks
    script = await _script(
        MsadConnector(),
        "msad.domain.password-policy.set",
        {"max_age": age, "min_age": "00:00:00"},
        {"domain": "example.test"},
    )
    assert f"-MaxPasswordAge ([System.TimeSpan]::FromTicks({ticks}))" in script
    assert "-MinPasswordAge ([System.TimeSpan]::FromTicks(0))" in script


async def test_domain_settings_shows_the_exact_ages() -> None:
    script = await _script(MsadConnector(), "msad.domain.settings", {}, {"domain": "example.test"})
    assert "max_age = [string]$p.MaxPasswordAge;" in script
    assert "min_age = [string]$p.MinPasswordAge;" in script


@pytest.mark.parametrize(
    "params",
    [{"max_age": "1.00:00:00", "max_age_days": 1}, {"max_age": "42"}, {"min_age": None}],
)
def test_password_policy_set_refuses_an_unclear_age_before_approval(params: dict[str, Any]) -> None:
    assert _refused("msad.domain.password-policy.set", params)


@pytest.mark.parametrize("quota", [1001, 2147483647])
async def test_machine_account_quota_set_takes_a_high_limit(quota: int) -> None:
    script = await _script(
        MsadConnector(),
        "msad.domain.machine-account-quota.set",
        {"quota": quota},
        {"domain": "example.test"},
    )
    assert f"@{{'ms-DS-MachineAccountQuota' = {quota}}};" in script


# ---------------------------------------------------------------------------
# k8s
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("replicas", "refused"), [(1001, False), (2147483647, False), (2147483648, True), (-1, True)]
)
def test_scale_takes_every_replica_count_of_the_api(replicas: int, refused: bool) -> None:
    params = {"name": "web", "namespace": "shop", "replicas": replicas}
    assert _refused("k8s.scale", params) is refused
