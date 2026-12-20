# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for optional ``ttl`` on ``bind9.record.add`` and remove-then-restore round-trip (#7681)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import dns.name
import dns.rdatatype
import dns.zone
import pytest

from meho_backplane.connectors.bind9 import ops_record
from meho_backplane.connectors.bind9.ops_record import (
    ZoneEditRefusedError,
    _add_record_to_zonefile,
    _remove_record_from_zonefile,
    bind9_record_add,
)

_ZONE = "example.test"
_BASE_ZONEFILE = """\
$TTL 3600
@       IN SOA  ns1.example.test. hostmaster.example.test. (
                2026120101 ; serial
                3600       ; refresh
                900        ; retry
                604800     ; expire
                300 )      ; minimum
@       IN NS   ns1.example.test.
ns1     IN A    192.0.2.10
app     300 IN A 192.0.2.50
"""


def _rr_ttl(zone_text: str, fqdn: str, rtype: str = "A") -> tuple[int, set[str]]:
    zone = dns.zone.from_text(zone_text, origin=f"{_ZONE}.", relativize=False, check_origin=False)
    rdataset = zone.get_rdataset(dns.name.from_text(f"{fqdn}."), dns.rdatatype.from_text(rtype))
    assert rdataset is not None
    return rdataset.ttl, {r.to_text() for r in rdataset}


def test_remove_then_add_with_ttl_restores_exact_record_and_lifetime() -> None:
    before_ttl, before_ips = _rr_ttl(_BASE_ZONEFILE, "app.example.test")
    assert before_ttl == 300
    assert before_ips == {"192.0.2.50"}

    removed_text = _remove_record_from_zonefile(
        _BASE_ZONEFILE, zone_name=_ZONE, fqdn="app.example.test"
    )
    assert "192.0.2.50" not in removed_text

    restored_text = _add_record_to_zonefile(
        removed_text,
        zone_name=_ZONE,
        fqdn="app.example.test",
        ip="192.0.2.50",
        record_type="A",
        explicit_ttl=300,
    )
    after_ttl, after_ips = _rr_ttl(restored_text, "app.example.test")
    assert after_ttl == 300
    assert after_ips == {"192.0.2.50"}


def test_add_without_ttl_defaults_to_3600_for_new_name() -> None:
    updated = _add_record_to_zonefile(
        _BASE_ZONEFILE,
        zone_name=_ZONE,
        fqdn="fresh.example.test",
        ip="192.0.2.60",
        record_type="A",
    )
    ttl, ips = _rr_ttl(updated, "fresh.example.test")
    assert ttl == 3600
    assert ips == {"192.0.2.60"}


def test_add_with_mismatched_explicit_ttl_on_existing_rrset_fails_closed() -> None:
    with pytest.raises(ZoneEditRefusedError, match="TTL 300"):
        _add_record_to_zonefile(
            _BASE_ZONEFILE,
            zone_name=_ZONE,
            fqdn="app.example.test",
            ip="192.0.2.51",
            record_type="A",
            explicit_ttl=600,
        )


def test_add_with_matching_explicit_ttl_on_existing_rrset_succeeds() -> None:
    updated = _add_record_to_zonefile(
        _BASE_ZONEFILE,
        zone_name=_ZONE,
        fqdn="app.example.test",
        ip="192.0.2.51",
        record_type="A",
        explicit_ttl=300,
    )
    ttl, ips = _rr_ttl(updated, "app.example.test")
    assert ttl == 300
    assert ips == {"192.0.2.50", "192.0.2.51"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_ttl", [-1, -10, True, False, "300", 2147483648, 3.5])
async def test_bind9_record_add_refuses_invalid_ttl_before_ssh(bad_ttl: Any) -> None:
    connector = AsyncMock()
    with pytest.raises(ValueError, match="ttl must be a whole number from 0 to 2147483647"):
        await bind9_record_add(
            connector,
            target=object(),
            params={"fqdn": "app.example.test", "ip": "192.0.2.50", "ttl": bad_ttl},
        )
    connector.remote_bash.assert_not_called()


def test_remove_then_add_with_zero_ttl_restores_rfc2181_zero_ttl() -> None:
    zero_zone = _BASE_ZONEFILE.replace("app     300 IN A 192.0.2.50", "app     0 IN A 192.0.2.50")
    before_ttl, before_ips = _rr_ttl(zero_zone, "app.example.test")
    assert before_ttl == 0
    assert before_ips == {"192.0.2.50"}

    removed_text = _remove_record_from_zonefile(zero_zone, zone_name=_ZONE, fqdn="app.example.test")
    assert "192.0.2.50" not in removed_text

    restored_text = _add_record_to_zonefile(
        removed_text,
        zone_name=_ZONE,
        fqdn="app.example.test",
        ip="192.0.2.50",
        record_type="A",
        explicit_ttl=0,
    )
    after_ttl, after_ips = _rr_ttl(restored_text, "app.example.test")
    assert after_ttl == 0
    assert after_ips == {"192.0.2.50"}


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, 300])
async def test_bind9_record_add_handler_forwards_explicit_ttl_into_zonefile(
    monkeypatch: pytest.MonkeyPatch, ttl: int
) -> None:
    captured: dict[str, str] = {}

    async def fake_sudo(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_resolve(*_args: Any, **_kwargs: Any) -> tuple[str, str, None]:
        return (_ZONE, "/etc/bind/db.example.test", None)

    async def fake_apply(*_args: Any, plan: Any, **_kwargs: Any) -> tuple[Any, None]:
        zone_plan = plan(_BASE_ZONEFILE)
        captured["new_text"] = zone_plan.new_text
        return (
            SimpleNamespace(
                state_before=_BASE_ZONEFILE,
                state_after=zone_plan.new_text,
                reload_cmd="rndc reload example.test",
                verify_stdout="192.0.2.77",
            ),
            None,
        )

    monkeypatch.setattr(ops_record, "_sudo_password_from_target", fake_sudo)
    monkeypatch.setattr(ops_record, "_resolve_zone_and_path", fake_resolve)
    monkeypatch.setattr(ops_record, "_apply_zone_change", fake_apply)

    res = await bind9_record_add(
        AsyncMock(),
        target=object(),
        params={"fqdn": "zero-or-custom.example.test", "ip": "192.0.2.77", "ttl": ttl},
    )
    assert res["fqdn"] == "zero-or-custom.example.test"
    written_ttl, written_ips = _rr_ttl(captured["new_text"], "zero-or-custom.example.test")
    assert written_ttl == ttl
    assert written_ips == {"192.0.2.77"}
