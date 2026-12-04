# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the bind9 atomic-apply primitive (G3.4-T3 #589).

Coverage matrix (per Task #589 acceptance criteria):

* The :func:`atomic_apply` primitive's success path emits
  ``state_before`` + ``state_after`` from the sentinel-delimited
  pipeline output and removes the snapshot.
* Every rollback branch (`checkconf`, `reload`, `verify`,
  `snapshot`-fallback for an unparseable pipeline output) raises
  :class:`AtomicApplyError` with the right ``step`` and ``detail``.
* The primitive routes its remote exec through
  :meth:`Bind9Connector._remote_bash_with_sudo` exclusively -- there
  is no second sudo path.
* The script the primitive builds carries ``shlex.quote``-wrapped
  paths so an operator-typed audit-slice / zone name cannot break
  out of the staged context.
* Resolution helpers and the write handlers' record-add /
  record-remove + ``--zone`` omitted + invalid-params rejection
  branches.

Tests use the asyncssh mock seam:
:meth:`Bind9Connector._remote_bash_with_sudo` is patched with an
:class:`AsyncMock` whose return value is a stubbed
:class:`asyncssh.SSHCompletedProcess` carrying the pipeline output
each test scenario needs. The handler-level tests additionally patch
:meth:`Bind9Connector._run_command` for the pre-atomic ``cat`` /
``named-checkconf -p`` calls.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import dns.rdata
import dns.rdatatype
import dns.zone
import pytest

import meho_backplane.connectors.bind9  # noqa: F401 -- registers connector at import
import meho_backplane.connectors.bind9.ops_record as ops_record_module
from meho_backplane.connectors.bind9 import BIND9_OPS, Bind9Connector
from meho_backplane.connectors.bind9._atomic import (
    AtomicApplyError,
    AtomicApplyResult,
    _build_pipeline_script,
    _parse_pipeline_output,
    atomic_apply,
)
from meho_backplane.connectors.bind9.ops_record import (
    RemoteCommandError,
    ZoneEditRefusedError,
    ZoneResolutionError,
    _add_record_to_zonefile,
    _bump_soa_serial,
    _dig_add_verify,
    _dig_remove_verify,
    _dig_value_absent_verify,
    _remove_record_from_zonefile,
    _soa_serial_from_text,
    _zonestatus_serial_verify,
    bind9_record_add,
    bind9_record_remove,
    resolve_zone_for_fqdn,
    resolve_zone_target,
)
from meho_backplane.operations._errors import result_connector_error
from meho_backplane.settings import get_settings
from tests._ssh_vault_stub import stub_ssh_vault_secrets

# ---------------------------------------------------------------------------
# Env fixture -- mirrors test_connectors_bind9.py
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Stub target + completed-process helper
#
# ``secret_ref`` is a Vault KV-v2 path STRING (#2155). The record-write
# handlers resolve the sudo password through
# ``SshConnector._resolve_secret``, which the autouse ``_vault_secrets``
# fixture routes through the in-memory registry below.
# ---------------------------------------------------------------------------

_VAULT_SECRETS: dict[str, dict[str, Any]] = {}


@pytest.fixture(autouse=True)
def _vault_secrets() -> Iterator[None]:
    with stub_ssh_vault_secrets(_VAULT_SECRETS):
        yield


@dataclass
class _StubTarget:
    name: str
    host: str
    port: int | None
    # A Vault KV-v2 path STRING (#2155) — resolved through the stubbed
    # ``_resolve_secret`` seam against the module registry.
    secret_ref: str


def _target_with_secret(name: str, secret: dict[str, Any], *, host: str, port: int | None) -> Any:
    secret_path = f"meho/testing/bind9/{name}"
    _VAULT_SECRETS[secret_path] = secret
    return _StubTarget(name=name, host=host, port=port, secret_ref=secret_path)


_TARGET = _target_with_secret(
    "bind9-atomic",
    {"username": "root", "password": "test-sudo-pwd"},  # NOSONAR -- unit-test stub
    host="bind9.test.invalid",
    port=22,
)


def _completed_process(stdout: str = "", stderr: str = "", exit_status: int = 0) -> Any:
    proc = MagicMock()
    proc.stdout = stdout
    proc.stderr = stderr
    proc.exit_status = exit_status
    return proc


# Canonical zonefile fixture -- reused across handler-level tests.
_SAMPLE_ZONEFILE = """$TTL 3600
@ IN SOA ns1.example.test. admin.example.test. (
    2026051801 3600 600 604800 86400 )
@   IN NS ns1.example.test.
ns1 IN A 198.51.100.1
www IN A 198.51.100.2
mail IN A 198.51.100.3
mail IN AAAA 2001:db8::1
"""


_CHECKCONF_OUTPUT = (
    'zone "example.test" {\n\ttype master;\n\tfile "/etc/bind/db.example.test";\n};\n'
)


# Split-horizon `named-checkconf -p`: the same zone declared once per
# view (#2897). Parses to two `example.test` rows attributed internal /
# external.
_MULTIVIEW_CHECKCONF_OUTPUT = (
    'view "internal" {\n'
    "\tmatch-clients { 10.0.0.0/8; localhost; };\n"
    '\tzone "example.test" {\n'
    "\t\ttype master;\n"
    '\t\tfile "/etc/bind/internal/db.example.test";\n'
    "\t};\n"
    "};\n"
    'view "external" {\n'
    "\tmatch-clients { any; };\n"
    '\tzone "example.test" {\n'
    "\t\ttype master;\n"
    '\t\tfile "/etc/bind/external/db.example.test";\n'
    "\t};\n"
    "};\n"
)

# Parsed-row shapes for the pure `resolve_zone_target` tests -- the
# `{name, file, type, view}` shape T2's `parse_named_checkconf_zones`
# emits.
_MULTIVIEW_ROWS: list[dict[str, Any]] = [
    {
        "name": "example.test",
        "file": "/etc/bind/internal/db.example.test",
        "type": "master",
        "view": "internal",
    },
    {
        "name": "example.test",
        "file": "/etc/bind/external/db.example.test",
        "type": "master",
        "view": "external",
    },
]
_SINGLE_EXPLICIT_VIEW_ROWS: list[dict[str, Any]] = [
    {
        "name": "example.test",
        "file": "/etc/bind/db.example.test",
        "type": "master",
        "view": "default",
    },
]
_NO_VIEW_ROWS: list[dict[str, Any]] = [
    {"name": "example.test", "file": "/etc/bind/db.example.test", "type": "master", "view": None},
]


# ---------------------------------------------------------------------------
# resolve_zone_for_fqdn (pure)
# ---------------------------------------------------------------------------


class TestResolveZoneForFqdn:
    """Pure-function tests for the longest-suffix matcher."""

    def test_longest_suffix_match(self) -> None:
        assert resolve_zone_for_fqdn(["example.test", "test"], "api.example.test") == "example.test"

    def test_trailing_dot_normalised(self) -> None:
        assert resolve_zone_for_fqdn(["example.test."], "api.example.test.") == "example.test"

    def test_label_boundary_respected(self) -> None:
        """``ple.test`` does NOT match ``api.example.test`` -- labels are atomic."""
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_for_fqdn(["ple.test"], "api.example.test")
        assert exc_info.value.reason == "unresolvable"

    def test_root_zone_excluded(self) -> None:
        """Root zone ``.`` doesn't match every FQDN; only real zones do."""
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_for_fqdn(["."], "anything.example.com")
        assert exc_info.value.reason == "unresolvable"

    def test_unresolvable_raises(self) -> None:
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_for_fqdn(["example.test"], "other.example.com")
        assert exc_info.value.reason == "unresolvable"
        assert exc_info.value.fqdn == "other.example.com"

    def test_ambiguous_raises_with_candidates(self) -> None:
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_for_fqdn(["example.test", "example.test."], "api.example.test")
        assert exc_info.value.reason == "ambiguous"
        assert sorted(exc_info.value.candidates) == ["example.test", "example.test"]

    def test_mixed_case_fqdn_matches_lowercase_zone(self) -> None:
        """DNS names are case-insensitive (RFC 1035 §2.3.3).

        Operator input through the API surface arrives in whatever
        case the human typed (``API.EXAMPLE.TEST``); the running daemon
        treats it as equivalent to ``api.example.test``. The resolver
        must do the same -- a case-sensitive comparison would reject
        legitimate input as unresolvable.
        """
        assert resolve_zone_for_fqdn(["example.test"], "API.EXAMPLE.test") == "example.test"
        assert resolve_zone_for_fqdn(["EXAMPLE.TEST"], "api.example.test") == "example.test"
        # Mixed case on both sides.
        assert resolve_zone_for_fqdn(["ExAmPlE.TeSt"], "Api.ExAmPlE.tEsT") == "example.test"


# ---------------------------------------------------------------------------
# resolve_zone_target (pure) -- split-horizon / multi-view resolution (#2897)
# ---------------------------------------------------------------------------


class TestResolveZoneTarget:
    """Pure-function tests for the view-aware write-target resolver."""

    def test_no_view_deployment_resolves_with_null_view(self) -> None:
        zone, path, view = resolve_zone_target(
            _NO_VIEW_ROWS, fqdn="api.example.test", explicit_zone=None, explicit_view=None
        )
        assert (zone, path, view) == ("example.test", "/etc/bind/db.example.test", None)

    def test_single_view_resolves_and_returns_view(self) -> None:
        zone, path, view = resolve_zone_target(
            _SINGLE_EXPLICIT_VIEW_ROWS,
            fqdn="api.example.test",
            explicit_zone=None,
            explicit_view=None,
        )
        assert (zone, path, view) == ("example.test", "/etc/bind/db.example.test", "default")

    def test_multi_view_without_view_raises_ambiguous_view(self) -> None:
        """The #2897 first failure: same zone in two views, no view given."""
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_target(
                _MULTIVIEW_ROWS, fqdn="api.example.test", explicit_zone=None, explicit_view=None
            )
        assert exc_info.value.reason == "ambiguous_view"
        assert exc_info.value.candidates == ["external", "internal"]
        # The rendered message is actionable, not the bare reason code.
        assert "pass ``view``" in str(exc_info.value)

    def test_multi_view_with_view_selects_that_views_file(self) -> None:
        zone, path, view = resolve_zone_target(
            _MULTIVIEW_ROWS,
            fqdn="api.example.test",
            explicit_zone=None,
            explicit_view="internal",
        )
        assert (zone, path, view) == (
            "example.test",
            "/etc/bind/internal/db.example.test",
            "internal",
        )

    def test_explicit_zone_multi_view_without_view_raises_ambiguous_view(self) -> None:
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_target(
                _MULTIVIEW_ROWS,
                fqdn="api.example.test",
                explicit_zone="example.test",
                explicit_view=None,
            )
        assert exc_info.value.reason == "ambiguous_view"

    def test_view_not_declared_raises_view_not_found(self) -> None:
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_target(
                _MULTIVIEW_ROWS,
                fqdn="api.example.test",
                explicit_zone=None,
                explicit_view="dmz",
            )
        assert exc_info.value.reason == "view_not_found"
        assert exc_info.value.candidates == ["external", "internal"]

    def test_unresolvable_when_no_zone_suffixes_fqdn(self) -> None:
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_target(
                _NO_VIEW_ROWS,
                fqdn="host.other.example",
                explicit_zone=None,
                explicit_view=None,
            )
        assert exc_info.value.reason == "unresolvable"

    def test_zone_without_file_is_unresolvable(self) -> None:
        """A hint / forward zone (no ``file``) is not a writable target."""
        rows = [{"name": "example.test", "file": None, "type": "forward", "view": None}]
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_target(
                rows, fqdn="api.example.test", explicit_zone=None, explicit_view=None
            )
        assert exc_info.value.reason == "unresolvable"

    def test_unserved_explicit_zone_walks_to_configured_parent(self) -> None:
        """#3304: an ``explicit_zone`` this server does not serve walks up.

        A record written flat into a configured parent's zonefile
        (``host.sub.example.test`` under ``example.test``, where ``sub.example.test`` is
        not itself a zone) must resolve to the configured ancestor rather than
        fail closed. Before the fix, honouring the unserved ``sub.example.test``
        verbatim raised ``unresolvable`` and the destructive-delete park was
        refused ``blast_radius_required`` for a computable delete.
        """
        zone, path, view = resolve_zone_target(
            _NO_VIEW_ROWS,
            fqdn="host.sub.example.test",
            explicit_zone="sub.example.test",
            explicit_view=None,
        )
        assert (zone, path, view) == ("example.test", "/etc/bind/db.example.test", None)

    def test_configured_subzone_wins_over_parent_longest_suffix(self) -> None:
        """#3304: a genuinely-configured subzone resolves to the subzone.

        When ``sub.example.test`` really is a served zone, the longest suffix
        wins over the parent -- whether the caller omits ``zone`` (walk) or
        names the subzone explicitly (served -> honoured verbatim).
        """
        rows = [
            {
                "name": "example.test",
                "file": "/etc/bind/db.example.test",
                "type": "master",
                "view": None,
            },
            {
                "name": "sub.example.test",
                "file": "/etc/bind/db.sub.example.test",
                "type": "master",
                "view": None,
            },
        ]
        expected = ("sub.example.test", "/etc/bind/db.sub.example.test", None)
        assert (
            resolve_zone_target(
                rows, fqdn="host.sub.example.test", explicit_zone=None, explicit_view=None
            )
            == expected
        )
        assert (
            resolve_zone_target(
                rows,
                fqdn="host.sub.example.test",
                explicit_zone="sub.example.test",
                explicit_view=None,
            )
            == expected
        )

    def test_unserved_explicit_zone_with_no_configured_ancestor_is_unresolvable(self) -> None:
        """#3304: the walk fails closed when no configured zone owns the FQDN.

        An unserved ``explicit_zone`` does not lower the bar -- if no
        configured zone is a suffix of the FQDN, resolution still raises
        ``unresolvable`` (the destructive-delete park stays refused
        ``blast_radius_required``).
        """
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_target(
                _NO_VIEW_ROWS,
                fqdn="host.other.example",
                explicit_zone="sub.other.example",
                explicit_view=None,
            )
        assert exc_info.value.reason == "unresolvable"

    def test_configured_but_file_less_explicit_zone_unchanged(self) -> None:
        """#3304 regression guard: a configured file-less explicit zone is

        still refused verbatim (not walked). The fix only changes the
        behaviour for zones this server does not serve *at all*; a configured
        forward / hint zone named explicitly keeps failing ``unresolvable``.
        """
        rows = [{"name": "example.test", "file": None, "type": "forward", "view": None}]
        with pytest.raises(ZoneResolutionError) as exc_info:
            resolve_zone_target(
                rows, fqdn="api.example.test", explicit_zone="example.test", explicit_view=None
            )
        assert exc_info.value.reason == "unresolvable"


# ---------------------------------------------------------------------------
# View-aware verify predicate builders (#2897)
# ---------------------------------------------------------------------------


class TestViewAwareVerifyBuilders:
    """The handler-built verify commands: view-precise vs record-level."""

    def test_soa_serial_round_trips_from_rendered_text(self) -> None:
        # _SAMPLE_ZONEFILE carries SOA serial 2026051801; after an add it
        # bumps to 2026051802.
        assert _soa_serial_from_text(_SAMPLE_ZONEFILE, "example.test") == 2026051801
        bumped = _add_record_to_zonefile(
            _SAMPLE_ZONEFILE,
            zone_name="example.test",
            fqdn="api.example.test",
            ip="198.51.100.99",
            record_type="A",
        )
        assert _soa_serial_from_text(bumped, "example.test") == 2026051802

    def test_zonestatus_verify_names_view_and_asserts_serial(self) -> None:
        cmd = _zonestatus_serial_verify("example.test", "internal", 2026051802)
        # Names the view explicitly (class token before the view).
        assert "rndc zonestatus example.test IN internal" in cmd
        # Anchored serial match avoids a substring false-positive; the
        # optional leading whitespace tolerates any rndc indentation.
        assert "^[[:space:]]*serial: 2026051802[[:space:]]*$" in cmd
        # Echoes diagnostics on failure (fixes the #2897 empty detail).
        assert "last rndc zonestatus" in cmd

    def test_zonestatus_verify_quotes_metacharacters(self) -> None:
        cmd = _zonestatus_serial_verify("example.test", "in;rm -rf", 1)
        # The view is shlex-quoted so a metachar cannot break out.
        assert "'in;rm -rf'" in cmd
        assert "; rm -rf" not in cmd.replace("'in;rm -rf'", "")

    def test_dig_add_verify_is_record_level_with_diagnostics(self) -> None:
        cmd = _dig_add_verify("api.example.test", "198.51.100.99", "A")
        assert "dig @localhost -q api.example.test A +short" in cmd
        assert "grep -qxF 198.51.100.99" in cmd
        assert "expected A" in cmd  # failure diagnostic

    def test_dig_remove_verify_asserts_both_families_absent(self) -> None:
        cmd = _dig_remove_verify("api.example.test")
        assert "dig @localhost -q api.example.test A +short" in cmd
        assert "dig @localhost -q api.example.test AAAA +short" in cmd
        assert '[ -z "$A" ] && [ -z "$AAAA" ]' in cmd
        assert "still resolves after remove" in cmd  # failure diagnostic

    @pytest.mark.parametrize(
        "cmd",
        [
            _dig_add_verify("api.example.test", "192.0.2.99", "A"),
            _dig_remove_verify("api.example.test"),
            _dig_value_absent_verify("api.example.test", "A", "192.0.2.99"),
            _zonestatus_serial_verify("example.test", "internal", 2026051802),
        ],
        ids=["add", "remove", "value-absent", "zonestatus"],
    )
    def test_verify_predicates_poll_before_failing(self, cmd: str) -> None:
        # ``rndc reload`` is asynchronous, so every predicate retries for
        # a bounded time instead of trusting the first answer (#4205).
        assert cmd.startswith("for _ in 1 2 3 ")
        assert "sleep 0.3; done; " in cmd
        assert cmd.endswith("exit 1")

    @pytest.mark.parametrize(
        "cmd",
        [
            _dig_add_verify("api.example.test", "192.0.2.99", "A"),
            _dig_remove_verify("api.example.test"),
            _dig_value_absent_verify("api.example.test", "A", "192.0.2.99"),
        ],
        ids=["add", "remove", "value-absent"],
    )
    def test_dig_polls_bound_each_call(self, cmd: str) -> None:
        # One dig call must stay well under the 90 s atomic-apply budget
        # even when named stops answering, so the poll ends in rollback.
        assert cmd.count("dig @localhost") == cmd.count("+short +timeout=1 +tries=1")

    @pytest.mark.parametrize(
        ("cmd", "status_checks"),
        [
            (_dig_remove_verify("api.example.test"), ['[ "$A_RC" -eq 0 ]', '[ "$AAAA_RC" -eq 0 ]']),
            (
                _dig_value_absent_verify("api.example.test", "A", "192.0.2.99"),
                ['[ "$ANSWER_RC" -eq 0 ]'],
            ),
        ],
        ids=["remove", "value-absent"],
    )
    def test_absence_predicates_require_a_successful_lookup(
        self, cmd: str, status_checks: list[str]
    ) -> None:
        # A dig that got no reply prints error text without the value. That
        # must not pass as "the record is gone"; only a dig that exited 0
        # may prove absence.
        for check in status_checks:
            assert check in cmd
        assert "|| true" not in cmd


# A fake ``dig`` on PATH that replays canned answers one call at a time.
# ``<empty>`` stands for an empty answer (what ``+short`` prints for a
# name with no records). ``<no-reply>`` stands for a server that does not
# answer: real dig then prints its error text and exits 9. The last
# answer repeats once the list runs out, so a "never appears" scenario
# is one line long.
_FAKE_DIG = """\
#!/bin/sh
n=$(cat "$FAKE_DIG_COUNTER" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$FAKE_DIG_COUNTER"
line=$(sed -n "${n}p" "$FAKE_DIG_ANSWERS")
[ -n "$line" ] || line=$(tail -n 1 "$FAKE_DIG_ANSWERS")
if [ "$line" = "<no-reply>" ]; then
  printf ';; communications error to 127.0.0.1#53: timed out\n;; no servers could be reached\n'
  exit 9
fi
[ "$line" = "<empty>" ] || printf '%s\n' "$line"
"""


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash to run the predicate")
class TestVerifyPredicatesUnderBash:
    """Run the rendered predicates for real, against a fake ``dig``.

    Mirrors the pipeline's ``set -e -u -o pipefail`` so the ``if ...
    exit 0`` shape is proven safe, not just asserted on the string.
    """

    @pytest.fixture(autouse=True)
    def _fast_poll(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ops_record_module, "_VERIFY_POLL_ATTEMPTS", 3)
        monkeypatch.setattr(ops_record_module, "_VERIFY_POLL_INTERVAL_SECONDS", "0.01")

    @staticmethod
    def _run(tmp_path: Any, cmd: str, answers: list[str]) -> tuple[int, str, int]:
        """Return ``(exit_code, output, dig_calls)`` for *cmd* under bash."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        dig = bin_dir / "dig"
        dig.write_text(_FAKE_DIG)
        dig.chmod(0o755)
        answers_file = tmp_path / "answers"
        answers_file.write_text("\n".join(answers) + "\n")
        counter = tmp_path / "counter"
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DIG_ANSWERS": str(answers_file),
            "FAKE_DIG_COUNTER": str(counter),
        }
        proc = subprocess.run(
            ["bash", "-e", "-u", "-o", "pipefail", "-c", cmd],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        calls = int(counter.read_text()) if counter.exists() else 0
        return proc.returncode, proc.stdout + proc.stderr, calls

    def test_add_passes_when_record_shows_up_late(self, tmp_path: Any) -> None:
        cmd = _dig_add_verify("api.example.test", "192.0.2.99", "A")
        code, _out, calls = self._run(tmp_path, cmd, ["<empty>", "<empty>", "192.0.2.99"])
        assert code == 0
        assert calls == 3

    def test_add_fails_with_last_answer_when_record_never_shows_up(self, tmp_path: Any) -> None:
        cmd = _dig_add_verify("api.example.test", "192.0.2.99", "A")
        code, out, calls = self._run(tmp_path, cmd, ["192.0.2.2"])
        assert code == 1
        assert calls == 3  # every attempt used before giving up
        assert "last dig +short returned:" in out
        assert "192.0.2.2" in out

    def test_remove_passes_once_both_families_are_gone(self, tmp_path: Any) -> None:
        cmd = _dig_remove_verify("api.example.test")
        # Each attempt asks A then AAAA: the first still sees the A record.
        code, _out, calls = self._run(tmp_path, cmd, ["192.0.2.2", "<empty>", "<empty>"])
        assert code == 0
        assert calls == 4

    def test_remove_fails_with_residual_answers(self, tmp_path: Any) -> None:
        cmd = _dig_remove_verify("api.example.test")
        code, out, _calls = self._run(tmp_path, cmd, ["192.0.2.2"])
        assert code == 1
        assert "(A exit 0: 192.0.2.2 AAAA exit 0: 192.0.2.2)" in out

    def test_remove_does_not_accept_a_lookup_without_reply(self, tmp_path: Any) -> None:
        # Both lookups fail every time: the empty-looking result must not
        # count as "gone". All attempts are used, then the check fails.
        cmd = _dig_remove_verify("api.example.test")
        code, out, calls = self._run(tmp_path, cmd, ["<no-reply>"])
        assert code == 1
        assert calls == 6  # 3 attempts x (A + AAAA)
        assert "or dig got no answer (A exit 9:" in out
        assert "no servers could be reached" in out

    def test_remove_passes_once_the_server_answers_again(self, tmp_path: Any) -> None:
        cmd = _dig_remove_verify("api.example.test")
        code, _out, calls = self._run(
            tmp_path, cmd, ["<no-reply>", "<no-reply>", "<empty>", "<empty>"]
        )
        assert code == 0
        assert calls == 4

    def test_value_absent_passes_once_value_is_gone_and_sibling_stays(self, tmp_path: Any) -> None:
        cmd = _dig_value_absent_verify("api.example.test", "A", "192.0.2.99")
        code, _out, calls = self._run(tmp_path, cmd, ["192.0.2.99", "192.0.2.2"])
        assert code == 0
        assert calls == 2

    def test_value_absent_fails_when_value_stays(self, tmp_path: Any) -> None:
        cmd = _dig_value_absent_verify("api.example.test", "A", "192.0.2.99")
        code, out, _calls = self._run(tmp_path, cmd, ["192.0.2.99"])
        assert code == 1
        assert "still resolves for api.example.test after delete" in out
        assert "last dig +short (exit 0) returned:" in out
        assert "192.0.2.99" in out

    def test_value_absent_does_not_accept_a_lookup_without_reply(self, tmp_path: Any) -> None:
        # The error text of a timed-out dig never contains the value. Before
        # the exit-status check this passed on the first attempt and skipped
        # the rollback; now every attempt is used and the check fails.
        cmd = _dig_value_absent_verify("api.example.test", "A", "192.0.2.99")
        code, out, calls = self._run(tmp_path, cmd, ["<no-reply>"])
        assert code == 1
        assert calls == 3
        assert "or dig got no answer; last dig +short (exit 9) returned:" in out
        assert "no servers could be reached" in out

    def test_value_absent_passes_once_the_server_answers_again(self, tmp_path: Any) -> None:
        cmd = _dig_value_absent_verify("api.example.test", "A", "192.0.2.99")
        code, _out, calls = self._run(tmp_path, cmd, ["<no-reply>", "192.0.2.2"])
        assert code == 0
        assert calls == 2


# ---------------------------------------------------------------------------
# Pure zonefile transforms
# ---------------------------------------------------------------------------


class TestZonefileTransform:
    """Pure dnspython round-trip tests for the add / remove helpers."""

    def test_add_a_record_appears_in_output(self) -> None:
        new = _add_record_to_zonefile(
            _SAMPLE_ZONEFILE,
            zone_name="example.test",
            fqdn="api.example.test",
            ip="198.51.100.99",
            record_type="A",
        )
        assert "api.example.test" in new
        assert "198.51.100.99" in new

    def test_add_a_record_bumps_soa_serial(self) -> None:
        new = _add_record_to_zonefile(
            _SAMPLE_ZONEFILE,
            zone_name="example.test",
            fqdn="api.example.test",
            ip="198.51.100.99",
            record_type="A",
        )
        # Original serial 2026051801 -> 2026051802 after bump.
        assert "2026051802" in new
        assert "2026051801" not in new

    def test_add_aaaa_record(self) -> None:
        new = _add_record_to_zonefile(
            _SAMPLE_ZONEFILE,
            zone_name="example.test",
            fqdn="api.example.test",
            ip="2001:db8::99",
            record_type="AAAA",
        )
        assert "2001:db8::99" in new

    def test_remove_clears_both_a_and_aaaa(self) -> None:
        new = _remove_record_from_zonefile(
            _SAMPLE_ZONEFILE,
            zone_name="example.test",
            fqdn="mail.example.test",
        )
        # ``mail`` had both A (198.51.100.3) and AAAA (2001:db8::1); both gone.
        assert "198.51.100.3" not in new
        assert "2001:db8::1" not in new
        # Other records survive.
        assert "198.51.100.2" in new  # www
        assert "198.51.100.1" in new  # ns1

    def test_remove_bumps_soa_even_if_noop(self) -> None:
        """A remove for a non-existent record still bumps SOA -- consistent observability."""
        new = _remove_record_from_zonefile(
            _SAMPLE_ZONEFILE,
            zone_name="example.test",
            fqdn="absent.example.test",
        )
        assert "2026051802" in new


# ---------------------------------------------------------------------------
# _build_pipeline_script + _parse_pipeline_output (pure)
# ---------------------------------------------------------------------------


class TestPipelineScript:
    """The bash pipeline interpolates paths via shlex.quote."""

    def test_paths_are_shell_quoted(self) -> None:
        # A semicolon-bearing audit slice path must not break out of
        # the snapshot assignment -- a future caller passing operator
        # data through this position needs the defence.
        script = _build_pipeline_script(
            snapshot_path="/tmp/snap;evil",  # NOSONAR -- explicitly hostile input
            audit_slice_path="/etc/bind/foo;evil",
            zone_name="example.test",
            bind_root="/etc/bind",
        )
        # shlex.quote wraps strings containing ``;`` in single quotes
        # so the assignment lands as a single argument; the dangerous
        # bytes never break the shell context.
        assert "'/tmp/snap;evil'" in script
        assert "'/etc/bind/foo;evil'" in script

    def test_script_uses_caller_supplied_validate_command(self) -> None:
        """Step 4 evaluates ``$BIND9_VALIDATE_CMD`` -- caller picks the validator.

        T4 (#590) made the validate command caller-supplied so the
        primitive serves both record writes (``named-checkzone
        <zone> <file>``) and config writes (``named-checkconf -p >
        /dev/null``). The template's step-4 line was previously
        hardcoded to ``named-checkzone``; now it routes through the
        env var. The default value is still ``named-checkzone "$ZONE_NAME"
        "$AUDIT_SLICE_PATH"`` (composed by :func:`atomic_apply` when
        the caller doesn't override it -- T3 record-write contract
        stays intact).
        """
        script = _build_pipeline_script(
            snapshot_path="/tmp/s",
            audit_slice_path="/etc/bind/f",
            zone_name="z",
            bind_root="/etc/bind",
        )
        # The step-4 evaluation must reference the validate env var.
        assert "BIND9_VALIDATE_CMD" in script
        # The executable step-4 line is ``if ! CHECKZONE_OUT=$(eval
        # "$BIND9_VALIDATE_CMD"...`` -- pin that exact shape so a
        # refactor cannot accidentally re-hardcode the validator.
        assert 'eval "$BIND9_VALIDATE_CMD"' in script
        # No hardcoded ``named-checkzone "$ZONE_NAME"...`` executable
        # invocation (only docstring / comment mentions remain after
        # T4 made the validate command caller-supplied). The exact
        # pre-T4 invocation line is gone.
        assert 'named-checkzone "$ZONE_NAME" "$AUDIT_SLICE_PATH" 2>&1' not in script

    def test_script_calls_rndc_reload(self) -> None:
        script = _build_pipeline_script(
            snapshot_path="/tmp/s",
            audit_slice_path="/etc/bind/f",
            zone_name="z",
            bind_root="/etc/bind",
        )
        assert "rndc reload" in script


class TestPipelineParse:
    """The sentinel-delimited output parser."""

    def test_success_with_state_capture(self) -> None:
        output = (
            "===STATE_BEFORE_BEGIN===\n"
            "old content line 1\n"
            "old content line 2\n"
            "===STATE_BEFORE_END===\n"
            "===STATE_AFTER_BEGIN===\n"
            "new content\n"
            "===STATE_AFTER_END===\n"
            "===SUCCESS===\n"
        )
        sections = _parse_pipeline_output(output)
        assert sections["STATE_BEFORE"] == "old content line 1\nold content line 2"
        assert sections["STATE_AFTER"] == "new content"
        assert "SUCCESS" in sections
        assert "FAILED_STEP" not in sections

    def test_failure_emits_failed_step_and_detail(self) -> None:
        output = (
            "===STATE_BEFORE_BEGIN===\n"
            "old\n"
            "===STATE_BEFORE_END===\n"
            "===FAILED_STEP===checkconf\n"
            "===FAILED_DETAIL_BEGIN===\n"
            "zone example.test/IN: NS 'broken.example.': not loaded due to errors.\n"
            "===FAILED_DETAIL_END===\n"
        )
        sections = _parse_pipeline_output(output)
        assert sections["FAILED_STEP"] == "checkconf"
        assert "broken.example" in sections["FAILED_DETAIL"]
        assert "SUCCESS" not in sections

    def test_internal_blank_lines_preserved(self) -> None:
        """A zonefile slice with blank rows round-trips verbatim (audit replay).

        The pre-fix splitlines/join shape coalesced the section content
        cleanly but the upgrade to ``splitlines(keepends=True)`` must
        preserve every internal newline exactly. A blank line between
        two record lines is the canonical fixture for this -- bind9
        zonefiles use them as visual separators and the audit-replay
        path (G8.2) expects to diff them byte-for-byte.
        """
        output = (
            "===STATE_BEFORE_BEGIN===\nline 1\n\nline 3\n===STATE_BEFORE_END===\n===SUCCESS===\n"
        )
        sections = _parse_pipeline_output(output)
        # Three logical lines with a blank in the middle. The trailing
        # newline on the last ``line 3`` is the echo-injected one and
        # must be stripped (it's the bash script's terminator, not the
        # source file's).
        assert sections["STATE_BEFORE"] == "line 1\n\nline 3"

    def test_crlf_markers_still_match(self) -> None:
        """Sentinel detection tolerates CRLF -- the parser strips both \\r and \\n."""
        output = (
            "===STATE_BEFORE_BEGIN===\r\ncontent\r\n===STATE_BEFORE_END===\r\n===SUCCESS===\r\n"
        )
        sections = _parse_pipeline_output(output)
        # Marker detection is line-ending agnostic; the content
        # captured preserves the CRLF exactly (audit-replay diff
        # behaviour: the source file's actual line endings matter).
        assert "SUCCESS" in sections
        assert sections["STATE_BEFORE"] == "content\r"


class TestPipelineScriptRollbackShape:
    """The rollback() shell function must produce a byte-identical /etc/bind/."""

    def test_rollback_clears_bind_root_before_extracting_snapshot(self) -> None:
        """Files created post-snapshot must be removed; ``tar -xzf`` alone leaves orphans.

        Acceptance criterion: ``atomic_apply`` rollback restores
        /etc/bind/ byte-identical to the pre-op snapshot. A naive
        ``tar -xzf $SNAPSHOT -C /`` extracts in place but does NOT
        remove files that exist on disk but not in the archive.
        T4 (#590) will reuse this primitive to add new fragment files
        under /etc/bind/; if rollback leaves them behind the
        byte-identical contract is broken.

        The fix is structural: clear $BIND_ROOT (guarded against an
        empty or "/" value) BEFORE running ``tar -xzf``. This test
        pins the load-bearing ordering in the rendered script.
        """
        script = _build_pipeline_script(
            snapshot_path="/tmp/snap.tar.gz",
            audit_slice_path="/etc/bind/db.example.test",
            zone_name="example.test",
            bind_root="/etc/bind",
        )
        # The clear-then-extract ordering inside rollback() is what
        # makes the rollback byte-identical for newly-staged files.
        clear_idx = script.find('find "$BIND_ROOT" -mindepth 1 -delete')
        extract_idx = script.find('tar -xzf "$SNAPSHOT_PATH"')
        assert clear_idx != -1, "rollback() must clear $BIND_ROOT before extracting"
        assert extract_idx != -1, "rollback() must still extract the snapshot tar"
        assert clear_idx < extract_idx, (
            "rollback() must clear $BIND_ROOT BEFORE extracting the snapshot; "
            "the reverse order would race the new-file removal against the "
            "freshly-extracted snapshot content."
        )

    def test_rollback_guards_against_empty_or_root_bind_root(self) -> None:
        """``$BIND_ROOT == "/"`` must NOT trigger the find-delete clear.

        Defence-in-depth: a future misconfiguration (operator passes
        an empty string, or the default escape hatch widens) cannot
        be allowed to rm -rf the host root. The bash guard
        ``[ -n "$BIND_ROOT" ] && [ "$BIND_ROOT" != "/" ]`` is what
        keeps the destructive operation scoped.
        """
        script = _build_pipeline_script(
            snapshot_path="/tmp/snap.tar.gz",
            audit_slice_path="/etc/bind/db.example.test",
            zone_name="example.test",
            bind_root="/etc/bind",
        )
        assert '[ -n "$BIND_ROOT" ] && [ "$BIND_ROOT" != "/" ]' in script

    def test_rollback_bumps_soa_serial_before_reload(self) -> None:
        """Rollback must bump the restored zonefile's SOA serial to defeat named's cache.

        Regression for the iter-2 / iter-3 / iter-4 blocker (B4):
        a plain ``rndc reload`` is a NO-OP for a zone whose on-disk
        SOA serial has REGRESSED relative to the in-memory version.
        After a successful stage + reload, named caches the staged
        zone keyed by its (higher) SOA serial; restoring the
        snapshot zonefile brings back the original (lower) serial,
        and named refuses to reload it -- the staged zone keeps
        serving in memory even though the disk was restored. The
        integration test at backend/tests/integration/
        test_connectors_bind9_container.py::
        test_atomic_apply_rollback_on_dig_verify_failure_leaves_tree_unchanged
        caught this against a real bind9 container.

        The iter-3 attempt -- ``rndc freeze`` + ``rndc reload`` +
        ``rndc thaw`` -- failed because ``rndc freeze`` is a
        documented no-op on a static (non-DDNS) zone. The iter-4
        attempt -- ``dig @localhost <zone> SOA +short`` + awk parse
        -- ALSO failed in CI for reasons we could not pin down
        (likely an output-shape or timing race). The iter-5
        mechanism reads the staged file's SOA serial DIRECTLY FROM
        DISK before the tar restore overwrites it. The staged file
        carries (by construction) the serial named most recently
        loaded -- steps 3 + 4 + 5 of the pipeline have just written,
        validated, and reloaded it. Reading it from disk is
        deterministic: no DNS round-trip, no race window, no parse
        fragility.

        This test pins the load-bearing sequence inside rollback():
            1. STAGED_SERIAL = python read of $AUDIT_SLICE_PATH SOA
            2. tar -xzf $SNAPSHOT_PATH (overwrites staged file)
            3. NEW_SERIAL=$((STAGED_SERIAL + 1)); python rewrite SOA
            4. rndc reload <zone>
            5. rndc reload (whole-server fallback)
        """
        script = _build_pipeline_script(
            snapshot_path="/tmp/snap.tar.gz",
            audit_slice_path="/etc/bind/db.example.test",
            zone_name="example.test",
            bind_root="/etc/bind",
        )

        # STAGED_SERIAL capture must happen via a python3 heredoc
        # reading $AUDIT_SLICE_PATH (the staged file on disk).
        staged_capture_idx = script.find('STAGED_SERIAL=$(python3 - "$AUDIT_SLICE_PATH"')
        assert staged_capture_idx != -1, (
            "rollback() must capture the staged file's SOA serial via "
            "an inline python3 read of $AUDIT_SLICE_PATH -- the staged "
            "file carries the serial named just loaded in step 5"
        )

        # The capture MUST happen BEFORE the tar restore overwrites
        # the staged file. This is the load-bearing ordering of
        # iter-5: reading the staged serial after tar would read the
        # snapshot's (lower) serial instead and the bump would not
        # exceed named's in-memory value.
        tar_extract_idx = script.find('tar -xzf "$SNAPSHOT_PATH" -C /')
        assert tar_extract_idx != -1, (
            "rollback() must still extract the snapshot tar to restore /etc/bind/"
        )
        assert staged_capture_idx < tar_extract_idx, (
            "STAGED_SERIAL capture must precede tar -xzf; reading "
            "after the restore would yield the snapshot's old serial "
            "instead of the staged (higher) serial named has cached"
        )

        # Python-side SOA-bump heredoc must be present and reference
        # the restored zonefile path + new serial.
        py_bump_idx = script.find('python3 - "$AUDIT_SLICE_PATH" "$NEW_SERIAL"')
        assert py_bump_idx != -1, (
            "rollback() must invoke an inline python3 SOA-bump on the "
            "restored zonefile -- shell/awk alone cannot reliably handle "
            "the parenthesised / single-line / commented SOA shapes"
        )
        # The bump must happen AFTER tar -xzf (tar overwrites the
        # staged file with the snapshot; we then rewrite that
        # restored file's SOA serial).
        assert tar_extract_idx < py_bump_idx, (
            "the SOA-bump must run AFTER tar -xzf; bumping the staged "
            "file's serial before tar would be wiped out by the restore"
        )
        # And NEW_SERIAL must be derived from STAGED_SERIAL via
        # arithmetic expansion. This is the load-bearing increment.
        assert "NEW_SERIAL=$((STAGED_SERIAL + 1))" in script, (
            "NEW_SERIAL must be staged-serial + 1 so the restored "
            "file's serial strictly exceeds named's cached value"
        )

        # The heredoc body must compile a SOA-targeting regex and
        # write the bumped serial back to the file.
        assert "re.compile" in script, (
            "the inline python must compile a regex to locate the SOA "
            "serial (single-line and parenthesised forms both occur)"
        )
        assert "\\bSOA\\b" in script, (
            "the regex must anchor on the SOA token (word-boundary) so "
            "an arbitrary 'SOA' substring inside a record name cannot "
            "shadow the real SOA line"
        )

        # The zone-scoped reload must happen AFTER the serial bump
        # (otherwise named sees the unbumped serial and the reload
        # is the same no-op the freeze-only attempt was).
        zone_reload_idx = script.find('rndc reload "$ZONE_NAME"')
        assert zone_reload_idx != -1, (
            "rollback() must invoke ``rndc reload <zone>`` after the "
            "SOA-bump so named re-reads the restored zonefile"
        )
        assert py_bump_idx < zone_reload_idx, (
            "the SOA-bump must run BEFORE the zone-scoped rndc reload; "
            "reloading first would defeat the bump (named would see "
            "the unbumped serial and skip the reload)"
        )

        # The STAGED_SERIAL capture must be guarded on non-empty
        # $ZONE_NAME + existing $AUDIT_SLICE_PATH so a primitive
        # invoked before zone resolution / staging doesn't fire the
        # python heredoc against an empty path.
        assert 'if [ -n "$ZONE_NAME" ] && [ -f "$AUDIT_SLICE_PATH" ]; then' in script, (
            "STAGED_SERIAL capture must be guarded on non-empty "
            "$ZONE_NAME AND existing $AUDIT_SLICE_PATH"
        )

        # The iter-4 dig-based mechanism MUST be gone -- it was the
        # DNS-dependent approach that failed in CI. The staged-file
        # read replaces it entirely.
        assert 'dig @localhost "$ZONE_NAME" SOA' not in script, (
            "rollback() must NOT shell out to dig to read named's "
            "cached serial -- the iter-4 mechanism (B4 failure) is "
            "replaced by a direct disk read of the staged file"
        )
        assert "CACHED_SERIAL=" not in script, (
            "the iter-4 CACHED_SERIAL variable is removed -- "
            "iter-5 uses STAGED_SERIAL captured from disk instead"
        )

        # The previous attempt's freeze/thaw INVOCATIONS must be
        # gone -- they were inert on static zones and would mislead
        # anyone reading the rollback path into believing the
        # in-memory state is being dropped that way. We match on
        # the executable line shape (the quoted ``$ZONE_NAME``
        # argument) rather than the bare verb so the comment that
        # explains WHY freeze was removed can still mention the
        # word.
        assert 'rndc freeze "$ZONE_NAME"' not in script, (
            "rollback() must not invoke ``rndc freeze``: it is a no-op "
            "on static zones (per iter-3 incident) and the SOA-bump "
            "approach replaces it"
        )
        assert 'rndc thaw "$ZONE_NAME"' not in script, (
            "rollback() must not invoke ``rndc thaw``: there is no "
            "freeze to undo under the SOA-bump approach"
        )

    def test_rollback_order_capture_then_tar_then_bump_then_reload(self) -> None:
        """The five-step rollback order is load-bearing for the iter-5 mechanism.

        Iter-5's correctness hinges on a strict ordering inside
        rollback(): capture STAGED_SERIAL from disk -> tar restore
        (overwrites the file) -> bump SOA in the restored file ->
        rndc reload <zone> -> rndc reload (fallback). Any
        rearrangement breaks the contract:

        * Capture AFTER tar: would read the snapshot's old serial,
          NEW_SERIAL would be lower than named's cached value, the
          reload would be the same no-op iter-4 was.
        * Bump BEFORE tar: would be wiped out by the subsequent
          extract.
        * Per-zone reload BEFORE bump: would see the unbumped
          serial and skip; the bump would only take effect on the
          next unrelated reload.

        This test pins all four invariants in one assertion sweep.
        """
        script = _build_pipeline_script(
            snapshot_path="/tmp/snap.tar.gz",
            audit_slice_path="/etc/bind/db.example.test",
            zone_name="example.test",
            bind_root="/etc/bind",
        )

        # Locate each landmark in the rendered script. ``find`` returns
        # the first occurrence; since each marker is unique inside
        # rollback() this gives the correct slot.
        capture_idx = script.find('STAGED_SERIAL=$(python3 - "$AUDIT_SLICE_PATH"')
        tar_idx = script.find('tar -xzf "$SNAPSHOT_PATH" -C /')
        bump_idx = script.find('python3 - "$AUDIT_SLICE_PATH" "$NEW_SERIAL"')
        zone_reload_idx = script.find('rndc reload "$ZONE_NAME"')
        # The whole-server fallback is the last ``rndc reload`` (no
        # zone arg) inside rollback(). Find from the END of the
        # rollback function to anchor on the right occurrence.
        rollback_end = script.find("}}", capture_idx)
        if rollback_end == -1:
            rollback_end = script.find("}", capture_idx)
        # The fallback line is ``rndc reload > /dev/null 2>&1 || true``.
        fallback_idx = script.find("rndc reload > /dev/null 2>&1 || true", capture_idx)

        for name, idx in [
            ("STAGED_SERIAL capture", capture_idx),
            ("tar -xzf restore", tar_idx),
            ("python SOA bump", bump_idx),
            ("zone-scoped rndc reload", zone_reload_idx),
            ("whole-server rndc reload fallback", fallback_idx),
        ]:
            assert idx != -1, f"{name} marker missing from rollback()"

        # The five-step ordering: capture < tar < bump < zone-reload < fallback.
        assert capture_idx < tar_idx, (
            "STAGED_SERIAL must be captured from $AUDIT_SLICE_PATH "
            "BEFORE tar -xzf overwrites it; capture-after-tar would "
            "read the snapshot's old serial"
        )
        assert tar_idx < bump_idx, (
            "the SOA bump must run AFTER tar -xzf has restored the "
            "snapshot file; bumping before would be overwritten"
        )
        assert bump_idx < zone_reload_idx, (
            "the SOA bump must precede the per-zone rndc reload; "
            "reloading first would re-cache the unbumped serial"
        )
        assert zone_reload_idx < fallback_idx, (
            "the per-zone reload must precede the whole-server "
            "fallback so the zone-scoped path runs first"
        )

    def test_rollback_python_soa_regex_matches_both_zonefile_shapes(self) -> None:
        """The embedded Python SOA-bump must rewrite both single-line and parenthesised SOAs.

        bind9 zonefile grammar permits two surface shapes for the
        SOA record: a single-line form
        (``@ IN SOA mname rname serial refresh retry expire min``)
        and a parenthesised multi-line form
        (``@ IN SOA mname rname ( serial refresh retry expire min )``).
        The CI integration fixture writes the parenthesised form;
        :func:`_bump_soa_serial` in ops_record.py emits the
        single-line form via dnspython's :meth:`Zone.to_text`. The
        rollback bumper must handle both because it may see either
        on disk depending on whether the snapshot was taken before
        or after a record-write op.

        This test extracts the embedded regex from the rendered
        script and exercises it directly against both shapes to
        catch any quoting drift between the rendered text and what
        ``python3 -`` actually sees on the wire.
        """
        import re as _re

        script = _build_pipeline_script(
            snapshot_path="/tmp/snap.tar.gz",
            audit_slice_path="/etc/bind/db.example.test",
            zone_name="example.test",
            bind_root="/etc/bind",
        )
        # Extract the embedded regex pattern verbatim from the script
        # so this test exercises EXACTLY what runs on the wire.
        match = _re.search(
            r'pattern = re\.compile\(\s*r"([^"]+)"',
            script,
        )
        assert match is not None, "embedded SOA-bump regex must be present and parseable"
        embedded_pattern = _re.compile(match.group(1), _re.IGNORECASE)

        single_line = (
            "$TTL 3600\n"
            "@ IN SOA ns1.example.test. admin.example.test. 2026051801 3600 600 604800 86400\n"
            "@ IN NS ns1.example.test.\n"
        )
        new_text, n = embedded_pattern.subn(
            lambda m: m.group(1) + "2026051900", single_line, count=1
        )
        assert n == 1, "embedded regex must match the single-line SOA shape"
        assert "2026051900 3600 600 604800 86400" in new_text

        multiline = (
            "$TTL 3600\n"
            "@ IN SOA ns1.example.test. admin.example.test. (\n"
            "    2026051801 3600 600 604800 86400 )\n"
            "@   IN NS ns1.example.test.\n"
        )
        new_text, n = embedded_pattern.subn(lambda m: m.group(1) + "2026051900", multiline, count=1)
        assert n == 1, "embedded regex must match the parenthesised multi-line SOA shape"
        assert "2026051900 3600 600 604800 86400 )" in new_text


class TestPipelineScriptStageShape:
    """The stage step must route write failures through rollback / FAILED_STEP."""

    def test_stage_wraps_base64_in_explicit_check(self) -> None:
        """A base64-decode / write failure must call rollback + emit FAILED_STEP=stage.

        The pre-fix shape ran the base64-decode pipe directly under
        ``set -e -o pipefail`` -- a failure (ENOSPC / EACCES /
        read-only fs / corrupt b64) exited the script immediately
        without calling rollback() and without emitting
        ``===FAILED_STEP===stage``. The Python-side parser then saw
        neither SUCCESS nor FAILED_STEP and degraded to the
        snapshot-step fallback, even though the snapshot had succeeded
        and the audit slice file was now in an indeterminate state
        (the failed write may have truncated it to zero bytes).

        This test pins the explicit-check shape every other step
        uses: ``if ! STAGE_OUT=$(...); then rollback; FAILED_STEP=stage;
        exit; fi``.
        """
        script = _build_pipeline_script(
            snapshot_path="/tmp/s",
            audit_slice_path="/etc/bind/f",
            zone_name="z",
            bind_root="/etc/bind",
        )
        # The shape: a single ``if ! STAGE_OUT=$(...)`` guard around
        # the base64 pipe.
        assert "if ! STAGE_OUT=$(" in script
        # Rollback must be called from the stage branch. Find the
        # first stage branch in the script (the multi-file tar
        # branch); the single-file branch follows. Pin rollback +
        # FAILED_STEP within each.
        stage_branch_start = script.find("if ! STAGE_OUT=")
        stage_branch_end = script.find("fi", stage_branch_start)
        stage_branch = script[stage_branch_start:stage_branch_end]
        assert "rollback" in stage_branch
        assert "===FAILED_STEP===stage" in stage_branch

    def test_single_file_stage_redirects_stderr_to_stage_out_not_target(self) -> None:
        """The decode diagnostic must land in ``STAGE_OUT``, not in the target file.

        The single-file branch runs ``stage_file 2>&1`` inside the
        command substitution, so every stderr line of the stage goes to
        ``STAGE_OUT``. Inside ``stage_file`` only stdout of ``base64 -d``
        is sent to the file.
        """
        script = _build_pipeline_script(
            snapshot_path="/tmp/s",
            audit_slice_path="/etc/bind/db.x",
            zone_name="x",
            bind_root="/etc/bind",
        )
        assert "if ! STAGE_OUT=$(stage_file 2>&1); then" in script
        body_start = script.index("stage_file() {")
        body = script[body_start : script.index("\n}\n", body_start)]
        assert 'base64 -d > "$AUDIT_SLICE_PATH"' in body
        assert '2>&1 > "$AUDIT_SLICE_PATH"' not in body
        assert '> "$AUDIT_SLICE_PATH" 2>' not in body


class TestAtomicApplyStageFailureBranch:
    """End-to-end stage failure surfaces as AtomicApplyError(step='stage')."""

    async def test_stage_failure_raises_with_step_stage(self) -> None:
        """A stage-step failure pipes back through the same parser as the other steps."""
        connector = Bind9Connector()
        # Synthetic output the bash script would emit on a stage
        # write failure: STATE_BEFORE captured, then rollback fired,
        # then FAILED_STEP=stage + detail.
        failure_output = (
            "===STATE_BEFORE_BEGIN===\n"
            "pre-op content\n"
            "===STATE_BEFORE_END===\n"
            "===FAILED_STEP===stage\n"
            "===FAILED_DETAIL_BEGIN===\n"
            "base64: invalid input\n"
            "===FAILED_DETAIL_END===\n"
        )
        with (
            patch.object(
                connector,
                "_remote_bash_with_sudo",
                AsyncMock(return_value=_completed_process(stdout=failure_output, exit_status=9)),
            ),
            pytest.raises(AtomicApplyError) as exc_info,
        ):
            await atomic_apply(
                connector,
                _TARGET,
                sudo_password="pw",  # NOSONAR
                audit_slice_path="/etc/bind/db.example.test",
                zone_name="example.test",
                staged_bytes=b"whatever",
                verify_command="true",
            )
        assert exc_info.value.step == "stage"
        assert "base64: invalid input" in exc_info.value.detail


class TestRollbackByteIdenticalForNewFiles:
    """End-to-end: a file created in the stage step is gone after rollback.

    Simulates the rollback path against an in-process /etc/bind/ tree
    by running the rendered shell script through ``bash -c`` (not the
    full connector pipeline -- no sudo, no SSH, no rndc reload). The
    test pins WI5's load-bearing claim: the primitive's rollback is
    byte-identical even when post-snapshot files exist.
    """

    async def test_rollback_removes_post_snapshot_files(
        self,
        tmp_path: Any,
    ) -> None:
        """Stage a new file into a sandbox /etc/bind/, force a failure, verify removal."""
        import hashlib
        import subprocess

        # Build a sandbox bind root with two existing files.
        bind_root = tmp_path / "bind"
        bind_root.mkdir()
        (bind_root / "named.conf").write_text("# existing\n")
        (bind_root / "db.example.test").write_text("$TTL 3600\n@ IN SOA . . 1 1 1 1 1\n")

        # Pre-op checksum of the sandbox tree.
        def _tree_digest() -> str:
            files = sorted(p for p in bind_root.rglob("*") if p.is_file())
            h = hashlib.sha256()
            for f in files:
                h.update(str(f.relative_to(bind_root)).encode())
                h.update(b"\0")
                h.update(f.read_bytes())
                h.update(b"\0")
            return h.hexdigest()

        before = _tree_digest()

        # Render a pipeline script targeting the sandbox bind root,
        # then run JUST the rollback path: take a snapshot of the
        # sandbox tree, create a new file under it, then invoke
        # rollback() explicitly. The full pipeline involves named /
        # rndc / sudo which we cannot exercise in-process; the
        # rollback shape is what the byte-identical contract hinges
        # on so we exercise it directly.
        snapshot = tmp_path / "snap.tar.gz"
        rollback_script = f"""set -e
SNAPSHOT_PATH={snapshot!s}
BIND_ROOT={bind_root!s}

rollback() {{
    if [ -f "$SNAPSHOT_PATH" ]; then
        if [ -n "$BIND_ROOT" ] && [ "$BIND_ROOT" != "/" ]; then
            find "$BIND_ROOT" -mindepth 1 -delete > /dev/null 2>&1 || true
        fi
        tar -xzf "$SNAPSHOT_PATH" -C / > /dev/null 2>&1 || true
    fi
}}

# Take the snapshot (matches step 1 of the real pipeline).
ROOT_NO_SLASH="${{BIND_ROOT#/}}"
tar -czf "$SNAPSHOT_PATH" -C / "$ROOT_NO_SLASH" > /dev/null

# Simulate the stage step creating a new file under bind root.
echo "post-snapshot content" > "$BIND_ROOT/new-fragment.conf"

# Force rollback.
rollback
"""
        result = subprocess.run(
            ["bash", "-c", rollback_script],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"rollback script failed: {result.stderr}"

        # The new file must NOT exist after rollback -- the
        # byte-identical contract requires every post-snapshot file
        # to be cleared, not just the pre-existing files restored.
        assert not (bind_root / "new-fragment.conf").exists(), (
            "rollback left a post-snapshot file in place; byte-identical contract violated"
        )
        # And the tree digest must match exactly.
        assert _tree_digest() == before, (
            "rollback did not restore /etc/bind/ byte-identical to the snapshot"
        )

    def test_embedded_python_bumps_soa_on_restored_zonefile(
        self,
        tmp_path: Any,
    ) -> None:
        """The Python heredoc embedded in rollback() rewrites the SOA serial in place.

        The behavioural test that covers the full rollback path
        (snapshot tar restore + SOA bump + rndc reload) requires a
        live bind9 named -- exercised in
        backend/tests/integration/test_connectors_bind9_container.py.
        This unit-level test isolates the SOA-bump step: run the
        embedded python3 program against a temp zonefile, confirm
        the file's SOA serial is rewritten to the requested value
        and every other byte stays put. Catches regressions in the
        heredoc quoting / regex / encoding between releases.
        """
        import subprocess

        # Build a parenthesised-multi-line zonefile -- the form the
        # CI bind9 fixture writes and the form most prone to regex
        # drift.
        zone_text = (
            "$TTL 3600\n"
            "@ IN SOA ns1.example.test. admin.example.test. (\n"
            "    2026051801 3600 600 604800 86400 )\n"
            "@   IN NS ns1.example.test.\n"
            "ns1 IN A 198.51.100.1\n"
            "rollback-canary IN A 198.51.100.123\n"
        )
        zone_file = tmp_path / "db.example.test"
        zone_file.write_text(zone_text)

        # Extract the python3 program body from the rendered script.
        # As of iter-5 rollback() embeds TWO ``<<'PYEOF'`` heredocs:
        #   1. STAGED_SERIAL capture (read-only -- prints the serial)
        #   2. SOA bump (rewrites the file with the new serial)
        # This test exercises the BUMP heredoc, which is the one that
        # follows the ``python3 - "$AUDIT_SLICE_PATH" "$NEW_SERIAL"``
        # invocation. Anchoring on that invocation locates the
        # right heredoc unambiguously regardless of how many other
        # PYEOFs the script grows in the future.
        script = _build_pipeline_script(
            snapshot_path="/tmp/snap.tar.gz",
            audit_slice_path=str(zone_file),
            zone_name="example.test",
            bind_root="/etc/bind",
        )
        bump_invocation = 'python3 - "$AUDIT_SLICE_PATH" "$NEW_SERIAL"'
        bump_idx = script.find(bump_invocation)
        assert bump_idx != -1, "SOA-bump python3 invocation missing from rendered script"
        start_marker = "<<'PYEOF'"
        end_marker = "\nPYEOF\n"
        start = script.find(start_marker, bump_idx)
        assert start != -1, "PYEOF start marker missing after the SOA-bump python3 invocation"
        body_start = script.find("\n", start) + 1
        body_end = script.find(end_marker, body_start)
        assert body_end != -1, "PYEOF heredoc end marker missing from rendered script"
        py_body = script[body_start:body_end]

        # Run the program: ``python3 - <zone_file> <new_serial>``.
        # Pipe the body in via stdin to mirror the heredoc semantics.
        new_serial = "2026051999"
        result = subprocess.run(
            ["python3", "-", str(zone_file), new_serial],
            input=py_body,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, (
            f"embedded python heredoc failed: stdout={result.stdout!r} stderr={result.stderr!r}"
        )

        # The serial must be rewritten to the requested value; every
        # other byte (SOA mname, rname, the other rdata, the rest of
        # the records) must round-trip unchanged.
        new_text = zone_file.read_text()
        assert new_serial in new_text, "SOA serial was not rewritten to the requested value"
        assert "2026051801" not in new_text, (
            "the original serial is still present -- the regex matched in the wrong place"
        )
        assert "ns1.example.test. admin.example.test." in new_text, "mname/rname round-trip failed"
        assert "rollback-canary IN A 198.51.100.123" in new_text, (
            "rdata below the SOA was clobbered by the rewrite"
        )
        # Diff exactly one numeric token replaced.
        assert new_text == zone_text.replace("2026051801", new_serial), (
            "the SOA-bump must change ONLY the serial; the rest of the "
            "zonefile must be byte-identical"
        )


# ---------------------------------------------------------------------------
# atomic_apply -- the load-bearing primitive
# ---------------------------------------------------------------------------


class TestAtomicApplySuccessPath:
    """Commit + verify success -- both state captures land in the result."""

    async def test_success_returns_state_before_and_after(self) -> None:
        connector = Bind9Connector()
        success_output = (
            "===STATE_BEFORE_BEGIN===\n"
            "old_zonefile_content_line\n"
            "===STATE_BEFORE_END===\n"
            "===STATE_AFTER_BEGIN===\n"
            "new_zonefile_content_line\n"
            "===STATE_AFTER_END===\n"
            "===SUCCESS===\n"
        )
        with patch.object(
            connector,
            "_remote_bash_with_sudo",
            AsyncMock(return_value=_completed_process(stdout=success_output)),
        ):
            result = await atomic_apply(
                connector,
                _TARGET,
                sudo_password="pw",  # NOSONAR -- unit test
                audit_slice_path="/etc/bind/db.example.test",
                zone_name="example.test",
                staged_bytes=b"new_zonefile_content_line\n",
                verify_command="true",
            )
        assert isinstance(result, AtomicApplyResult)
        assert result.state_before == "old_zonefile_content_line"
        assert result.state_after == "new_zonefile_content_line"
        assert result.audit_slice_path == "/etc/bind/db.example.test"

    async def test_uses_remote_bash_with_sudo_exclusively(self) -> None:
        """The primitive must never bypass the safe-sudo helper."""
        connector = Bind9Connector()
        sudo_mock = AsyncMock(
            return_value=_completed_process(
                stdout="===STATE_BEFORE_BEGIN===\n===STATE_BEFORE_END===\n"
                "===STATE_AFTER_BEGIN===\n===STATE_AFTER_END===\n"
                "===SUCCESS===\n"
            )
        )
        # Patching ``_run_command`` and asserting it's never called proves
        # the primitive routes through the safe-sudo path only.
        run_mock = AsyncMock()
        with (
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            patch.object(connector, "_run_command", run_mock),
        ):
            await atomic_apply(
                connector,
                _TARGET,
                sudo_password="pw",  # NOSONAR
                audit_slice_path="/etc/bind/db.example.test",
                zone_name="example.test",
                staged_bytes=b"x",
                verify_command="true",
            )
        assert sudo_mock.await_count == 1
        assert run_mock.await_count == 0

    async def test_staged_bytes_are_base64_encoded_in_script(self) -> None:
        """A staged payload with arbitrary bytes round-trips through base64."""
        import base64

        connector = Bind9Connector()
        captured_script: dict[str, str] = {}

        async def _capture(_target: Any, script: str, **_kw: Any) -> Any:
            captured_script["body"] = script
            return _completed_process(
                stdout=(
                    "===STATE_BEFORE_BEGIN===\n===STATE_BEFORE_END===\n"
                    "===STATE_AFTER_BEGIN===\n===STATE_AFTER_END===\n"
                    "===SUCCESS===\n"
                )
            )

        with patch.object(connector, "_remote_bash_with_sudo", AsyncMock(side_effect=_capture)):
            payload = b"line1\nline2 with 'quotes' and \"more\"\n\x00null\n"
            await atomic_apply(
                connector,
                _TARGET,
                sudo_password="pw",  # NOSONAR
                audit_slice_path="/etc/bind/db.example.test",
                zone_name="example.test",
                staged_bytes=payload,
                verify_command="true",
            )
        # The script must contain the exact base64 of the payload --
        # not the raw bytes (which would break the shell quoting).
        expected_b64 = base64.b64encode(payload).decode("ascii")
        assert expected_b64 in captured_script["body"]
        # And the raw newline-containing payload must NOT appear
        # interpolated into the shell script (proof the encoding is
        # load-bearing).
        assert "line1\nline2 with 'quotes'" not in captured_script["body"]


class TestAtomicApplyRollbackBranches:
    """Every failure step must surface as AtomicApplyError with the right step."""

    @pytest.mark.parametrize(
        "step_name",
        ["checkconf", "reload", "verify"],
    )
    async def test_rollback_branch_raises_with_step(self, step_name: str) -> None:
        connector = Bind9Connector()
        failure_output = (
            "===STATE_BEFORE_BEGIN===\n"
            "pre-op content\n"
            "===STATE_BEFORE_END===\n"
            f"===FAILED_STEP==={step_name}\n"
            "===FAILED_DETAIL_BEGIN===\n"
            f"simulated {step_name} failure\n"
            "===FAILED_DETAIL_END===\n"
        )
        # Exit status > 0 because the pipeline script exits with a
        # non-zero status on failure; the helper's check=False shape
        # means the call doesn't raise -- our parser does.
        with (
            patch.object(
                connector,
                "_remote_bash_with_sudo",
                AsyncMock(return_value=_completed_process(stdout=failure_output, exit_status=10)),
            ),
            pytest.raises(AtomicApplyError) as exc_info,
        ):
            await atomic_apply(
                connector,
                _TARGET,
                sudo_password="pw",  # NOSONAR
                audit_slice_path="/etc/bind/db.example.test",
                zone_name="example.test",
                staged_bytes=b"x",
                verify_command="false",
            )
        assert exc_info.value.step == step_name
        assert f"simulated {step_name}" in exc_info.value.detail

    async def test_unparseable_output_falls_back_to_snapshot_step(self) -> None:
        """No SUCCESS sentinel and no FAILED_STEP -> ``snapshot`` failure."""
        connector = Bind9Connector()
        # An empty / garbled stdout (network hiccup, sudo prompt
        # didn't fire) maps to the most-paranoid step name.
        with (
            patch.object(
                connector,
                "_remote_bash_with_sudo",
                AsyncMock(
                    return_value=_completed_process(
                        stdout="",
                        stderr="tar: /etc/bind: Cannot open: Permission denied\n",
                        exit_status=2,
                    )
                ),
            ),
            pytest.raises(AtomicApplyError) as exc_info,
        ):
            await atomic_apply(
                connector,
                _TARGET,
                sudo_password="pw",  # NOSONAR
                audit_slice_path="/etc/bind/db.example.test",
                zone_name="example.test",
                staged_bytes=b"x",
                verify_command="true",
            )
        assert exc_info.value.step == "snapshot"
        assert "Permission denied" in exc_info.value.detail

    async def test_unknown_step_name_narrows_to_checkconf(self) -> None:
        """A bash-side typo emitting a bogus step name -> conservative ``checkconf``."""
        connector = Bind9Connector()
        output = (
            "===STATE_BEFORE_BEGIN===\n===STATE_BEFORE_END===\n"
            "===FAILED_STEP===garbage_step\n"
            "===FAILED_DETAIL_BEGIN===\n"
            "bogus\n"
            "===FAILED_DETAIL_END===\n"
        )
        with (
            patch.object(
                connector,
                "_remote_bash_with_sudo",
                AsyncMock(return_value=_completed_process(stdout=output)),
            ),
            pytest.raises(AtomicApplyError) as exc_info,
        ):
            await atomic_apply(
                connector,
                _TARGET,
                sudo_password="pw",  # NOSONAR
                audit_slice_path="/etc/bind/db.example.test",
                zone_name="example.test",
                staged_bytes=b"x",
                verify_command="true",
            )
        assert exc_info.value.step == "checkconf"


# ---------------------------------------------------------------------------
# bind9_record_add handler -- the load-bearing write op
# ---------------------------------------------------------------------------


class TestRecordAddHandler:
    """Handler-level tests against patched _run_command / _remote_bash_with_sudo."""

    async def test_happy_path_with_explicit_zone(self) -> None:
        connector = Bind9Connector()
        # Step 1 (checkconf) goes through _run_command.
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        # The locked zonefile read and the atomic apply go through
        # _remote_bash_with_sudo.
        sudo_output = (
            "===STATE_BEFORE_BEGIN===\n"
            "old\n"
            "===STATE_BEFORE_END===\n"
            "===STATE_AFTER_BEGIN===\n"
            "new\n"
            "===STATE_AFTER_END===\n"
            "===SUCCESS===\n"
        )
        sudo_mock = AsyncMock(
            side_effect=[
                # The zonefile read under the server lock, then the apply.
                _completed_process(stdout=_SAMPLE_ZONEFILE),
                _completed_process(stdout=sudo_output),
            ]
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
        ):
            result = await bind9_record_add(
                connector,
                _TARGET,
                {
                    "fqdn": "api.example.test",
                    "ip": "198.51.100.99",
                    "type": "A",
                    "zone": "example.test",
                },
            )
        assert result["fqdn"] == "api.example.test"
        assert result["ip"] == "198.51.100.99"
        assert result["type"] == "A"
        assert result["zone"] == "example.test"
        assert result["file"] == "/etc/bind/db.example.test"
        assert result["op_class"] == "write"
        assert result["result_state_before"] == "old"
        assert result["result_state_after"] == "new"

    async def test_zone_omitted_resolves_via_longest_suffix(self) -> None:
        """``--zone`` omitted -> handler picks ``example.test`` from checkconf output."""
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            side_effect=[
                # The zonefile read under the server lock, then the apply.
                _completed_process(stdout=_SAMPLE_ZONEFILE),
                _completed_process(
                    stdout=(
                        "===STATE_BEFORE_BEGIN===\nold\n===STATE_BEFORE_END===\n"
                        "===STATE_AFTER_BEGIN===\nnew\n===STATE_AFTER_END===\n"
                        "===SUCCESS===\n"
                    )
                ),
            ]
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
        ):
            result = await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "api.example.test", "ip": "198.51.100.99"},
            )
        assert result["zone"] == "example.test"

    async def test_zone_unresolvable_rejects_pre_staging(self) -> None:
        """No zone is a suffix -> ZoneResolutionError, no _remote_bash_with_sudo call."""
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock()
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            pytest.raises(ZoneResolutionError) as exc_info,
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "api.outside.example.com", "ip": "198.51.100.99"},
            )
        assert exc_info.value.reason == "unresolvable"
        # No staging happened -- the sudo path was never touched.
        assert sudo_mock.await_count == 0

    async def test_zone_non_ambiguous_resolve_with_checkconf(self) -> None:
        """Two distinct zones in checkconf -> resolver picks the right suffix.

        Originally written as ``test_zone_ambiguous_rejects_pre_staging``;
        the in-handler ambiguous case never legitimately fires because
        T2's ``parse_named_checkconf_zones`` normalises duplicates. The
        pure-function ambiguous test
        (``test_ambiguous_raises_with_candidates``) covers the
        ZoneResolutionError(ambiguous) branch directly. This test
        anchors the happy path: two zones in checkconf, the FQDN
        suffixes one, the resolver picks it.
        """
        connector = Bind9Connector()
        # Construct a checkconf output with two identical-depth zones.
        # The longest-suffix match against ``api.example.test`` will tie.
        ambiguous_checkconf = (
            'zone "example.test" {\n\ttype master;\n\tfile "/etc/bind/db.example.test";\n};\n'
            # ``example.test.`` (trailing dot) is technically the same zone
            # but the parser normalises -- to genuinely tie we add a
            # second zone that the matcher sees as distinct but
            # equal-length.
        )
        # Simpler: bypass the checkconf step by monkeypatching
        # ``resolve_zone_for_fqdn`` directly via the public API.
        # Here we use a real checkconf with two zones at the same
        # depth as both being suffixes of the FQDN; the matcher then
        # returns the ambiguous error.
        ambiguous_checkconf = (
            'zone "example.test" {\n'
            "\ttype master;\n"
            '\tfile "/etc/bind/db.example.test";\n'
            "};\n"
            'zone "other.lab" {\n'
            "\ttype master;\n"
            '\tfile "/etc/bind/db.other.lab";\n'
            "};\n"
        )
        # ``api.example.test`` only suffixes ``example.test`` (not ``other.lab``);
        # so this is unresolvable for ``other.lab``. To test ambiguous
        # we use the pure resolver against a constructed input -- the
        # handler path will not legitimately produce a tie because the
        # T2 parser normalises away duplicates. Skip the in-handler
        # ambiguous test; the pure-function test above covers it.
        run_mock = AsyncMock(return_value=_completed_process(stdout=ambiguous_checkconf))
        sudo_mock = AsyncMock()
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
        ):
            # api.other.lab matches other.lab; api.example.test matches example.test.
            # No ambiguity; this assertion proves a non-ambiguous resolve works.
            result_zone, _, _ = await _resolve_helper(connector, _TARGET, "api.other.lab")
        assert result_zone == "other.lab"
        assert sudo_mock.await_count == 0

    async def test_invalid_ip_rejects_pre_staging(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock()
        sudo_mock = AsyncMock()
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            pytest.raises(ValueError, match="invalid IP address"),
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {
                    "fqdn": "api.example.test",
                    "ip": "not-an-ip",
                    "zone": "example.test",
                },
            )
        assert run_mock.await_count == 0
        assert sudo_mock.await_count == 0

    async def test_type_family_mismatch_rejects_pre_staging(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock()
        sudo_mock = AsyncMock()
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            pytest.raises(ValueError, match="IPv6"),
        ):
            # AAAA + IPv4 -> rejected.
            await bind9_record_add(
                connector,
                _TARGET,
                {
                    "fqdn": "api.example.test",
                    "ip": "198.51.100.99",
                    "type": "AAAA",
                    "zone": "example.test",
                },
            )
        assert sudo_mock.await_count == 0

    async def test_unsupported_type_rejected(self) -> None:
        connector = Bind9Connector()
        with (
            patch.object(connector, "_run_command", AsyncMock()),
            pytest.raises(ValueError, match="only supports A / AAAA"),
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {
                    "fqdn": "api.example.test",
                    "ip": "198.51.100.99",
                    "type": "CNAME",
                    "zone": "example.test",
                },
            )

    async def test_target_without_password_rejects(self) -> None:
        connector = Bind9Connector()
        bad_target = _target_with_secret(
            "no-password", {"username": "root"}, host="h", port=22
        )  # no password in the resolved secret
        with (
            patch.object(connector, "_run_command", AsyncMock()),
            pytest.raises(ValueError, match="sudo_password"),
        ):
            await bind9_record_add(
                connector,
                bad_target,
                {"fqdn": "api.example.test", "ip": "198.51.100.99", "zone": "example.test"},
            )


# ---------------------------------------------------------------------------
# bind9_record_remove handler
# ---------------------------------------------------------------------------


class TestRecordRemoveHandler:
    """Symmetric tests for the remove handler."""

    async def test_remove_happy_path(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            side_effect=[
                # The zonefile read under the server lock, then the apply.
                _completed_process(stdout=_SAMPLE_ZONEFILE),
                _completed_process(
                    stdout=(
                        "===STATE_BEFORE_BEGIN===\nold\n===STATE_BEFORE_END===\n"
                        "===STATE_AFTER_BEGIN===\nnew\n===STATE_AFTER_END===\n"
                        "===SUCCESS===\n"
                    )
                ),
            ]
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
        ):
            result = await bind9_record_remove(
                connector,
                _TARGET,
                {"fqdn": "mail.example.test", "zone": "example.test"},
            )
        assert result["fqdn"] == "mail.example.test"
        assert result["zone"] == "example.test"
        assert result["op_class"] == "write"

    async def test_remove_zone_omitted_resolves_via_longest_suffix(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            side_effect=[
                # The zonefile read under the server lock, then the apply.
                _completed_process(stdout=_SAMPLE_ZONEFILE),
                _completed_process(
                    stdout=(
                        "===STATE_BEFORE_BEGIN===\nold\n===STATE_BEFORE_END===\n"
                        "===STATE_AFTER_BEGIN===\nnew\n===STATE_AFTER_END===\n"
                        "===SUCCESS===\n"
                    )
                ),
            ]
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
        ):
            result = await bind9_record_remove(
                connector,
                _TARGET,
                {"fqdn": "mail.example.test"},
            )
        assert result["zone"] == "example.test"


# ---------------------------------------------------------------------------
# Split-horizon handler behaviour (#2897)
# ---------------------------------------------------------------------------


_SUDO_SUCCESS = (
    "===STATE_BEFORE_BEGIN===\nold\n===STATE_BEFORE_END===\n"
    "===STATE_AFTER_BEGIN===\nnew\n===STATE_AFTER_END===\n"
    "===SUCCESS===\n"
)


class TestRecordViewHandling:
    """`view` param end-to-end through the add / remove handlers (#2897)."""

    async def test_add_multi_view_without_view_raises_ambiguous_view(self) -> None:
        """The zone in two views + no ``view`` -> rejected pre-staging."""
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_MULTIVIEW_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock()
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            pytest.raises(ZoneResolutionError) as exc_info,
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "host.example.test", "ip": "198.51.100.9"},
            )
        assert exc_info.value.reason == "ambiguous_view"
        assert exc_info.value.candidates == ["external", "internal"]
        assert sudo_mock.await_count == 0

    async def test_add_view_not_found_rejects_pre_staging(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_MULTIVIEW_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock()
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            pytest.raises(ZoneResolutionError) as exc_info,
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "host.example.test", "ip": "198.51.100.9", "view": "dmz"},
            )
        assert exc_info.value.reason == "view_not_found"
        assert sudo_mock.await_count == 0

    async def test_add_with_view_selects_file_and_uses_zonestatus_verify(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_MULTIVIEW_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            side_effect=[
                # The zonefile read under the server lock, then the apply.
                _completed_process(stdout=_SAMPLE_ZONEFILE),
                _completed_process(stdout=_SUDO_SUCCESS),
            ]
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
        ):
            result = await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "host.example.test", "ip": "198.51.100.9", "view": "internal"},
            )
        # The internal view's zonefile was the staging target.
        assert result["view"] == "internal"
        assert result["file"] == "/etc/bind/internal/db.example.test"
        # The verify predicate baked into the sudo script is the
        # view-precise zonestatus serial check (not a view-blind dig),
        # asserting the staged serial (2026051801 + 1).
        staged_script = sudo_mock.await_args.args[1]
        assert "rndc zonestatus host.example.test IN internal" not in staged_script
        assert "rndc zonestatus example.test IN internal" in staged_script
        assert "2026051802" in staged_script
        # The record-level dig predicate for this FQDN is NOT used (the
        # bare ``dig @localhost <zone> SOA`` in the rollback comment is a
        # different, literal-``<zone>`` string).
        assert "dig @localhost -q host.example.test" not in staged_script

    async def test_add_no_view_deployment_uses_dig_verify(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            side_effect=[
                # The zonefile read under the server lock, then the apply.
                _completed_process(stdout=_SAMPLE_ZONEFILE),
                _completed_process(stdout=_SUDO_SUCCESS),
            ]
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
        ):
            result = await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "api.example.test", "ip": "198.51.100.99"},
            )
        assert result["view"] is None
        staged_script = sudo_mock.await_args.args[1]
        assert "dig @localhost -q api.example.test A +short" in staged_script
        assert "rndc zonestatus" not in staged_script

    async def test_remove_with_view_uses_zonestatus_verify(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_MULTIVIEW_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            side_effect=[
                # The zonefile read under the server lock, then the apply.
                _completed_process(stdout=_SAMPLE_ZONEFILE),
                _completed_process(stdout=_SUDO_SUCCESS),
            ]
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
        ):
            result = await bind9_record_remove(
                connector,
                _TARGET,
                {"fqdn": "mail.example.test", "view": "external"},
            )
        assert result["view"] == "external"
        assert result["file"] == "/etc/bind/external/db.example.test"
        staged_script = sudo_mock.await_args.args[1]
        assert "rndc zonestatus example.test IN external" in staged_script
        # The record-level dig predicate for this FQDN is NOT used.
        assert "dig @localhost -q mail.example.test" not in staged_script


# ---------------------------------------------------------------------------
# Registration shape -- AC: write ops carry the warning + the correct tier
# (record.add caution; record.remove destructive since #3247)
# ---------------------------------------------------------------------------


class TestBind9OpsRegistration:
    """The write ops carry the load-bearing safety metadata."""

    def test_record_add_waits_for_approval(self) -> None:
        # Its facts give destructive; it has no blast-radius preview yet (level_exceptions).
        op = next(o for o in BIND9_OPS if o.op_id == "bind9.record.add")
        assert op.safety_level == "dangerous"
        assert op.requires_approval is True

    def test_record_remove_is_destructive_requires_approval(self) -> None:
        """#3247 operator ruling — the whole-name clear rides the governed tier.

        ``record.remove`` had the *broader* blast radius than the
        destructive-tier ``record.delete`` while sitting caution-tier +
        approval-free (the bypass this issue named). Promotion folds it onto
        the same gate: destructive, approval-required, and delete/destructive
        tagged so the single-source classifiers (satellite exclusion,
        flight-recorder body-exclusion, grant guard) pick it up.
        """
        op = next(o for o in BIND9_OPS if o.op_id == "bind9.record.remove")
        assert op.safety_level == "destructive"
        assert op.requires_approval is True
        assert "destructive" in op.tags
        assert "delete" in op.tags

    @pytest.mark.parametrize("op_id", ["bind9.record.add", "bind9.record.remove"])
    def test_write_op_description_carries_global_atomic_warning(self, op_id: str) -> None:
        op = next(o for o in BIND9_OPS if o.op_id == op_id)
        text = op.description.lower()
        # The exact words "global" and "atomic" must appear -- they're
        # the load-bearing signal for an agent contemplating a DNS edit.
        assert "global" in text
        assert "atomic" in text

    @pytest.mark.parametrize("op_id", ["bind9.record.add", "bind9.record.remove"])
    def test_write_op_llm_instructions_carry_global_atomic_warning(self, op_id: str) -> None:
        op = next(o for o in BIND9_OPS if o.op_id == op_id)
        assert op.llm_instructions is not None
        text = op.llm_instructions.get("when_to_use", "").lower()
        assert "global" in text
        assert "atomic" in text

    @pytest.mark.parametrize("op_id", ["bind9.record.add", "bind9.record.remove"])
    def test_write_op_parameter_schema_disallows_additional_properties(self, op_id: str) -> None:
        op = next(o for o in BIND9_OPS if o.op_id == op_id)
        assert op.parameter_schema.get("additionalProperties") is False

    def test_bind9_ops_table_includes_t3_writes(self) -> None:
        op_ids = {op.op_id for op in BIND9_OPS}
        assert "bind9.record.add" in op_ids
        assert "bind9.record.remove" in op_ids

    def test_record_add_supports_only_a_and_aaaa(self) -> None:
        op = next(o for o in BIND9_OPS if o.op_id == "bind9.record.add")
        type_schema = op.parameter_schema["properties"]["type"]
        assert set(type_schema["enum"]) == {"A", "AAAA"}
        assert type_schema["default"] == "A"


# ---------------------------------------------------------------------------
# Remote-command exit-status discipline -- M1 from the iter-1 review
# ---------------------------------------------------------------------------


class TestRemoteCommandExitStatus:
    """``_run_command`` failures route through :class:`RemoteCommandError`.

    The pre-fix shape parsed ``proc.stdout`` regardless of
    ``proc.exit_status`` at four sites; a failing remote command then
    degraded into an empty parse result + the caller's typed error
    (``ZoneResolutionError(unresolvable)`` or a dnspython parse fail)
    instead of surfacing the real operational fault. Each test below
    pins the contract at one call site: non-zero exit -> the typed
    surface, not a silent degrade.
    """

    async def test_zone_resolution_raises_on_checkconf_failure(self) -> None:
        """``named-checkconf -p`` exit != 0 -> RemoteCommandError, not ZoneResolutionError."""
        connector = Bind9Connector()
        # named-checkconf -p fails (named not running, config missing,
        # perms) -> non-zero exit + stderr. The handler MUST surface
        # this as the typed remote-command error, not as
        # "ZoneResolutionError unresolvable" (the pre-fix shape).
        run_mock = AsyncMock(
            return_value=_completed_process(
                stdout="",
                stderr="/etc/bind/named.conf:5: missing ';' before end of file\n",
                exit_status=1,
            )
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            pytest.raises(RemoteCommandError) as exc_info,
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "api.example.test", "ip": "198.51.100.99"},
            )
        assert exc_info.value.exit_status == 1
        assert "named-checkconf -p" in exc_info.value.command
        assert "missing ';'" in exc_info.value.stderr

    async def test_cat_zonefile_failure_raises_remote_command_error(self) -> None:
        """``cat $zonefile`` exit != 0 -> RemoteCommandError, not a parse error.

        The pre-fix shape collapsed cat failures to ``""`` which then
        surfaced as a dnspython parse error -- obscuring the real
        cause (missing file / permissions).
        """
        connector = Bind9Connector()
        # checkconf succeeds; the zonefile read (under the server lock) fails.
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            return_value=_completed_process(
                stdout="",
                stderr="cat: /etc/bind/db.example.test: Permission denied\n",
                exit_status=1,
            )
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            pytest.raises(RemoteCommandError) as exc_info,
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "api.example.test", "ip": "198.51.100.99", "zone": "example.test"},
            )
        assert exc_info.value.exit_status == 1
        assert "cat" in exc_info.value.command
        assert "Permission denied" in exc_info.value.stderr
        # Only the read ran; nothing was written.
        assert sudo_mock.await_count == 1

    async def test_explicit_zone_checkconf_failure_raises_remote_command_error(self) -> None:
        """The explicit --zone branch checks the ``named-checkconf`` exit too."""
        connector = Bind9Connector()
        # The explicit-zone path goes through the unified
        # ``_resolve_zone_and_path`` which runs named-checkconf -p. A
        # non-zero exit must surface the typed error.
        run_mock = AsyncMock(
            return_value=_completed_process(
                stdout="",
                stderr="named-checkconf: cannot open '/etc/bind/named.conf'\n",
                exit_status=2,
            )
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            pytest.raises(RemoteCommandError) as exc_info,
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {
                    "fqdn": "api.example.test",
                    "ip": "198.51.100.99",
                    # explicit -- goes through resolve_zonefile_path_for_zone
                    "zone": "example.test",
                },
            )
        assert exc_info.value.exit_status == 2


# ---------------------------------------------------------------------------
# Helper used by tests -- direct access to the zone-resolution path so the
# ambiguous-case test can exercise the pure shape without smuggling state
# through the handler.
# ---------------------------------------------------------------------------


async def _resolve_helper(
    connector: Bind9Connector,
    target: Any,
    fqdn: str,
) -> tuple[str, str, str | None]:
    from meho_backplane.connectors.bind9.ops_record import (
        _resolve_zone_and_path,
    )

    return await _resolve_zone_and_path(connector, target, fqdn=fqdn, explicit_zone=None)


# ---------------------------------------------------------------------------
# record.add leaves the records that exist as they are
# ---------------------------------------------------------------------------

_ZONE_WITH_TTL_AND_COMMENT = """$TTL 86400
@ IN SOA ns1.example.test. admin.example.test. ( ; primary
    2026051801 ; serial
    3600 600 604800 86400 )
@   IN NS ns1.example.test.
; web front end, kept by the web team
www 300 IN A 198.51.100.2 ; first address
"""


_SOA_NAMES_HEX = "036e7331076578616d706c650474657374000561646d696e076578616d706c65047465737400"
_SOA_NUMBERS_HEX = "0000002a00000e100000025800093a8000015180"
_SOA_43 = "ns1.example.test. admin.example.test. 43 3600 600 604800 86400"

#: The SOA record before and after ``record.add``, in each form a zone may use.
#: None: the SOA is not in the usual form, so the edit is refused.
_SOA_FORMS = {
    "usual": (
        "@ IN SOA ns1.example.test. admin.example.test. 42 3600 600 604800 86400\n",
        f"@ IN SOA {_SOA_43}\n",
    ),
    "type6": (
        "@ 3600 IN TYPE6 ns1.example.test. admin.example.test. 42 3600 600 604800 86400\n",
        None,
    ),
    "generic hex": (
        f"@ IN SOA \\# 58 {_SOA_NAMES_HEX}{_SOA_NUMBERS_HEX}\n",
        None,
    ),
    "type6 generic hex in brackets": (
        f"@ IN TYPE6 \\# 58 ( {_SOA_NAMES_HEX} ; names\n    {_SOA_NUMBERS_HEX} )\n",
        None,
    ),
    "several lines in brackets": (
        "@ IN SOA ns1.example.test. admin.example.test. (\n    42\n    3600 600 604800 86400 )\n",
        "@ IN SOA ns1.example.test. admin.example.test. (\n    43\n    3600 600 604800 86400 )\n",
    ),
    "leading zeros": (
        "@ IN SOA ns1.example.test. admin.example.test. 0042 3600 600 604800 86400\n",
        f"@ IN SOA {_SOA_43}\n",
    ),
    "comments with odd spacing": (
        "@\tIN  SOA\tns1.example.test.   admin.example.test. (   ;primary  \n"
        "\t42\t;  serial ;; 42\n  3600 600 604800 86400 )   ;end\n",
        "@\tIN  SOA\tns1.example.test.   admin.example.test. (   ;primary  \n"
        "\t43\t;  serial ;; 42\n  3600 600 604800 86400 )   ;end\n",
    ),
}


class TestRecordAddKeepsExistingRecords:
    """``record.add`` writes only its own line; the other lines stay byte for byte."""

    def _add(self, text: str, ip: str = "198.51.100.9") -> str:
        return _add_record_to_zonefile(
            text, zone_name="example.test", fqdn="www.example.test", ip=ip, record_type="A"
        )

    def test_second_record_keeps_the_ttl_and_comment_of_the_first(self) -> None:
        new = self._add(_ZONE_WITH_TTL_AND_COMMENT)
        old_lines = _ZONE_WITH_TTL_AND_COMMENT.splitlines()
        new_lines = new.splitlines()
        # Only the serial line changed, and one line was added at the end.
        assert len(new_lines) == len(old_lines) + 1
        changed = [i for i, line in enumerate(old_lines) if new_lines[i] != line]
        assert changed == [2]
        assert new_lines[2] == "    2026051802 ; serial"
        assert "www 300 IN A 198.51.100.2 ; first address" in new_lines
        assert "; web front end, kept by the web team" in new_lines
        assert new_lines[-1] == "www.example.test. 300 IN A 198.51.100.9"
        zone = dns.zone.from_text(new, origin="example.test.", relativize=False)
        rds = zone.find_rdataset("www.example.test.", dns.rdatatype.A)
        assert rds.ttl == 300
        assert {r.to_text() for r in rds} == {"198.51.100.2", "198.51.100.9"}

    def test_a_new_name_gets_the_default_ttl(self) -> None:
        new = _add_record_to_zonefile(
            _ZONE_WITH_TTL_AND_COMMENT,
            zone_name="example.test",
            fqdn="api.example.test",
            ip="198.51.100.7",
            record_type="A",
        )
        assert new.endswith("api.example.test. 3600 IN A 198.51.100.7\n")

    def test_an_existing_record_only_raises_the_serial(self) -> None:
        new = self._add(_ZONE_WITH_TTL_AND_COMMENT, ip="198.51.100.2")
        assert new == _ZONE_WITH_TTL_AND_COMMENT.replace("2026051801", "2026051802")

    def test_a_file_without_a_last_newline_gets_one_before_the_new_line(self) -> None:
        new = self._add(_ZONE_WITH_TTL_AND_COMMENT.rstrip("\n"))
        assert "; first address\nwww.example.test. 300 IN A 198.51.100.9\n" in new

    def test_a_serial_in_a_comment_or_text_is_not_changed(self) -> None:
        text = (
            _ZONE_WITH_TTL_AND_COMMENT + 'note IN TXT "SOA a b 2026051801"\n; SOA a b 2026051801\n'
        )
        new = self._add(text)
        assert new.count("2026051801") == 2
        assert "    2026051802 ; serial" in new

    @pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
    @pytest.mark.parametrize(("soa", "expected_soa"), _SOA_FORMS.values(), ids=_SOA_FORMS.keys())
    @pytest.mark.parametrize("exact_edit_fails", [False, True], ids=["as-is", "forced-fail"])
    def test_the_exact_edit_or_a_refusal(
        self,
        soa: str,
        expected_soa: str | None,
        eol: str,
        exact_edit_fails: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if exact_edit_fails:
            # The edit lands on the $TTL value, not on the serial: the check must catch it.
            monkeypatch.setattr(ops_record_module, "_soa_serial_span", lambda _text: (5, 10))
        head = "$TTL 86400\n"
        tail = '@   IN NS ns1.example.test.\n;  web  ;;  kept\nwww 300 IN TXT "x" ;x\n'
        before = (head + soa + tail).replace("\n", eol)
        kwargs = {"zone_name": "example.test", "fqdn": "www.example.test", "ip": "2001:db8::9"}
        if exact_edit_fails or expected_soa is None:
            match = "could not prove" if exact_edit_fails else "SOA record written in the usual"
            with pytest.raises(ZoneEditRefusedError, match=match):
                _add_record_to_zonefile(before, record_type="AAAA", **kwargs)
            return
        after = _add_record_to_zonefile(before, record_type="AAAA", **kwargs)
        # Bytes: every line outside the SOA serial stays; one line is added at the end.
        kept = (head + expected_soa + tail).replace("\n", eol)
        sep = "" if eol.endswith("\n") else "\n"
        assert after == kept + sep + "www.example.test. 3600 IN AAAA 2001:db8::9\n"
        # Meaning: the zone before, plus the new record, with the serial raised once.
        expected = dns.zone.from_text(before, origin="example.test.", relativize=False)
        _bump_soa_serial(expected)
        rds = expected.find_rdataset("www.example.test.", dns.rdatatype.AAAA, create=True)
        rds.add(dns.rdata.from_text("IN", "AAAA", "2001:db8::9"), ttl=3600)
        got = dns.zone.from_text(after, origin="example.test.", relativize=False)
        assert got.to_text() == expected.to_text()

    @pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
    async def test_a_type6_soa_is_refused_and_nothing_is_staged(self, eol: str) -> None:
        zone_text = _ZONE_WITH_TTL_AND_COMMENT.replace("@ IN SOA", "@ IN TYPE6").replace("\n", eol)
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(side_effect=[_completed_process(stdout=zone_text)])
        apply_mock = AsyncMock()
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            patch.object(ops_record_module, "atomic_apply", apply_mock),
            pytest.raises(ZoneEditRefusedError) as refused,
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "www.example.test", "ip": "2001:db8::9", "type": "AAAA"},
            )
        # Only the zone file read ran; nothing was staged, so the file stays byte for byte.
        assert sudo_mock.await_count == 1
        apply_mock.assert_not_awaited()
        # What the caller gets: the sentence, in the error and in the extras.
        result = result_connector_error("bind9.record.add", refused.value, 0.0)
        assert "Write the SOA record of this zone in that form" in (result.error or "")
        assert result.extras["exception_message"] == str(refused.value)

    @pytest.mark.parametrize(
        "first_soa",
        [
            "@ IN TYPE6 ns1.example.test. admin.example.test. 42 3600 600 604800 86400\n",
            f"@ IN SOA \\# 58 {_SOA_NAMES_HEX}{_SOA_NUMBERS_HEX}\n",
        ],
        ids=["type6", "generic hex"],
    )
    async def test_a_second_soa_in_another_form_is_refused_and_nothing_is_staged(
        self, first_soa: str
    ) -> None:
        # The same SOA record twice, serial 42: dnspython keeps one of them after a parse.
        soa = "@ IN SOA ns1.example.test. admin.example.test. 42 3600 600 604800 86400\n"
        zone_text = f"$TTL 86400\n{first_soa}{soa}@ IN NS ns1.example.test.\n"
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(side_effect=[_completed_process(stdout=zone_text)])
        apply_mock = AsyncMock()
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            patch.object(ops_record_module, "atomic_apply", apply_mock),
            pytest.raises(ZoneEditRefusedError, match="SOA record written in the usual"),
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "www.example.test", "ip": "2001:db8::9", "type": "AAAA"},
            )
        assert sudo_mock.await_count == 1
        apply_mock.assert_not_awaited()

    async def test_the_handler_stages_the_kept_records(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            side_effect=[
                _completed_process(stdout=_ZONE_WITH_TTL_AND_COMMENT),
                _completed_process(
                    stdout=(
                        "===STATE_BEFORE_BEGIN===\nold\n===STATE_BEFORE_END===\n"
                        "===STATE_AFTER_BEGIN===\nnew\n===STATE_AFTER_END===\n"
                        "===SUCCESS===\n"
                    )
                ),
            ]
        )
        staged: list[bytes] = []
        real_apply = ops_record_module.atomic_apply

        async def _capture(*args: Any, **kwargs: Any) -> Any:
            staged.append(kwargs["staged_bytes"])
            return await real_apply(*args, **kwargs)

        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            patch.object(ops_record_module, "atomic_apply", _capture),
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {"fqdn": "www.example.test", "ip": "198.51.100.9", "zone": "example.test"},
            )
        expected = (
            _ZONE_WITH_TTL_AND_COMMENT.replace("2026051801", "2026051802")
            + "www.example.test. 300 IN A 198.51.100.9\n"
        )
        assert staged == [expected.encode("utf-8")]

    def test_an_unquoted_text_that_looks_like_an_soa_is_not_changed(self) -> None:
        # An unquoted TXT before the SOA record, with the serial as its last word.
        text = _ZONE_WITH_TTL_AND_COMMENT.replace(
            "@ IN SOA", "tag IN TXT SOA a b 2026051801\n@ IN SOA"
        )
        new = self._add(text)
        assert "tag IN TXT SOA a b 2026051801\n" in new
        assert "    2026051802 ; serial" in new

    def test_a_serial_with_leading_zeros_goes_up_by_one(self) -> None:
        new = self._add(_ZONE_WITH_TTL_AND_COMMENT.replace("2026051801", "00042"))
        assert "    43 ; serial" in new

    def test_a_name_outside_the_zone_is_refused(self) -> None:
        with pytest.raises(ZoneEditRefusedError, match="not inside the zone"):
            _add_record_to_zonefile(
                _ZONE_WITH_TTL_AND_COMMENT,
                zone_name="example.test",
                fqdn="www.other.test",
                ip="198.51.100.9",
                record_type="A",
            )

    async def test_a_name_outside_the_zone_stages_nothing_with_zone_and_view(self) -> None:
        connector = Bind9Connector()
        run_mock = AsyncMock(return_value=_completed_process(stdout=_MULTIVIEW_CHECKCONF_OUTPUT))
        sudo_mock = AsyncMock(
            side_effect=[
                _completed_process(stdout=_ZONE_WITH_TTL_AND_COMMENT),
                _completed_process(stdout=_SUDO_SUCCESS),
            ]
        )
        with (
            patch.object(connector, "_run_command", run_mock),
            patch.object(connector, "_remote_bash_with_sudo", sudo_mock),
            pytest.raises(ZoneEditRefusedError, match="not inside the zone"),
        ):
            await bind9_record_add(
                connector,
                _TARGET,
                {
                    "fqdn": "www.other.test",
                    "ip": "198.51.100.9",
                    "zone": "example.test",
                    "view": "internal",
                },
            )
        # Only the zonefile read ran; nothing was staged.
        assert sudo_mock.await_count == 1
