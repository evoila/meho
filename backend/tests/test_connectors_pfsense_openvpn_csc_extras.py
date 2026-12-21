# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``pfsense.openvpn.csc.sync`` sets name servers, push reset and allowed extra options.

A new override gets them with the entry. An existing override only gets
what it lacks; a different value already there refuses the entry and
nothing is written. Option lines outside a short allowlist are refused
before any SSH call. The fragment's stale check covers the three fields.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from meho_backplane.connectors.pfsense.ops_openvpn_csc import (
    OPENVPN_CSC_OPS,
    build_csc_sync_playback,
)
from meho_backplane.connectors.pfsense.refusal import PfSenseRefusedError
from tests.test_connectors_pfsense_openvpn_onboarding import (  # noqa: F401 -- fixture
    _after_config,
    _config,
    _csc_row,
    _entry,
    _env,
    _Fake,
    _needs_php,
    _php_csc_config,
    _plan_for,
    _run_php,
    _sync,
    _users,
)

_DNS = ["192.0.2.53", "192.0.2.54"]
_OPTS = [
    'push "flush-dns"',
    'push "register-dns"',
    'push "route-gateway 198.51.100.1"',
    'push "topology subnet"',
]


def _csc_x(
    name: str,
    tunnel: str = "",
    *,
    dns: list[str] | None = None,
    reset: bool = False,
    custom: str = "",
) -> str:
    """An override on server 1 with the three extra fields."""
    extra = "".join(f"<dns_server{i}>{d}</dns_server{i}>" for i, d in enumerate(dns or [], 1))
    extra += "<push_reset>yes</push_reset>" if reset else ""
    extra += f"<custom_options>{custom}</custom_options>" if custom else ""
    return (
        f"<openvpn-csc><common_name>{name}</common_name><server_list>1</server_list>"
        f"<description>d {name}</description><tunnel_network>{tunnel}</tunnel_network>"
        f"<local_network></local_network>{extra}</openvpn-csc>"
    )


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"dns_servers": "192.0.2.53"},
        {"dns_servers": ["192.0.2.1"] * 1 + ["192.0.2.2", "192.0.2.3", "192.0.2.4", "192.0.2.5"]},
        {"dns_servers": ["not-an-address"]},
        {"dns_servers": ["2001:db8::1"]},
        {"dns_servers": ["192.0.2.53", "192.0.2.53"]},
        {"dns_servers": [53]},
        {"push_reset": "yes"},
        {"push_reset": 1},
        {"custom_options": 'push "flush-dns"'},
        {"custom_options": ['push "route 10.0.0.0 255.0.0.0"']},
        {"custom_options": ["script-security 2"]},
        {"custom_options": ['push "route-gateway not-an-address"']},
        {"custom_options": ['push "flush-dns";up /tmp/x']},
        {"custom_options": ['push "flush-dns"\n!rm -rf /']},
        {"custom_options": ["push 'flush-dns'"]},
        {"custom_options": [None]},
        {"custom_options": ['push "flush-dns"'] * 11},
        {
            "custom_options": [
                'push "route-gateway 198.51.100.1"',
                'push "route-gateway 198.51.100.2"',
            ]
        },
    ],
)
async def test_bad_input_is_refused_before_any_ssh_call(extra: dict[str, Any]) -> None:
    fake = _Fake([_config(users=_users("guest-1"))])
    with pytest.raises(ValueError):
        await _sync(fake, [_entry(tunnel_address="198.51.100.9", **extra)])
    assert fake.commands == []


@pytest.mark.parametrize(
    "extra",
    [
        {"custom_options": ['push "auth-token synthetic-demo-value-994"']},
        {"dns_servers": ["synthetic-demo-value-994"]},
        {"push_reset": "synthetic-demo-value-994"},
    ],
)
async def test_rejected_input_errors_never_echo_caller_values(extra: dict[str, Any]) -> None:
    """Validation errors must never copy rejected caller values (potential credentials)."""
    fake = _Fake([_config(users=_users("guest-1"))])
    with pytest.raises(ValueError) as exc_info:
        await _sync(fake, [_entry(tunnel_address="198.51.100.9", **extra)])
    assert "synthetic-demo-value-994" not in str(exc_info.value)
    assert fake.commands == []


def test_option_lines_are_written_in_their_plain_form() -> None:
    (row,) = _plan_for(
        _config(),
        [
            _entry(
                tunnel_address="198.51.100.9",
                custom_options=[
                    '  push   "topology   subnet" ',
                    'push "dhcp-option DNS 192.0.2.7"',
                ],
            )
        ],
    )
    assert row["custom_options_added"] == [
        'push "topology subnet"',
        'push "dhcp-option DNS 192.0.2.7"',
    ]


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


def test_new_entry_gets_every_field() -> None:
    (row,) = _plan_for(
        _config(),
        [
            _entry(
                tunnel_address="198.51.100.9",
                dns_servers=_DNS,
                push_reset=True,
                custom_options=_OPTS,
            )
        ],
    )
    assert row["action"] == "create"
    assert row["dns_servers"] == _DNS
    assert row["push_reset"] is True
    assert row["custom_options_added"] == _OPTS


def test_existing_entry_gets_what_it_lacks() -> None:
    csc = _csc_x("guest-1", "198.51.100.5/24", custom='push "flush-dns"')
    (row,) = _plan_for(
        _config(csc=csc),
        [_entry(dns_servers=_DNS, push_reset=True, custom_options=_OPTS)],
    )
    assert row["action"] == "update"
    assert row["dns_servers"] == _DNS and row["push_reset"] is True
    assert row["custom_options_added"] == _OPTS[1:]


def test_existing_entry_with_the_same_values_is_unchanged() -> None:
    csc = _csc_x(
        "guest-1",
        "198.51.100.5/24",
        dns=_DNS,
        reset=True,
        custom='push "flush-dns";push  "topology subnet"\npush "register-dns"',
    )
    (row,) = _plan_for(
        _config(csc=csc),
        [
            _entry(
                dns_servers=_DNS,
                push_reset=False,  # never turned off
                custom_options=['push "topology subnet"', 'push "register-dns"'],
            )
        ],
    )
    assert row["action"] == "unchanged"
    assert row["push_reset"] is True and row["custom_options_added"] == []


@pytest.mark.parametrize(
    ("csc", "entry", "reason"),
    [
        (
            _csc_x("guest-1", "198.51.100.5/24", dns=["192.0.2.99"]),
            {"dns_servers": _DNS},
            "dns_conflict",
        ),
        # The same servers in another order is a different list.
        (
            _csc_x("guest-1", "198.51.100.5/24", dns=list(reversed(_DNS))),
            {"dns_servers": _DNS},
            "dns_conflict",
        ),
        (
            _csc_x("guest-1", "198.51.100.5/24", custom='push "route-gateway 198.51.100.254"'),
            {"custom_options": ['push "route-gateway 198.51.100.1"']},
            "option_conflict",
        ),
        (
            _csc_x("guest-1", "198.51.100.5/24", custom='push "topology net30"'),
            {"custom_options": ['push "topology subnet"']},
            "option_conflict",
        ),
        # Unquoted OpenVPN escaped-space push syntax must also conflict.
        (
            _csc_x("guest-1", "198.51.100.5/24", custom=r"push route-gateway\ 198.51.100.254"),
            {"custom_options": ['push "route-gateway 198.51.100.1"']},
            "option_conflict",
        ),
        (
            _csc_x("guest-1", "198.51.100.5/24", custom=r"push topology\ net30"),
            {"custom_options": ['push "topology subnet"']},
            "option_conflict",
        ),
    ],
)
def test_a_different_value_already_there_is_refused(
    csc: str, entry: dict[str, Any], reason: str
) -> None:
    (row,) = _plan_for(_config(csc=csc), [_entry(**entry)])
    assert row["action"] == "refused" and row["reason"] == reason


async def test_a_conflict_writes_nothing() -> None:
    csc = _csc_x("guest-1", "198.51.100.5/24", dns=["192.0.2.99"])
    fake = _Fake([_config(csc=csc, users=_users("guest-1"))])
    with pytest.raises(PfSenseRefusedError, match="dns_conflict"):
        await _sync(fake, [_entry(dns_servers=_DNS)])
    assert not fake.wrote


# ---------------------------------------------------------------------------
# The handler
# ---------------------------------------------------------------------------


async def test_sync_writes_and_reads_back_the_new_fields() -> None:
    users = _users("guest-1")
    after = _after_config(
        _csc_x("guest-1", "198.51.100.9/24", dns=_DNS, reset=True, custom=";".join(_OPTS)),
        users=users,
    )
    fake = _Fake([_config(users=users), after])
    out = await _sync(
        fake,
        [
            _entry(
                tunnel_address="198.51.100.9",
                dns_servers=_DNS,
                push_reset=True,
                custom_options=_OPTS,
            )
        ],
    )
    assert out["status"] == "synced" and out["verified"] is True
    Draft202012Validator(
        next(op for op in OPENVPN_CSC_OPS if op.op_id == "pfsense.openvpn.csc.sync").response_schema
    ).validate(out)


@pytest.mark.parametrize(
    "after_csc",
    [
        _csc_x("guest-1", "198.51.100.9/24", reset=True, custom=";".join(_OPTS)),
        _csc_x("guest-1", "198.51.100.9/24", dns=_DNS, custom=";".join(_OPTS)),
        _csc_x("guest-1", "198.51.100.9/24", dns=_DNS, reset=True, custom='push "flush-dns"'),
    ],
)
async def test_sync_fails_when_the_read_back_misses_a_new_field(after_csc: str) -> None:
    users = _users("guest-1")
    fake = _Fake([_config(users=users), _after_config(after_csc, users=users)])
    with pytest.raises(RuntimeError, match="verification failed"):
        await _sync(
            fake,
            [
                _entry(
                    tunnel_address="198.51.100.9",
                    dns_servers=_DNS,
                    push_reset=True,
                    custom_options=_OPTS,
                )
            ],
        )


async def test_sync_fails_when_read_back_drops_an_existing_option() -> None:
    users = _users("guest-1")
    before = _config(
        users=users,
        csc=_csc_x("guest-1", "198.51.100.9/24", custom='push "flush-dns"'),
    )
    after = _after_config(
        _csc_x("guest-1", "198.51.100.9/24", custom='push "register-dns"'),
        users=users,
    )
    fake = _Fake([before, after])
    with pytest.raises(RuntimeError, match="verification failed"):
        await _sync(
            fake,
            [
                _entry(
                    custom_options=['push "flush-dns"', 'push "register-dns"'],
                )
            ],
        )


@pytest.mark.parametrize(
    "existing_custom",
    [
        'push "topology subnet";push "topology net30"',
        'push "topology net30";push "topology subnet"',
    ],
)
def test_plan_refuses_when_override_holds_matching_and_conflicting_option(
    existing_custom: str,
) -> None:
    (row,) = _plan_for(
        _config(csc=_csc_x("guest-1", "198.51.100.5/24", custom=existing_custom)),
        [_entry(custom_options=['push "topology subnet"'])],
    )
    assert row["action"] == "refused"
    assert row["reason"] == "option_conflict"


@pytest.mark.parametrize(
    ("existing_custom", "wanted"),
    [
        ("push 'topology net30'", 'push "topology subnet"'),
        ("push 'route-gateway 192.0.2.1'", 'push "route-gateway 198.51.100.1"'),
    ],
)
def test_plan_refuses_conflicting_single_quoted_existing_option(
    existing_custom: str, wanted: str
) -> None:
    (row,) = _plan_for(
        _config(csc=_csc_x("guest-1", "198.51.100.5/24", custom=existing_custom)),
        [_entry(custom_options=[wanted])],
    )
    assert row["action"] == "refused"
    assert row["reason"] == "option_conflict"


async def test_compare_only_shows_the_new_fields_and_writes_nothing() -> None:
    fake = _Fake([_config(users=_users("guest-1"))])
    out = await _sync(
        fake,
        [
            _entry(
                tunnel_address="198.51.100.9",
                dns_servers=_DNS,
                push_reset=True,
                custom_options=_OPTS,
            )
        ],
        compare_only=True,
    )
    (row,) = out["entries"]
    assert (row["dns_servers"], row["push_reset"], row["custom_options_added"]) == (
        _DNS,
        True,
        _OPTS,
    )
    assert "_set" not in row and "changed" not in row
    assert not fake.wrote


def test_the_current_option_text_never_goes_into_the_fragment() -> None:
    hostile = 'push "flush-dns"\n!touch /tmp/owned\n=evil'
    (row,) = _plan_for(
        _config(csc=_csc_x("guest-1", "198.51.100.5/24", dns=["192.0.2.1\n!x"], custom=hostile)),
        [_entry(custom_options=['push "register-dns"'])],
    )
    fragment = build_csc_sync_playback([row], 1)
    assert "touch" not in fragment and "evil" not in fragment and "!x" not in fragment
    assert all(not line.lstrip().startswith(("!", "=")) for line in fragment.splitlines())


# ---------------------------------------------------------------------------
# The PHP fragment, run for real
# ---------------------------------------------------------------------------


def _php_row(**fields: Any) -> dict[str, Any]:
    row = _csc_row("old", "1", "198.51.100.5/24")
    row.update(fields)
    return row


@_needs_php
def test_php_creates_an_entry_with_every_field(tmp_path: Path) -> None:
    plan = _plan_for(
        _config(),
        [
            _entry(
                "new",
                tunnel_address="198.51.100.9",
                dns_servers=_DNS,
                push_reset=True,
                custom_options=_OPTS,
            )
        ],
    )
    printed, out = _run_php(tmp_path, _php_csc_config([]), build_csc_sync_playback(plan, 0))
    assert printed == ""
    (entry,) = out["config"]["openvpn"]["openvpn-csc"]
    assert entry["dns_server1"] == _DNS[0] and entry["dns_server2"] == _DNS[1]
    assert "dns_server3" not in entry
    assert entry["push_reset"] == "yes"
    assert entry["custom_options"] == ";".join(_OPTS)


@_needs_php
def test_php_appends_to_the_option_text_and_keeps_it(tmp_path: Path) -> None:
    # The XML side and the PHP side hold the same override ("keep-me" options).
    xml = _config(csc=_csc_x("old", "198.51.100.5/24", custom="keep-me;"))
    plan = _plan_for(xml, [_entry("old", dns_servers=_DNS, custom_options=['push "flush-dns"'])])
    before = _php_csc_config([_php_row(custom_options="keep-me;\n")])
    printed, out = _run_php(tmp_path, before, build_csc_sync_playback(plan, 1))
    assert printed == ""
    (entry,) = out["config"]["openvpn"]["openvpn-csc"]
    assert entry["custom_options"] == 'keep-me;push "flush-dns"'
    assert (entry["dns_server1"], entry["dns_server2"]) == tuple(_DNS)
    assert "push_reset" not in entry


@_needs_php
@pytest.mark.parametrize(
    "now",
    [
        _php_row(custom_options='keep-me;push "route-gateway 198.51.100.254"'),
        _php_row(custom_options="keep-me", dns_server1="192.0.2.99"),
        _php_row(custom_options="keep-me", push_reset="yes"),
    ],
)
def test_php_writes_nothing_when_a_new_field_changed_after_the_plan(
    tmp_path: Path, now: dict[str, Any]
) -> None:
    xml = _config(csc=_csc_x("old", "198.51.100.5/24", custom="keep-me"))
    plan = _plan_for(xml, [_entry("old", custom_options=['push "flush-dns"'])])
    config = _php_csc_config([now])
    printed, out = _run_php(tmp_path, config, build_csc_sync_playback(plan, 1))
    assert printed == "MEHO_CSC_CHANGED=old@1\n"
    assert out["config"] == config and out["calls"] == []


@pytest.mark.parametrize("raw_reset", ["", "0"])
def test_empty_or_zero_push_reset_counts_as_off_and_updates_to_yes(raw_reset: str) -> None:
    csc = (
        f"<openvpn-csc><common_name>old</common_name><server_list>1</server_list>"
        f"<tunnel_network>198.51.100.5/24</tunnel_network>"
        f"<push_reset>{raw_reset}</push_reset></openvpn-csc>"
    )
    (row,) = _plan_for(_config(csc=csc), [_entry("old", push_reset=True)])
    assert row["action"] == "update"
    assert row["_set"]["push_reset"] is True
    assert row["_expect"]["push_reset"] is False


@_needs_php
@pytest.mark.parametrize("raw_reset", ["", "0"])
def test_php_updates_empty_or_zero_push_reset_to_yes(tmp_path: Path, raw_reset: str) -> None:
    csc = (
        f"<openvpn-csc><common_name>old</common_name><server_list>1</server_list>"
        f"<tunnel_network>198.51.100.5/24</tunnel_network>"
        f"<push_reset>{raw_reset}</push_reset></openvpn-csc>"
    )
    plan = _plan_for(_config(csc=csc), [_entry("old", push_reset=True)])
    before = _php_csc_config([_php_row(push_reset=raw_reset, custom_options="")])
    printed, out = _run_php(tmp_path, before, build_csc_sync_playback(plan, 1))
    assert printed == ""
    (entry,) = out["config"]["openvpn"]["openvpn-csc"]
    assert entry["push_reset"] == "yes"


@_needs_php
def test_php_stops_when_push_reset_changes_from_zero_to_space_padded_zero(tmp_path: Path) -> None:
    csc = (
        "<openvpn-csc><common_name>old</common_name><server_list>1</server_list>"
        "<tunnel_network>198.51.100.5/24</tunnel_network>"
        "<push_reset>0</push_reset></openvpn-csc>"
    )
    plan = _plan_for(_config(csc=csc), [_entry("old", push_reset=True)])
    before = _php_csc_config([_php_row(push_reset="0 ", custom_options="")])
    printed, out = _run_php(tmp_path, before, build_csc_sync_playback(plan, 1))
    assert printed == "MEHO_CSC_CHANGED=old@1\n"
    assert out["config"] == before and out["calls"] == []


@pytest.mark.parametrize("raw_reset", ["0 ", " ", "yes"])
def test_space_padded_zero_or_space_push_reset_counts_as_on_matching_php(raw_reset: str) -> None:
    csc = (
        f"<openvpn-csc><common_name>old</common_name><server_list>1</server_list>"
        f"<tunnel_network>198.51.100.5/24</tunnel_network>"
        f"<push_reset>{raw_reset}</push_reset></openvpn-csc>"
    )
    (row,) = _plan_for(_config(csc=csc), [_entry("old", push_reset=True)])
    assert row["action"] == "unchanged"
    assert row["push_reset"] is True


def test_conflict_and_preview_hide_raw_firewall_options_and_unchecked_dns() -> None:
    opt_marker = "test-opt-marker-991"
    dns_marker = "test-dns-marker-882"
    csc_opt = _csc_x(
        "guest-1",
        "198.51.100.5/24",
        custom=f'push "topology https://user:{opt_marker}@host.invalid"',
    )
    (opt_row,) = _plan_for(
        _config(csc=csc_opt), [_entry(custom_options=['push "topology subnet"'])]
    )
    assert opt_row["action"] == "refused"
    assert opt_row["reason"] == "option_conflict"
    assert opt_marker not in str(opt_row)

    csc_dns = _csc_x(
        "guest-1",
        "198.51.100.5/24",
        dns=[f"https://user:{dns_marker}@host.invalid", "10.10.0.53"],
    )
    (dns_conflict_row,) = _plan_for(_config(csc=csc_dns), [_entry(dns_servers=_DNS)])
    assert dns_conflict_row["action"] == "refused"
    assert dns_conflict_row["reason"] == "dns_conflict"
    assert dns_marker not in str(dns_conflict_row)

    (dns_keep_row,) = _plan_for(_config(csc=csc_dns), [_entry(push_reset=True)])
    assert dns_keep_row["action"] == "update"
    assert dns_keep_row["dns_servers"] == ["<redacted>", "10.10.0.53"]
    assert dns_marker not in str(dns_keep_row)


async def test_sync_fails_when_read_back_has_unexpected_conflicting_option() -> None:
    users = _users("guest-1")
    before = _config(users=users)
    after = _after_config(
        _csc_x(
            "guest-1",
            "198.51.100.9/24",
            custom='push "route-gateway 198.51.100.1";push "route-gateway 198.51.100.254"',
        ),
        users=users,
    )
    fake = _Fake([before, after])
    with pytest.raises(RuntimeError, match="verification failed"):
        await _sync(
            fake,
            [
                _entry(
                    tunnel_address="198.51.100.9",
                    custom_options=['push "route-gateway 198.51.100.1"'],
                )
            ],
        )


async def test_sync_fails_when_read_back_reorders_custom_options() -> None:
    users = _users("guest-1")
    before = _config(
        users=users,
        csc=_csc_x("guest-1", "198.51.100.9/24", custom="push-reset"),
    )
    after = _after_config(
        _csc_x("guest-1", "198.51.100.9/24", custom='push "register-dns";push-reset'),
        users=users,
    )
    fake = _Fake([before, after])
    with pytest.raises(RuntimeError, match="verification failed"):
        await _sync(
            fake,
            [
                _entry(
                    tunnel_address="198.51.100.9",
                    custom_options=['push "register-dns"'],
                )
            ],
        )
