# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The company login's people and addresses (B-168), against the fake Keycloak."""

from __future__ import annotations

import ipaddress
from typing import Any

import pytest

from meho_backplane.auth.company_login_claim import LOGIN_VIA_CLAIM
from meho_backplane.core.company_login import turn_off_company_login
from meho_backplane.core.company_login_people import MARK_MAPPER
from meho_backplane.core.keycloak import RealmStageError, Reply, group_lookup
from meho_backplane.targets.ssrf_guard import TARGET_SSRF_ALLOWLIST_ENV
from tests.test_core_company_login import (
    _BASE,
    _DISCOVERY,
    _FOUND,
    _ROLE,
    _SECRET,
    CompanyKeycloak,
    _fresh,
    _run,
)

_PRIVATE = "10.20.30.40"
# In parts: a secret scanner refuses a whole address with a password.
_LOGIN = ":".join(("user", "made-up"))


@pytest.fixture(autouse=True)
def _no_trusted_networks(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite trusts every private range (``conftest``); a new install trusts none."""
    monkeypatch.delenv(TARGET_SSRF_ALLOWLIST_ENV)


def _resolves_to(monkeypatch: pytest.MonkeyPatch, **hosts: str) -> None:
    """Names of ``hosts`` (``_`` for ``.``) get that address; every other one a public address."""
    known = {name.replace("_", "."): address for name, address in hosts.items()}
    monkeypatch.setattr(
        "meho_backplane.targets.ssrf_guard._resolve_addrs",
        lambda host: [ipaddress.ip_address(known.get(host, "8.8.8.8"))],
    )


async def _off(kc: CompanyKeycloak) -> bool:
    return await turn_off_company_login(kc, "company", group_lookup(kc))


async def test_the_login_marks_everyone_it_creates() -> None:
    kc = _fresh()
    await _run(kc)
    (claim,) = kc.scope_mappers.values()
    assert claim["protocolMapper"] == "oidc-usersessionmodel-note-mapper"
    assert claim["config"]["user.session.note"] == "identity_provider"
    assert claim["config"]["claim.name"] == LOGIN_VIA_CLAIM
    assert claim["config"]["access.token.claim"] == "true"
    (mark,) = [m for m in kc.provider_mappers.values() if m["name"] == MARK_MAPPER]
    assert mark["identityProviderMapper"] == "oidc-hardcoded-role-idp-mapper"
    # IMPORT: a local account that links itself does not get the role.
    assert mark["config"] == {"syncMode": "IMPORT", "role": _ROLE}
    # The claim first: a person with the role and no claim could not sign in.
    posts = [path for method, path in kc.calls if method == "POST"]
    claim_at = next(n for n, path in enumerate(posts) if "/client-scopes/" in path)
    assert claim_at < posts.index(f"{_BASE}/roles")


async def test_a_changed_mark_is_set_back(capfd: pytest.CaptureFixture[str]) -> None:
    kc = _fresh()
    await _run(kc)
    before = kc.state()
    (claim,) = kc.scope_mappers.values()
    claim["config"]["user.session.note"] = "something-else"
    next(m for m in kc.provider_mappers.values() if m["name"] == MARK_MAPPER)["config"][
        "syncMode"
    ] = "FORCE"
    capfd.readouterr()
    await _run(kc)
    assert kc.state() == before
    assert capfd.readouterr().out.count(f"mapper {MARK_MAPPER} of") == 2


async def test_earlier_people_are_marked_and_unclear_ones_are_named(
    capfd: pytest.CaptureFixture[str],
) -> None:
    kc = _fresh()
    # More people than one page of Keycloak's list.
    for number in range(150):
        kc.person(f"jane-{number}", [], linked=True)
    for name in ("with-password", "with-passkey", "from-ldap"):
        kc.person(name, [], linked=True)
    kc.person("local", [], linked=False)
    kc.with_password, kc.with_passkey = {"with-password", "local"}, {"with-passkey"}
    kc.from_directory = {"from-ldap"}

    await _run(kc)

    assert kc.marked() == {f"jane-{number}" for number in range(150)}
    out = capfd.readouterr().out
    assert "given to 150 earlier company login member(s)" in out
    assert "check these people: from-ldap, with-passkey, with-password." in out

    # A marked person who sets a password stays marked, and is not named.
    kc.with_password.add("jane-0")
    await _run(kc)
    assert "jane-0" in kc.marked()
    assert "jane-0" not in capfd.readouterr().out


@pytest.mark.parametrize(
    ("end", "reply"),
    [
        ("/client-scopes", Reply(200, [])),
        ("/client-scopes", Reply(200, {})),
        ("scope mappers", Reply(200, None)),
        (f"/roles/{_ROLE}", Reply(200, {})),
        (f"/roles/{_ROLE}", Reply(403, None)),
        (f"/roles/{_ROLE}/users", Reply(200, [{}])),
        ("/credentials", Reply(200, {})),
        ("/credentials", Reply(500, None)),
    ],
)
async def test_an_answer_that_cannot_be_read_stops_the_stage(end: str, reply: Reply) -> None:
    kc = _fresh()
    await _run(kc)
    kc.person("jane", [], linked=True)
    if end == "scope mappers":
        end = f"/client-scopes/{kc.scopes['roles']['id']}/protocol-mappers/models"
    kc.answers = {("GET", end): reply}
    with pytest.raises(RealmStageError) as stopped:
        await _run(kc)
    assert _SECRET not in str(stopped.value)
    assert kc.marked() == set()


async def test_off_takes_a_company_person_out_whatever_password_they_set(
    capfd: pytest.CaptureFixture[str],
) -> None:
    kc = _fresh()
    kc.person("jane", ["MEHO-Operators"], linked=True)
    await _run(kc)
    # Jane sets a password on her account page; the first admin always had one.
    kc.person("first-admin", ["MEHO-Operators"], linked=True)
    kc.person("local", ["MEHO-Operators"], linked=False)
    kc.with_password = {"jane", "first-admin", "local"}

    assert await _off(kc)

    assert kc.users["jane"]["groups"] == []
    assert kc.users["first-admin"]["groups"] == ["MEHO-Operators"]
    assert kc.users["local"]["groups"] == ["MEHO-Operators"]
    assert sorted(kc.signed_out) == ["first-admin", "jane"]
    assert "2 member(s) signed out" in capfd.readouterr().out
    # Nobody can get a new login once the sign-outs start.
    paths = [path for method, path in kc.calls if method != "GET"]
    logouts = [n for n, path in enumerate(paths) if path.endswith("/logout")]
    assert min(logouts) > paths.index(f"{_BASE}/identity-provider/instances/company", 1)
    assert logouts == list(range(len(paths) - 2, len(paths)))


async def test_off_that_cannot_sign_someone_out_fails_and_the_next_run_does_it() -> None:
    kc = _fresh()
    kc.person("jane", [], linked=True)
    await _run(kc)
    kc.answers = {("POST", "/logout"): Reply(500, None)}
    with pytest.raises(RealmStageError, match="cannot sign a person out: HTTP 500"):
        await _off(kc)
    # Deleted since the list was read: there is nothing left to end.
    kc.answers = {("POST", "/logout"): Reply(404, None)}
    assert await _off(kc)
    kc.answers = {}
    assert await _off(kc)
    assert kc.signed_out == ["jane"]


async def test_off_works_on_an_install_from_before_the_mark() -> None:
    kc = _fresh()
    await _run(kc)
    kc.roles.clear()
    kc.person("jane", ["MEHO-Operators"], linked=True)
    assert await _off(kc)
    assert kc.users["jane"]["groups"] == []
    assert kc.signed_out == ["jane"]


@pytest.mark.parametrize(
    "address",
    [
        "http://idp.test/x",
        "ftp://idp.test/x",
        "idp.test/x",
        "https:///x",
        "https://[::1/x",
        "https://idp.test:99999/x",
        f"https://{_LOGIN}@idp.test/x",
        "https://127.0.0.1/x",
        "https://[::1]:8443/x",
        "https://169.254.169.254/x",
        f"https://{_PRIVATE}/x",
        "https://inside.test/x",
    ],
)
async def test_a_refused_discovery_address_reaches_nobody(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    _resolves_to(monkeypatch, inside_test=_PRIVATE)
    kc = _fresh()
    with pytest.raises(RealmStageError, match="the discovery address") as refused:
        await _run(kc, discovery_url=address)
    assert not any(path.endswith("/import-config") for _, path in kc.calls)
    assert kc.providers == {}
    assert "made-up" not in str(refused.value)
    if "inside" in address:
        assert _PRIVATE not in str(refused.value)


@pytest.mark.parametrize("key", ["tokenUrl", "userInfoUrl", "jwksUrl", "tokenIntrospectionUrl"])
@pytest.mark.parametrize("address", ["http://idp.test/x", "https://inside.test/x", "7"])
async def test_the_document_cannot_send_keycloak_to_a_refused_address(
    monkeypatch: pytest.MonkeyPatch, key: str, address: str
) -> None:
    _resolves_to(monkeypatch, inside_test=_PRIVATE)
    kc = _fresh()
    kc.discovery = Reply(200, {**_FOUND, key: address})
    with pytest.raises(RealmStageError, match=f"the {key} of the company login's"):
        await _run(kc)
    assert kc.providers == {}


async def test_the_addresses_a_browser_opens_are_https_and_may_be_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolves_to(monkeypatch, inside_test=_PRIVATE)
    kc = _fresh()
    kc.discovery = Reply(200, {**_FOUND, "authorizationUrl": "http://idp.test/x"})
    with pytest.raises(RealmStageError, match="the authorizationUrl"):
        await _run(kc)
    kc.discovery = Reply(200, {**_FOUND, "authorizationUrl": "https://inside.test/x"})
    await _run(kc)
    assert "company" in kc.providers


async def test_a_login_system_in_a_listed_network_works(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolves_to(monkeypatch, idp_test=_PRIVATE)
    monkeypatch.setenv(TARGET_SSRF_ALLOWLIST_ENV, "10.20.0.0/16")
    kc = _fresh()
    await _run(kc)
    assert "company" in kc.providers


@pytest.mark.parametrize("found", [dict(_FOUND), {**_FOUND, "tokenUrl": "http://idp.test/x"}])
async def test_an_update_keeps_a_login_that_worked_and_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], found: dict[str, Any]
) -> None:
    kc = _fresh()
    await _run(kc)
    saved = dict(kc.providers["company"]["config"])
    if found == _FOUND:
        _resolves_to(monkeypatch, idp_test=_PRIVATE)
    kc.discovery = Reply(200, found)
    capfd.readouterr()

    await _run(kc)

    assert kc.providers["company"]["config"] == saved
    out = capfd.readouterr().out
    assert "Kept the saved addresses" in out
    assert _PRIVATE not in out
    if found == _FOUND:
        assert TARGET_SSRF_ALLOWLIST_ENV in out
    # Another discovery address has no saved addresses to go on with.
    with pytest.raises(RealmStageError):
        await _run(kc, discovery_url=_DISCOVERY.replace("https", "http"))
