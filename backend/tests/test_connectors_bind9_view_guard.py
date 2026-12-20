# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``bind9.config.apply_views`` refuses to remove a live view or ACL.

Each key of ``files`` replaces the whole file at that path. A caller who
passes only a generated views block as ``named.conf.local`` removes the
catch-all ``view "default"`` that lived outside it; ``named-checkconf``
and the reload still pass, and the server then refuses most clients.
The handler now reads the current config files first and refuses that
call with nothing written, unless ``allow_removal`` is true.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shlex
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import meho_backplane.connectors.bind9  # noqa: F401 -- registers connector at import
from meho_backplane.connectors.bind9 import Bind9Connector
from meho_backplane.connectors.bind9._atomic import (
    AtomicApplyResult,
    _build_pipeline_script,
    _compose_full_script,
)
from meho_backplane.connectors.bind9._view_guard import (
    ViewGuardReadError,
    ViewRemovalRefusedError,
    _build_read_script,
    view_and_acl_names,
)
from meho_backplane.connectors.bind9.ops_config import (
    BIND9_CONFIG_APPLY_VIEWS_PARAMETER_SCHEMA,
    bind9_config_apply_views,
)
from meho_backplane.connectors.schemas import FingerprintResult
from meho_backplane.settings import get_settings
from tests._ssh_vault_stub import stub_ssh_vault_secrets
from tests._time_limits import wallclock_limit

_VAULT_SECRETS: dict[str, dict[str, Any]] = {}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    with stub_ssh_vault_secrets(_VAULT_SECRETS):
        yield
    get_settings.cache_clear()


@dataclass
class _Target:
    name: str
    host: str
    port: int | None
    secret_ref: str


def _target(name: str) -> _Target:
    path = f"meho/testing/bind9/{name}"
    _VAULT_SECRETS[path] = {"username": "root", "password": "sudo-pw"}  # NOSONAR -- stub
    return _Target(name=name, host=f"{name}.test.invalid", port=22, secret_ref=path)


_TARGET = _target("dns-a")

# The live file of the report: one view per VPN user in a generated
# block, an ACL, and the catch-all view outside the block.
_LIVE_LOCAL = """\
// header kept by hand
acl "vpn-users" { 10.8.0.0/24; };
// BEGIN generated views
view "user-alice" {
    match-clients { 10.8.0.2; };
    zone "example.test" { type master; file "/etc/bind/zones/db.example.test"; };
};
// END generated views
view "default" {
    match-clients { any; };
    zone "example.test" { type master; file "/etc/bind/zones/db.example.test"; };
};
"""

_BLOCK_ONLY = """\
view "user-alice" {
    match-clients { 10.8.0.2; };
    zone "example.test" { type master; file "/etc/bind/zones/db.example.test"; };
};
"""

_ZONE = "$TTL 3600\n@ IN SOA ns. admin. 2 1 1 1 1\n@ IN NS ns.\n"


def _proc(stdout: str = "", exit_status: int = 0) -> Any:
    proc = MagicMock()
    proc.stdout = stdout
    proc.stderr = ""
    proc.exit_status = exit_status
    return proc


def _answer(*contents: str | None) -> Any:
    """The read script's answer: ``-`` for a missing file, else ``+<base64>``."""
    lines = [
        "-" if c is None else "+" + base64.b64encode(c.encode()).decode("ascii") for c in contents
    ]
    return _proc("".join(f"{line}\n" for line in lines))


async def _echo_realpath(
    self: Bind9Connector, target: Any, cmd: str, *, operator: Any = None, timeout: float = 30.0
) -> Any:
    words = shlex.split(cmd)
    return _proc("".join(f"{p}\n" for p in words[words.index("--") + 1 :]))


def _fingerprint() -> FingerprintResult:
    return FingerprintResult(
        vendor="isc",
        product="bind9",
        version="9.18.24",
        build="BIND 9.18.24-Debian",
        reachable=True,
        probed_at=datetime.now(UTC),
        probe_method="ssh: named -v",
        extras={"os": "debian 12", "named_conf_path": "/etc/bind/named.conf"},
    )


async def _apply(
    params: dict[str, Any], read_answer: Any, target: Any = _TARGET
) -> tuple[AsyncMock, AsyncMock, Any]:
    """Run the handler; return (sudo bash mock, atomic_apply mock, result or error)."""
    connector = Bind9Connector()
    bash = AsyncMock(return_value=read_answer)
    atomic = AsyncMock(
        return_value=AtomicApplyResult(
            state_before="", state_after="", audit_slice_path="/etc/bind/named.conf.local"
        )
    )
    outcome: Any
    with (
        patch.object(connector, "fingerprint", AsyncMock(return_value=_fingerprint())),
        patch.object(Bind9Connector, "_run_command", _echo_realpath),
        patch.object(connector, "_remote_bash_with_sudo", bash),
        patch("meho_backplane.connectors.bind9.ops_config.atomic_apply", atomic),
    ):
        try:
            outcome = await bind9_config_apply_views(connector, target, params)
        except Exception as exc:
            outcome = exc
    return bash, atomic, outcome


# ---------------------------------------------------------------------------
# view_and_acl_names (pure)
# ---------------------------------------------------------------------------


class TestNames:
    def test_the_report_file(self) -> None:
        assert view_and_acl_names(_LIVE_LOCAL) == {
            'acl "vpn-users"',
            'view "user-alice"',
            'view "default"',
        }

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("view internal { };", {'view "internal"'}),
            ('view "ext" IN {\n};', {'view "ext"'}),
            ("acl trusted{ 10.0.0.1; };", {'acl "trusted"'}),
            ('view\n"spaced"\n{ };', {'view "spaced"'}),
            ('VIEW "upper" { };', {'view "upper"'}),
            ('ACL "upper-acl" { any; };', {'acl "upper-acl"'}),
            ('View"nospace" { };', {'view "nospace"'}),
            ('acl"tight-acl"{ any; };', {'acl "tight-acl"'}),
        ],
    )
    def test_quoted_bare_and_class_forms(self, text: str, expected: set[str]) -> None:
        assert view_and_acl_names(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "   \n",
            '// view "old" { };\n',
            '# view "old" { };\n',
            '/* view "old" {\n }; */\n',
            'zone "z" { in-view "a"; };',
            "zone view IN { type master; };",
            'options { directory "/var/cache/bind // view x {"; };',
            'options { view "nested" { }; };',
            "masters view-list { 192.0.2.1; };",
            'view "unclosed"',
        ],
    )
    def test_comments_strings_and_other_words_are_not_blocks(self, text: str) -> None:
        assert view_and_acl_names(text) == set()

    @pytest.mark.parametrize(
        "bad_live",
        [
            '/* unclosed comment\nview "default" { };',
            'view "unclosed string\nview "default" { };',
            'options { view "default" { };',
            '}; view "default" { };',
            'view "default"',
            'acl "vpn-users"',
        ],
    )
    def test_strict_mode_fails_closed_on_malformed_live_config(self, bad_live: str) -> None:
        with pytest.raises(ViewGuardReadError, match="nothing was written"):
            view_and_acl_names(bad_live, strict=True)

    @pytest.mark.parametrize(
        "payload",
        ["/* " * 30_000, '\\"' * 30_000, '"' + "a" * 30_000],
        ids=["unclosed-block-comments", "escaped-quotes", "unclosed-string"],
    )
    def test_scanner_runs_in_linear_time_on_adversarial_inputs(self, payload: str) -> None:
        started = time.monotonic()
        view_and_acl_names(payload)
        assert (time.monotonic() - started) < wallclock_limit(1.0)


def test_read_script_confines_realpath_under_bind_root_and_checks_regular_file() -> None:
    script = _build_read_script(["/etc/bind/named.conf.local"], bind_root="/etc/bind")
    assert "REAL_ROOT=$(realpath -e -- /etc/bind)" in script
    assert 'REAL_P=$(realpath -m -- "$p")' in script
    assert '"$REAL_ROOT"/*)' in script
    assert '[ -f "$p" ] || exit 7' in script


# ---------------------------------------------------------------------------
# The handler
# ---------------------------------------------------------------------------


class TestApplyViewsGuard:
    async def test_the_reported_call_is_refused_and_nothing_is_written(self) -> None:
        bash, atomic, outcome = await _apply(
            {"files": {"named.conf.local": _BLOCK_ONLY, "db.example.test": _ZONE}},
            _answer(_LIVE_LOCAL),
        )
        assert isinstance(outcome, ViewRemovalRefusedError)
        message = str(outcome)
        assert 'view "default" in /etc/bind/named.conf.local' in message
        assert 'acl "vpn-users" in /etc/bind/named.conf.local' in message
        assert "user-alice" not in message
        assert "allow_removal" in message
        assert atomic.await_count == 0
        # One read, as root, of the config file only -- the zone file is not read.
        assert bash.await_count == 1
        script = bash.await_args.args[1]
        assert "/etc/bind/named.conf.local" in script
        assert "db.example.test" not in script
        assert "flock -s" in script

    async def test_allow_removal_true_writes_without_the_read(self) -> None:
        bash, atomic, outcome = await _apply(
            {"files": {"named.conf.local": _BLOCK_ONLY}, "allow_removal": True},
            _answer(_LIVE_LOCAL),
        )
        assert not isinstance(outcome, Exception)
        assert bash.await_count == 0
        assert atomic.await_count == 1

    @pytest.mark.parametrize("value", [False, "true", 1, None])
    async def test_allow_removal_other_than_true_keeps_the_check(self, value: Any) -> None:
        _, atomic, outcome = await _apply(
            {"files": {"named.conf.local": _BLOCK_ONLY}, "allow_removal": value},
            _answer(_LIVE_LOCAL),
        )
        assert isinstance(outcome, ViewRemovalRefusedError)
        assert atomic.await_count == 0

    async def test_adding_a_view_writes(self) -> None:
        new = _LIVE_LOCAL + 'view "user-bob" { match-clients { 10.8.0.3; }; };\n'
        _, atomic, outcome = await _apply(
            {"files": {"named.conf.local": new}}, _answer(_LIVE_LOCAL)
        )
        assert not isinstance(outcome, Exception)
        assert atomic.await_count == 1

    async def test_a_new_file_writes(self) -> None:
        _, atomic, outcome = await _apply({"files": {"views/new.conf": _BLOCK_ONLY}}, _answer(None))
        assert not isinstance(outcome, Exception)
        assert atomic.await_count == 1

    async def test_an_empty_live_file_writes(self) -> None:
        _, atomic, outcome = await _apply({"files": {"named.conf.local": _BLOCK_ONLY}}, _answer(""))
        assert not isinstance(outcome, Exception)
        assert atomic.await_count == 1

    async def test_a_view_moved_between_staged_files_is_not_a_removal(self) -> None:
        default_view = 'view "default" { match-clients { any; }; };\n'
        _, atomic, outcome = await _apply(
            {
                "files": {
                    "named.conf.local": 'include "/etc/bind/views.conf";\n',
                    "views.conf": _BLOCK_ONLY + default_view + 'acl "vpn-users" { any; };\n',
                }
            },
            # Sorted paths: /etc/bind/named.conf.local, /etc/bind/views.conf.
            _answer(_LIVE_LOCAL, None),
        )
        assert not isinstance(outcome, Exception)
        assert atomic.await_count == 1

    async def test_a_view_moved_to_an_unincluded_staged_file_is_refused(self) -> None:
        default_view = 'view "default" { match-clients { any; }; };\n'
        _, atomic, outcome = await _apply(
            {
                "files": {
                    "named.conf.local": _BLOCK_ONLY,
                    "unused.conf": default_view + 'acl "vpn-users" { any; };\n',
                }
            },
            # Sorted paths: /etc/bind/named.conf.local, /etc/bind/unused.conf.
            _answer(_LIVE_LOCAL, None),
        )
        assert isinstance(outcome, ViewRemovalRefusedError)
        assert 'view "default" in /etc/bind/named.conf.local' in str(outcome)
        assert atomic.await_count == 0

    async def test_observed_file_hashes_are_passed_to_atomic_apply(self) -> None:
        default_view = 'view "default" { match-clients { any; }; };\n'
        _, atomic, outcome = await _apply(
            {
                "files": {
                    "named.conf.local": 'include "views.conf";\n',
                    "views.conf": _BLOCK_ONLY + default_view + 'acl "vpn-users" { any; };\n',
                }
            },
            _answer(_LIVE_LOCAL, None),
        )
        assert not isinstance(outcome, Exception)
        assert atomic.await_count == 1
        expected_map = atomic.await_args.kwargs["expected_sha256_by_path"]
        assert expected_map == {
            "/etc/bind/named.conf.local": hashlib.sha256(_LIVE_LOCAL.encode()).hexdigest(),
            "/etc/bind/views.conf": "missing",
        }

    async def test_unbalanced_live_config_refuses_write_fail_closed(self) -> None:
        _, atomic, outcome = await _apply(
            {"files": {"named.conf.local": _BLOCK_ONLY}},
            _answer('options { view "default" { };\n'),
        )
        assert isinstance(outcome, ViewGuardReadError)
        assert atomic.await_count == 0

    async def test_a_view_moved_to_an_unstaged_file_is_refused(self) -> None:
        _, atomic, outcome = await _apply(
            {"files": {"named.conf.local": _BLOCK_ONLY}}, _answer(_LIVE_LOCAL)
        )
        assert isinstance(outcome, ViewRemovalRefusedError)
        assert atomic.await_count == 0

    async def test_only_zone_files_need_no_read(self) -> None:
        bash, atomic, outcome = await _apply({"files": {"db.example.test": _ZONE}}, _answer())
        assert not isinstance(outcome, Exception)
        assert bash.await_count == 0
        assert atomic.await_count == 1

    @pytest.mark.parametrize(
        "answer",
        [
            _proc("", exit_status=1),
            # The lock step's refusal: exit 8 and no file lines.
            _proc("===FAILED_STEP===lock\n", exit_status=8),
            # Too few lines for the two config files.
            _answer(_LIVE_LOCAL),
            # Not base64.
            _proc("+not*base64\n+\n"),
            # Not UTF-8.
            _proc("+" + base64.b64encode(b"\xff\xfe").decode() + "\n+\n"),
            _proc(None),  # type: ignore[arg-type]
        ],
    )
    async def test_a_failed_read_refuses_the_write(self, answer: Any) -> None:
        _, atomic, outcome = await _apply(
            {"files": {"named.conf.local": _LIVE_LOCAL, "views.conf": "// v\n"}}, answer
        )
        assert isinstance(outcome, ViewGuardReadError)
        assert "nothing was written" in str(outcome)
        assert atomic.await_count == 0

    async def test_the_refusal_names_blocks_but_shows_no_file_text(self) -> None:
        made_up = base64.b64encode(os.urandom(18)).decode("ascii")
        live = f'key "k" {{ algorithm hmac-sha256; secret "{made_up}"; }};\n' + _LIVE_LOCAL
        _, _, outcome = await _apply({"files": {"named.conf.local": _BLOCK_ONLY}}, _answer(live))
        assert isinstance(outcome, ViewRemovalRefusedError)
        assert made_up not in str(outcome)
        assert "match-clients" not in str(outcome)

    async def test_unclosed_live_config_refuses_write_fail_closed(self) -> None:
        _, atomic, outcome = await _apply(
            {"files": {"named.conf.local": _BLOCK_ONLY}},
            _answer('/* unclosed\nview "default" { };\n'),
        )
        assert isinstance(outcome, ViewGuardReadError)
        assert atomic.await_count == 0

    async def test_the_read_goes_to_the_called_target_only(self) -> None:
        other = _target("dns-b")
        bash, _, outcome = await _apply(
            {"files": {"named.conf.local": _BLOCK_ONLY}}, _answer(_LIVE_LOCAL), target=other
        )
        assert isinstance(outcome, ViewRemovalRefusedError)
        assert [c.args[0] for c in bash.await_args_list] == [other]


def test_schema_offers_allow_removal_as_a_boolean() -> None:
    prop = BIND9_CONFIG_APPLY_VIEWS_PARAMETER_SCHEMA["properties"]["allow_removal"]
    assert prop["type"] == "boolean"
    assert "allow_removal" not in BIND9_CONFIG_APPLY_VIEWS_PARAMETER_SCHEMA["required"]
    assert (
        "whole" in BIND9_CONFIG_APPLY_VIEWS_PARAMETER_SCHEMA["properties"]["files"]["description"]
    )


def test_atomic_apply_script_checks_expected_sha256_by_path_map() -> None:
    digest = hashlib.sha256(_LIVE_LOCAL.encode()).hexdigest()
    pipeline = _build_pipeline_script(
        snapshot_path="/tmp/snap.tar.gz",
        audit_slice_path="/etc/bind/named.conf.local",
        zone_name="",
        bind_root="/etc/bind",
        check_real_paths=True,
    )
    script = _compose_full_script(
        staged_bytes=None,
        staged_tar_bytes=b"tar",
        validate_command="named-checkconf -p > /dev/null",
        verify_command="named-checkconf > /dev/null",
        pipeline_script=pipeline,
        expected_sha256_by_path={
            "/etc/bind/named.conf.local": digest,
            "/etc/bind/views.conf": "missing",
        },
    )
    assert "BIND9_EXPECTED_SHA256_MAP=" in script
    assert f"{digest} /etc/bind/named.conf.local" in script
    assert "missing /etc/bind/views.conf" in script
    assert "a guarded config file changed after it was read; nothing was written" in script
    with pytest.raises(ValueError, match="expected_sha256_by_path"):
        _compose_full_script(
            staged_bytes=None,
            staged_tar_bytes=b"tar",
            validate_command="true",
            verify_command="true",
            pipeline_script=pipeline,
            expected_sha256_by_path={"/etc/bind/named.conf.local": "not-a-hex-digest"},
        )
