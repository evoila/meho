# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the target address guard.

Coverage matrix (per Task acceptance criteria):

* :class:`TargetCreate` rejects ``127.0.0.1``, ``10.0.0.1``,
  ``192.168.1.1``, ``169.254.169.254``, and IPv6 ``::1`` hosts with a
  pydantic :class:`ValidationError` (the FastAPI 422 shape) when the
  allowlist is empty; a public host still validates.
* :class:`TargetUpdate` rejects the same shapes on ``host`` (and
  ``fqdn``); the all-``None`` PATCH body stays valid.
* The connect path (``HttpConnector._http_client``) re-screens the
  **resolved** address: a hostname resolving into private / metadata
  space raises :class:`SsrfBlockedError` before any client is built or
  request issued (resolver monkeypatched — no real DNS).
* ``MEHO_TARGET_SSRF_ALLOWLIST`` exempts CIDR ranges and hostname
  literals at both layers; with the allowlist empty the same target is
  rejected.
* **Screen-what-you-dial** (review B1 hardening): a ``host`` value
  carrying URL structure is screened on the httpx-normalized host the
  transport actually dials — an embedded-port or path-bearing value
  whose dialed host is non-public is rejected at create/update *and*
  connect time; values embedding credentials, a query, or a fragment
  are refused outright; a path-bearing value whose dialed host is
  public still validates (the GitHub ``owner/repo`` host contract).
* CGNAT ``100.64.0.0/10`` is blocked (``not is_global`` posture).
* A host name on the allowlist is looked up too: it admits its other
  private addresses, but an address in a protected range (loopback,
  ``0.0.0.0/8``, link-local, and the ranges in
  ``MEHO_TARGET_SSRF_PROTECTED_RANGES``) is refused at create/update and
  at connect time, with a message that names the range.
* The rejection message never echoes the resolved address (no
  internal-topology oracle) and is excluded from the transport retry
  policy (deterministic verdict).

The suite-wide autouse fixture ``_default_target_ssrf_allowlist``
(``conftest.py``) pins a permissive allowlist + a no-op resolver for the
legacy fixture corpus; every test here explicitly clears / re-pins both,
so the guard is exercised for real.
"""

from __future__ import annotations

import ipaddress
import types
from typing import Any

import httpx
import pytest
import respx
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import ValidationError

from meho_backplane.api.request_validation import request_validation_exception_handler
from meho_backplane.api.v1.targets import _screen_sent_destination
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.adapters.http import (
    HttpConnector,
    SsrfBlockedError,
    _retryable,
)
from meho_backplane.connectors.schemas import (
    FingerprintResult,
    OperationResult,
    ProbeResult,
)
from meho_backplane.targets.schemas import TargetCreate, TargetUpdate
from meho_backplane.targets.ssrf_guard import (
    TARGET_SSRF_ALLOWLIST_ENV,
    TARGET_SSRF_PROTECTED_RANGES_ENV,
    TargetDestinationBlockedError,
    assert_public_destination,
    is_allowlisted,
    screen_and_resolve,
)

from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _admin_token,
    _build_app,
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

# 93.184.216.34 (example.com's long-stable A record) — a public, globally
# routable literal that must always pass the guard.
_PUBLIC_IP = "93.184.216.34"

_NON_PUBLIC_HOSTS = [
    "127.0.0.1",
    "10.0.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.0.1",  # carrier-grade NAT — blocked by the not-is_global posture
    "::1",
]

# Values with URL structure whose httpx-normalized *dialed* host is
# non-public: the guard must screen the normalized host, not the raw
# string (which parses as neither an IP literal nor a resolvable name).
_STRUCTURED_NON_PUBLIC_HOSTS = [
    "10.0.0.1:8443",  # embedded port
    "192.168.1.1/health",  # path suffix
]

# URL structure the guard refuses outright — even around a public
# literal, a target host has no business embedding these components.
_REFUSED_STRUCTURE_HOSTS = [
    "user@" + _PUBLIC_IP,  # userinfo
    _PUBLIC_IP + "?q=1",  # query
    _PUBLIC_IP + "#anchor",  # fragment
]


@pytest.fixture
def _guard_live(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Clear the suite-wide allowlist so the guard runs unexempted."""
    monkeypatch.delenv(TARGET_SSRF_ALLOWLIST_ENV, raising=False)
    monkeypatch.delenv(TARGET_SSRF_PROTECTED_RANGES_ENV, raising=False)
    return monkeypatch


def _patch_resolver(monkeypatch: pytest.MonkeyPatch, *ips: str) -> None:
    """Point the guard's DNS seam at a fixed answer (no real DNS)."""
    addrs = [ipaddress.ip_address(ip) for ip in ips]
    monkeypatch.setattr("meho_backplane.targets.ssrf_guard._resolve_addrs", lambda host: addrs)


def _create_kwargs(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "t1", "product": "vcenter", "host": _PUBLIC_IP}
    body.update(overrides)
    return body


# ---------------------------------------------------------------------------
# Create/update boundary (schema validators)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", _NON_PUBLIC_HOSTS)
def test_target_create_rejects_non_public_host_literal(
    _guard_live: pytest.MonkeyPatch, host: str
) -> None:
    with pytest.raises(ValidationError) as excinfo:
        TargetCreate(**_create_kwargs(host=host))
    assert "not a public address" in str(excinfo.value)


@pytest.mark.parametrize(
    ("host", "reason"),
    [
        (_NON_PUBLIC_HOSTS[0], "target destination is not a public address"),
        (_REFUSED_STRUCTURE_HOSTS[0], "target host must not embed URL structure"),
    ],
)
def test_the_rest_422_keeps_the_destination_reason(
    _guard_live: pytest.MonkeyPatch, host: str, reason: str
) -> None:
    app = _build_app()
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    key = make_rsa_keypair("kid-A")
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = TestClient(app).post(
            "/api/v1/targets",
            json=_create_kwargs(host=host),
            headers={"Authorization": f"Bearer {_admin_token(key)}"},
        )

    assert response.status_code == 422, response.text
    assert host not in response.text
    assert any(reason in error["msg"] for error in response.json()["detail"]), response.text


def test_the_refusal_names_the_env_var_and_the_linux_server_command(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    # The backend does not know its install form. A Linux server admin sets
    # no env var, so the refusal also names meho-host, whose list takes only
    # ranges and addresses and replaces the whole list.
    with pytest.raises(TargetDestinationBlockedError) as excinfo:
        assert_public_destination("10.0.0.1")

    message = str(excinfo.value)
    assert message.startswith("target destination is not a public address")
    assert "MEHO_TARGET_SSRF_ALLOWLIST" in message
    assert "on a Linux server install, add its address range with " in message
    assert "sudo meho-host target-networks <list>, which replaces the whole list" in message


def test_the_rest_422_keeps_the_linux_server_command(_guard_live: pytest.MonkeyPatch) -> None:
    app = _build_app()
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    key = make_rsa_keypair("kid-A")
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = TestClient(app).post(
            "/api/v1/targets",
            json=_create_kwargs(host="10.0.0.1"),
            headers={"Authorization": f"Bearer {_admin_token(key)}"},
        )

    assert response.status_code == 422, response.text
    messages = [error["msg"] for error in response.json()["detail"]]
    assert any(
        "MEHO_TARGET_SSRF_ALLOWLIST" in msg and "sudo meho-host target-networks <list>" in msg
        for msg in messages
    ), response.text


def _screened_update(**fields: Any) -> TargetUpdate:
    """Build a PATCH body, then run the route's screen with a stored row (no port).

    With no port in the body the schema leaves the screen to the route, which
    knows the stored port.
    """
    body = TargetUpdate(**fields)
    _screen_sent_destination(body.model_dump(exclude_unset=True), types.SimpleNamespace(port=None))  # type: ignore[arg-type]
    return body


@pytest.mark.parametrize("host", _NON_PUBLIC_HOSTS)
def test_target_update_rejects_non_public_host_literal(
    _guard_live: pytest.MonkeyPatch, host: str
) -> None:
    with pytest.raises((ValidationError, HTTPException)) as excinfo:
        _screened_update(host=host)
    assert "not a public address" in str(excinfo.value)


def test_target_create_rejects_non_public_fqdn(_guard_live: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(fqdn="169.254.169.254"))


def test_target_create_accepts_public_host(_guard_live: pytest.MonkeyPatch) -> None:
    target = TargetCreate(**_create_kwargs())
    assert target.host == _PUBLIC_IP


def test_target_create_accepts_publicly_resolving_hostname(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_guard_live, _PUBLIC_IP)
    target = TargetCreate(**_create_kwargs(host="vcenter.example.com"))
    assert target.host == "vcenter.example.com"


def test_target_create_rejects_hostname_resolving_private(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """The *resolved* address is screened, not just the stored literal."""
    _patch_resolver(_guard_live, "10.20.30.40")
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(host="benign-looking.example.com"))


def test_rejection_message_does_not_echo_resolved_address(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """No internal-topology oracle: the resolved IP never leaves the guard."""
    _patch_resolver(_guard_live, "10.20.30.40")
    with pytest.raises(TargetDestinationBlockedError) as excinfo:
        assert_public_destination("benign-looking.example.com")
    assert "10.20.30.40" not in str(excinfo.value)
    assert TARGET_SSRF_ALLOWLIST_ENV in str(excinfo.value)


def test_unresolvable_hostname_passes_at_create(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """Fail-open on NXDOMAIN by design — connect re-checks every dispatch."""
    _patch_resolver(_guard_live)  # resolver returns no addresses
    target = TargetCreate(**_create_kwargs(host="vcenter.invalid"))
    assert target.host == "vcenter.invalid"


def test_target_update_all_none_still_valid(_guard_live: pytest.MonkeyPatch) -> None:
    update = TargetUpdate()
    assert update.host is None


# ---------------------------------------------------------------------------
# Screen-what-you-dial: values carrying URL structure (review B1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", _STRUCTURED_NON_PUBLIC_HOSTS + _REFUSED_STRUCTURE_HOSTS)
def test_target_create_rejects_host_with_url_structure(
    _guard_live: pytest.MonkeyPatch, host: str
) -> None:
    """The screened host equals the dialed host — URL structure cannot
    make a non-public destination read as unresolvable."""
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(host=host))


@pytest.mark.parametrize("host", _STRUCTURED_NON_PUBLIC_HOSTS + _REFUSED_STRUCTURE_HOSTS)
def test_target_update_rejects_host_with_url_structure(
    _guard_live: pytest.MonkeyPatch, host: str
) -> None:
    with pytest.raises((ValidationError, HTTPException)):
        _screened_update(host=host)


def test_target_create_rejects_fqdn_with_url_structure(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(fqdn="10.0.0.1:8443"))


def test_path_bearing_host_screens_its_dialed_host(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """A path-bearing value is reduced to the host it dials, then screened.

    The GitHub connector documents ``owner/repo`` /
    ``api.github.com/repos/owner/repo`` ``host`` shapes as an
    operator-facing contract, so path structure alone is not refused —
    but the dialed host is screened exactly like a bare value: public
    passes, non-public rejects.
    """
    _patch_resolver(_guard_live, _PUBLIC_IP)
    target = TargetCreate(**_create_kwargs(host="api.example.com/repos/acme/demo"))
    assert target.host == "api.example.com/repos/acme/demo"
    _patch_resolver(_guard_live, "10.20.30.40")
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(host="api.example.com/repos/acme/demo"))


def test_refused_structure_is_rejected_before_allowlist(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """Credentials/query/fragment in a host are refused unconditionally —
    the allowlist exempts address ranges, never URL structure."""
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "0.0.0.0/0,::/0")
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(host="user@" + _PUBLIC_IP))


# ---------------------------------------------------------------------------
# Allowlist override (env-driven)
# ---------------------------------------------------------------------------


def test_allowlist_cidr_permits_otherwise_blocked_range(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "10.0.0.0/8")
    target = TargetCreate(**_create_kwargs(host="10.0.0.1"))
    assert target.host == "10.0.0.1"
    # The exemption is range-scoped, not a global off-switch.
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(host="192.168.1.1"))


def test_empty_allowlist_rejects_same_target(_guard_live: pytest.MonkeyPatch) -> None:
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "")
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(host="10.0.0.1"))


def test_allowlist_hostname_entry_permits_private_resolution(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_guard_live, "10.20.30.40")
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "vcenter.example.test")
    target = TargetCreate(**_create_kwargs(host="vcenter.example.test"))
    assert target.host == "vcenter.example.test"
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(host="other.lab.internal"))


def test_allowlist_bare_ip_entry(_guard_live: pytest.MonkeyPatch) -> None:
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "192.168.7.10")
    TargetCreate(**_create_kwargs(host="192.168.7.10"))
    with pytest.raises(ValidationError):
        TargetCreate(**_create_kwargs(host="192.168.7.11"))


def test_is_allowlisted_matches_only_exact_entries(_guard_live: pytest.MonkeyPatch) -> None:
    """``is_allowlisted`` matches exact names and single-IP entries, with no DNS (#3573)."""
    _patch_resolver(_guard_live, "10.20.30.40")
    _guard_live.setenv(
        TARGET_SSRF_ALLOWLIST_ENV,
        "10.0.0.0/8,192.168.7.10,192.168.7.20/32,fd00::10/128,Docs.Corpus.Internal.",
    )
    # Single-address entries: bare IP, /32, and IPv6 /128.
    assert is_allowlisted("192.168.7.10")
    assert is_allowlisted("192.168.7.20")
    assert is_allowlisted("fd00::10")
    assert is_allowlisted("docs.corpus.internal")
    assert is_allowlisted("docs.corpus.internal.")
    # A name that only resolves into an allowlisted range is not named.
    assert not is_allowlisted("other.corpus.internal")
    # An IP that only falls inside a wider listed range is not an exact entry.
    assert not is_allowlisted("10.20.30.40")
    assert not is_allowlisted("10.0.0.0")
    assert not is_allowlisted("192.168.1.1")
    assert not is_allowlisted(_PUBLIC_IP)
    assert not is_allowlisted("")


def test_is_allowlisted_false_when_allowlist_unset(_guard_live: pytest.MonkeyPatch) -> None:
    assert not is_allowlisted("10.20.30.40")
    assert not is_allowlisted("docs.corpus.internal")


def test_malformed_allowlist_cidr_fails_loud(_guard_live: pytest.MonkeyPatch) -> None:
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "10.0.0.0/99")
    with pytest.raises((ValidationError, ValueError)) as excinfo:
        TargetCreate(**_create_kwargs(host="10.0.0.1"))
    assert TARGET_SSRF_ALLOWLIST_ENV in str(excinfo.value)


# ---------------------------------------------------------------------------
# A listed host name is looked up, and never admits a protected range
# ---------------------------------------------------------------------------

_LISTED_NAME = "vcenter.example.test"
# The pod range and the service range of the cluster MEHO runs in.
_CLUSTER_RANGES = "10.42.0.0/16,10.43.0.0/16"
# The label of the n-th entry of the setting in a refusal.
_ENTRY_1 = f"entry 1 of {TARGET_SSRF_PROTECTED_RANGES_ENV}"
_ENTRY_2 = f"entry 2 of {TARGET_SSRF_PROTECTED_RANGES_ENV}"


@pytest.fixture
def _listed_name(_guard_live: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """List one host name, and give MEHO the ranges of its own cluster."""
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, _LISTED_NAME)
    _guard_live.setenv(TARGET_SSRF_PROTECTED_RANGES_ENV, _CLUSTER_RANGES)
    return _guard_live


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        ("127.0.0.1", "the protected range 127.0.0.0/8 (loopback)"),
        ("::1", "a protected address (loopback)"),
        ("0.0.0.0", "the protected range 0.0.0.0/8 (this host)"),
        ("::", "a protected address (this host)"),
        ("169.254.169.254", "the protected range 169.254.0.0/16 (link-local)"),
        ("fe80::1", "the protected range fe80::/10 (link-local)"),
        # An IPv4-mapped IPv6 answer reaches the IPv4 address it carries.
        ("::ffff:127.0.0.1", "the protected range 127.0.0.0/8 (loopback)"),
        ("::ffff:10.43.0.10", f"the protected range 10.43.0.0/16 ({_ENTRY_2})"),
        ("10.42.7.9", f"the protected range 10.42.0.0/16 ({_ENTRY_1})"),
        ("10.43.0.10", f"the protected range 10.43.0.0/16 ({_ENTRY_2})"),
    ],
)
def test_listed_name_pointing_into_a_protected_range_is_refused_at_registration(
    _listed_name: pytest.MonkeyPatch, answer: str, named: str
) -> None:
    _patch_resolver(_listed_name, answer)

    with pytest.raises(ValidationError) as excinfo:
        TargetCreate(**_create_kwargs(host=_LISTED_NAME))

    assert f"points to {named};" in str(excinfo.value)


@pytest.mark.parametrize("host", [_LISTED_NAME, "VCenter.Example.Test.", f"{_LISTED_NAME}/sdk"])
def test_every_spelling_of_a_listed_name_is_checked(
    _listed_name: pytest.MonkeyPatch, host: str
) -> None:
    _patch_resolver(_listed_name, "10.43.0.10")

    with pytest.raises(TargetDestinationBlockedError, match=r"protected range 10\.43\.0\.0/16"):
        assert_public_destination(host)


@pytest.mark.parametrize("answer", ["169.254.169.254", "10.43.0.10"])
def test_refusal_of_a_listed_name_names_the_range_not_the_address(
    _listed_name: pytest.MonkeyPatch, answer: str
) -> None:
    _patch_resolver(_listed_name, answer)

    with pytest.raises(TargetDestinationBlockedError) as excinfo:
        assert_public_destination(_LISTED_NAME)

    assert answer not in str(excinfo.value)
    assert TARGET_SSRF_ALLOWLIST_ENV in str(excinfo.value)


def test_one_protected_answer_refuses_the_whole_listed_name(
    _listed_name: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_listed_name, "10.20.30.40", "10.43.0.10")

    with pytest.raises(TargetDestinationBlockedError, match=r"protected range 10\.43\.0\.0/16"):
        screen_and_resolve(_LISTED_NAME)


def test_listed_name_admits_its_other_private_addresses(
    _listed_name: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_listed_name, "10.20.30.40", "192.168.7.10", "fd00::5")

    target = TargetCreate(**_create_kwargs(host=_LISTED_NAME))

    assert target.host == _LISTED_NAME
    # The connection gets the checked addresses, not the name.
    assert screen_and_resolve(_LISTED_NAME) == ["10.20.30.40", "192.168.7.10", "fd00::5"]


def test_listed_name_with_a_port_is_checked_on_that_port(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, f"{_LISTED_NAME}:8443")
    _patch_resolver(_guard_live, "10.20.30.40")
    assert screen_and_resolve(_LISTED_NAME, 8443) == ["10.20.30.40"]

    _patch_resolver(_guard_live, "127.0.0.1")
    with pytest.raises(TargetDestinationBlockedError, match=r"127\.0\.0\.0/8 \(loopback\)"):
        screen_and_resolve(_LISTED_NAME, 8443)


def test_without_the_setting_only_the_fixed_ranges_are_protected(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, _LISTED_NAME)
    _patch_resolver(_guard_live, "10.43.0.10")
    assert screen_and_resolve(_LISTED_NAME) == ["10.43.0.10"]

    _patch_resolver(_guard_live, "169.254.169.254")
    with pytest.raises(TargetDestinationBlockedError, match="link-local"):
        screen_and_resolve(_LISTED_NAME)


def test_a_single_address_can_be_protected(_guard_live: pytest.MonkeyPatch) -> None:
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, _LISTED_NAME)
    _guard_live.setenv(TARGET_SSRF_PROTECTED_RANGES_ENV, " 10.42.0.5 ,, ")
    _patch_resolver(_guard_live, "10.42.0.6")
    assert screen_and_resolve(_LISTED_NAME) == ["10.42.0.6"]

    _patch_resolver(_guard_live, "10.42.0.5")
    with pytest.raises(TargetDestinationBlockedError) as excinfo:
        screen_and_resolve(_LISTED_NAME)
    assert f"points to a protected address ({_ENTRY_1});" in str(excinfo.value)


@pytest.mark.parametrize(
    ("protected", "answer", "label"),
    [
        ("10.44.0.5", "10.44.0.5", _ENTRY_1),
        ("10.44.0.0/16,10.45.0.9/32", "10.45.0.9", _ENTRY_2),
        ("fd00::5", "fd00::5", _ENTRY_1),
        ("fd00::/64,fd01::9/128", "fd01::9", _ENTRY_2),
        ("", "::1", "loopback"),
        ("", "::", "this host"),
    ],
)
def test_refusal_omits_the_address_of_a_one_address_range(
    _guard_live: pytest.MonkeyPatch, protected: str, answer: str, label: str
) -> None:
    # The network of a one-address range is the DNS answer itself, so the
    # refusal names it only by its label or its entry number.
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, _LISTED_NAME)
    _guard_live.setenv(TARGET_SSRF_PROTECTED_RANGES_ENV, protected)
    _patch_resolver(_guard_live, answer)

    with pytest.raises(ValidationError) as excinfo:
        TargetCreate(**_create_kwargs(host=_LISTED_NAME))

    message = str(excinfo.value)
    assert f"points to a protected address ({label});" in message
    assert answer not in message


def test_a_name_that_is_not_listed_keeps_its_refusal(_listed_name: pytest.MonkeyPatch) -> None:
    _patch_resolver(_listed_name, "10.20.30.40")

    with pytest.raises(TargetDestinationBlockedError, match="not a public address"):
        screen_and_resolve("other.example.test")


# A protected address that the list admits as a range (10.43.0.10) or that is
# public (93.184.216.34 in a protected public range).
_ADMITTED_ELSEWHERE = ["10.43.0.10", _PUBLIC_IP]


@pytest.fixture
def _protected_but_admitted(_guard_live: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """A listed range and a protected public range overlap the protected ranges."""
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, f"10.43.0.0/16,{_LISTED_NAME}")
    _guard_live.setenv(TARGET_SSRF_PROTECTED_RANGES_ENV, f"{_CLUSTER_RANGES},93.184.216.0/24")
    return _guard_live


@pytest.mark.parametrize("answer", _ADMITTED_ELSEWHERE)
def test_protected_check_of_a_listed_name_comes_before_the_list_and_the_internet(
    _protected_but_admitted: pytest.MonkeyPatch, answer: str
) -> None:
    _patch_resolver(_protected_but_admitted, answer)

    with pytest.raises(ValidationError, match="protected range"):
        TargetCreate(**_create_kwargs(host=_LISTED_NAME))
    with pytest.raises(TargetDestinationBlockedError, match="protected range"):
        screen_and_resolve(_LISTED_NAME)


@pytest.mark.parametrize("answer", _ADMITTED_ELSEWHERE)
def test_address_entries_and_unlisted_names_keep_the_old_rules(
    _protected_but_admitted: pytest.MonkeyPatch, answer: str
) -> None:
    # The listed range admits 10.43.0.10, and a public address passes, for an
    # address entered directly and for a name that is not listed.
    _patch_resolver(_protected_but_admitted, answer)

    assert TargetCreate(**_create_kwargs(host=answer)).host == answer
    assert TargetCreate(**_create_kwargs(host="other.example.test")).host == "other.example.test"
    assert screen_and_resolve("other.example.test") == [answer]


def test_a_listed_name_that_does_not_resolve_passes_at_registration(
    _listed_name: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_listed_name)

    assert TargetCreate(**_create_kwargs(host=_LISTED_NAME)).host == _LISTED_NAME
    assert screen_and_resolve(_LISTED_NAME) is None


@pytest.mark.parametrize(
    "value", ["10.42.0.0/33", "cluster.local", "10.42.0.0/16:443", "10.42.0.0/16 10.43.0.0/16"]
)
def test_malformed_protected_range_fails_loud(_guard_live: pytest.MonkeyPatch, value: str) -> None:
    _guard_live.setenv(TARGET_SSRF_PROTECTED_RANGES_ENV, value)

    with pytest.raises(ValueError, match=TARGET_SSRF_PROTECTED_RANGES_ENV) as excinfo:
        assert_public_destination(_PUBLIC_IP)

    assert not isinstance(excinfo.value, TargetDestinationBlockedError)


# ---------------------------------------------------------------------------
# Connect path (HttpConnector._http_client)
# ---------------------------------------------------------------------------


class _GuardProbeConnector(HttpConnector):
    """Minimal concrete subclass — overrides auth_headers + ABC methods."""

    product = "test-ssrf"

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        return {}

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
        raise NotImplementedError


def _make_target(host: str) -> Any:
    return types.SimpleNamespace(
        name="ssrf-target",
        host=host,
        port=443,
        id="11111111-1111-1111-1111-111111111111",
        tenant_id="00000000-0000-0000-0000-000000000000",
        auth_model="impersonation",
        verify_tls=True,
        tls_ca_pin=None,
        tls_server_name=None,
    )


def _make_operator() -> Operator:
    from uuid import UUID

    return Operator(
        sub="test-operator",
        name=None,
        email=None,
        raw_jwt="",
        tenant_id=UUID(int=0),
        tenant_role=TenantRole.OPERATOR,
    )


async def test_connect_refuses_hostname_resolving_private(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """Resolved-IP re-check at dispatch: refused before any client exists."""
    _patch_resolver(_guard_live, "10.20.30.40")
    connector = _GuardProbeConnector()
    with pytest.raises(SsrfBlockedError):
        await connector._http_client(_make_target("benign-looking.example.com"))
    assert connector._clients == {}


async def test_connect_refuses_metadata_resolution_and_issues_no_request(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_guard_live, "169.254.169.254")
    connector = _GuardProbeConnector()
    with respx.mock(assert_all_called=False) as router:
        route = router.get("https://metadata.example.com/api").respond(200, json={})
        with pytest.raises(SsrfBlockedError):
            await connector._request_json(
                _make_target("metadata.example.com"),
                "GET",
                "/api",
                operator=_make_operator(),
            )
    assert route.call_count == 0
    assert connector._clients == {}


async def test_connect_refuses_private_ip_literal(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    connector = _GuardProbeConnector()
    with pytest.raises(SsrfBlockedError):
        await connector._http_client(_make_target("10.0.0.7"))
    assert connector._clients == {}


async def test_connect_allowlist_permits_and_builds_client(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_guard_live, "169.254.169.254")
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "169.254.0.0/16")
    connector = _GuardProbeConnector()
    try:
        client = await connector._http_client(_make_target("metadata.example.com"))
        assert isinstance(client, httpx.AsyncClient)
        assert len(connector._clients) == 1
    finally:
        await connector.aclose()


async def test_connect_refuses_a_listed_name_pointing_into_a_protected_range(
    _listed_name: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_listed_name, "169.254.169.254")
    connector = _GuardProbeConnector()
    with pytest.raises(SsrfBlockedError, match=r"169\.254\.0\.0/16 \(link-local\)"):
        await connector._http_client(_make_target(_LISTED_NAME))
    assert connector._clients == {}


@pytest.mark.parametrize("answer", _ADMITTED_ELSEWHERE)
async def test_connect_checks_a_listed_name_against_protected_ranges_first(
    _protected_but_admitted: pytest.MonkeyPatch, answer: str
) -> None:
    _patch_resolver(_protected_but_admitted, answer)
    connector = _GuardProbeConnector()
    try:
        with pytest.raises(SsrfBlockedError, match="protected range"):
            await connector._http_client(_make_target(_LISTED_NAME))
        assert connector._clients == {}
        # The same answer through a name that is not listed keeps the old rules.
        client = await connector._http_client(_make_target("other.example.test"))
        assert isinstance(client, httpx.AsyncClient)
    finally:
        await connector.aclose()


async def test_connect_admits_a_listed_name_with_another_private_address(
    _listed_name: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_listed_name, "10.20.30.40")
    connector = _GuardProbeConnector()
    try:
        client = await connector._http_client(_make_target(_LISTED_NAME))
        assert isinstance(client, httpx.AsyncClient)
    finally:
        await connector.aclose()


async def test_connect_recheck_catches_post_create_rebind(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """A hostname that was public (or unresolvable) at create time is
    still refused the moment its DNS answer moves into private space."""
    _patch_resolver(_guard_live, _PUBLIC_IP)
    connector = _GuardProbeConnector()
    target = _make_target("rebinding.example.com")
    try:
        await connector._http_client(target)  # public answer: client pooled
        _patch_resolver(_guard_live, "10.20.30.40")  # DNS now rebinds
        with pytest.raises(SsrfBlockedError):
            await connector._http_client(target)
    finally:
        await connector.aclose()


async def test_connect_refuses_host_with_embedded_port_dialing_non_public(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """Connect-layer screen-what-you-dial (review B1): a stored value
    with URL structure — e.g. a legacy row that predates the guard — is
    screened on its normalized dial host, deterministically (no DNS)."""
    connector = _GuardProbeConnector()
    with pytest.raises(SsrfBlockedError):
        await connector._http_client(_make_target("10.0.0.1:8443"))
    assert connector._clients == {}


async def test_connect_refuses_path_bearing_host_resolving_non_public(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_guard_live, "10.20.30.40")
    connector = _GuardProbeConnector()
    with pytest.raises(SsrfBlockedError):
        await connector._http_client(_make_target("svc.example.com/api"))
    assert connector._clients == {}


async def test_connect_refuses_host_with_refused_structure(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    """Credentials in a stored host are refused at connect even when the
    dialed host itself is public."""
    connector = _GuardProbeConnector()
    with pytest.raises(SsrfBlockedError):
        await connector._http_client(_make_target("user@" + _PUBLIC_IP))
    assert connector._clients == {}


# ---------------------------------------------------------------------------
# Error taxonomy
# ---------------------------------------------------------------------------


def test_ssrf_blocked_error_is_connect_error_but_not_retryable() -> None:
    err = SsrfBlockedError("blocked")
    assert isinstance(err, httpx.ConnectError)
    assert _retryable(err) is False


# ---------------------------------------------------------------------------
# screen_and_resolve — the address-returning arm the pinning transport uses
# ---------------------------------------------------------------------------


def test_screen_and_resolve_returns_public_ip_literal(_guard_live: pytest.MonkeyPatch) -> None:
    assert screen_and_resolve(_PUBLIC_IP) == [_PUBLIC_IP]


def test_screen_and_resolve_returns_resolved_addresses(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_guard_live, _PUBLIC_IP, "93.184.216.35")
    assert screen_and_resolve("public.example.com") == [_PUBLIC_IP, "93.184.216.35"]


def test_screen_and_resolve_empty_host_is_passthrough(_guard_live: pytest.MonkeyPatch) -> None:
    assert screen_and_resolve("   ") is None


def test_screen_and_resolve_unresolvable_is_passthrough(_guard_live: pytest.MonkeyPatch) -> None:
    _patch_resolver(_guard_live)  # resolves to nothing
    assert screen_and_resolve("nowhere.invalid") is None


def test_screen_and_resolve_allowlisted_hostname_returns_its_checked_addresses(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    # A listed name is resolved like any other name, so the pin dials the
    # checked address, never the name.
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "vcenter.example.test")
    _patch_resolver(_guard_live, "10.0.0.5")
    assert screen_and_resolve("vcenter.example.test") == ["10.0.0.5"]


@pytest.mark.parametrize("host", _NON_PUBLIC_HOSTS)
def test_screen_and_resolve_rejects_non_public_literal(
    host: str, _guard_live: pytest.MonkeyPatch
) -> None:
    with pytest.raises(TargetDestinationBlockedError):
        screen_and_resolve(host)


def test_screen_and_resolve_rejects_hostname_resolving_private(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(_guard_live, "10.0.0.7")
    with pytest.raises(TargetDestinationBlockedError):
        screen_and_resolve("benign.example.com")


def test_screen_and_resolve_cidr_allowlist_returns_the_address(
    _guard_live: pytest.MonkeyPatch,
) -> None:
    # An allowlisted CIDR permits an otherwise-blocked resolved address,
    # and the pin gets that address to dial.
    _guard_live.setenv(TARGET_SSRF_ALLOWLIST_ENV, "10.0.0.0/8")
    _patch_resolver(_guard_live, "10.0.0.9")
    assert screen_and_resolve("appliance.example.com") == ["10.0.0.9"]


@pytest.mark.parametrize(
    "host",
    _NON_PUBLIC_HOSTS + _STRUCTURED_NON_PUBLIC_HOSTS + _REFUSED_STRUCTURE_HOSTS,
)
def test_screen_and_resolve_matches_assert_public_destination_rejections(
    host: str, _guard_live: pytest.MonkeyPatch
) -> None:
    """The address-returning arm rejects exactly where the assert-only arm does.

    Both entry points share ``_screen``; this pins that they can never
    diverge on which destinations they refuse (blocked literals, blocked
    dialed hosts behind URL structure, and refused structure alike).
    """
    _patch_resolver(_guard_live, "10.0.0.7")
    assert_raised = False
    try:
        assert_public_destination(host)
    except TargetDestinationBlockedError:
        assert_raised = True
    screen_raised = False
    try:
        screen_and_resolve(host)
    except TargetDestinationBlockedError:
        screen_raised = True
    assert assert_raised is screen_raised is True
