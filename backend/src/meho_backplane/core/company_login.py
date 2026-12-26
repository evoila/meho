# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The company login of the built-in core's realm stage (#4592).

When ``coreKeycloak.companyLogin.enabled`` is on, the realm stage of the
``bootstrap`` Job (:mod:`meho_backplane.core.keycloak`) runs
:func:`ensure_company_login` on every install and upgrade. It sets up
Keycloak's identity broker, so people log in on the company login system
and come back with a MEHO token from Keycloak:

* one OpenID Connect identity provider, from the company login's discovery
  document (Keycloak reads it through ``identity-provider/import-config``):
  PKCE S256, signature check with the published keys, sync mode FORCE,
  "trust email" off, Keycloak's default first-login steps;
* one "Advanced Claim to Group" mapper per ``groupMap`` line (sync mode
  FORCE). Mappers this stage made carry the name prefix ``meho-group-``;
  the stage removes those that are no longer listed and never touches
  other mappers. When a line goes away or points at another MEHO group, the
  people the company login put into the old group leave it, because
  Keycloak's FORCE sync fixes a membership only through a mapper that
  still exists. Before it changes any mapper, the stage notes the old
  groups on the provider (config key ``meho.groupCleanup``) and clears the
  note when the people are out, so a run that stops in the middle of the
  cleanup finishes it at the next run;
* the mark on the people the company login creates, so that MEHO refuses a
  Keycloak password they set for themselves
  (:mod:`meho_backplane.core.company_login_people`);
* the company login as the default of the "Identity Provider Redirector"
  step when ``autoRedirect`` is on; that default is removed when it is off.
  This is done on the realm's login flow and, when the realm has it, on
  ``meho approval touch``, the console's own login flow.

A second run with the same inputs changes nothing. Output lines never hold
the client secret, and errors name only Keycloak's HTTP status: Keycloak's own
message could repeat the secret. A reply in another form stops the run.
Every address is HTTPS, and one that Keycloak calls is not private unless the
install allows it (:mod:`meho_backplane.core.company_login_address`).
Details: docs/codebase/core-bootstrap.md.

``meho-host company-login`` (:mod:`meho_backplane.core.company_login_host`)
uses the same steps on a running install, but never goes on with saved
addresses when the company login cannot be read. It has four more steps:
:func:`check_company_login` (the checks alone, nothing is written),
:func:`company_login_lines` (what the login gives now),
:func:`set_company_redirect` and :func:`turn_off_company_login`.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from meho_backplane.core.company_login_address import (
    AddressRefusedError,
    check_discovered,
    check_https,
)
from meho_backplane.core.company_login_people import CompanyPeople
from meho_backplane.core.keycloak_api import (
    REALM,
    Admin,
    RealmStageError,
    Reply,
    WithoutErrorText,
    expect,
    json_object,
    json_objects,
)

__all__ = [
    "CLEANUP_CONFIG_KEY",
    "MAPPER_PREFIX",
    "REDIRECT_CONFIG_ALIAS",
    "ROLES",
    "SECRET_ENV",
    "CompanyLoginPlan",
    "CompanyLoginState",
    "check_company_login",
    "company_login_lines",
    "ensure_company_login",
    "read_company_login",
    "set_company_redirect",
    "turn_off_company_login",
]

SECRET_ENV = "MEHO_COMPANY_LOGIN_CLIENT_SECRET"
MAPPER_PREFIX = "meho-group-"
REDIRECT_CONFIG_ALIAS = "meho-company-login-redirect"
# On the provider: the MEHO groups whose company login members still have
# to leave, as a JSON list of group paths. Set before the mappers change,
# removed when the cleanup is done.
CLEANUP_CONFIG_KEY = "meho.groupCleanup"
# The realm-management roles the Job's account needs on top of manage-clients
# and manage-users. The chart gives them to meho-admin when the company login
# is on; Keycloak applies that at the realm's first start only.
ROLES = ("manage-identity-providers", "manage-realm")
_GROUP_MAPPER = "oidc-advanced-group-idp-mapper"
_REDIRECTOR = "identity-provider-redirector"
_FIRST_LOGIN_FLOW = "first broker login"
# The console's login flow with the passkey touch level (#6213).
TOUCH_FLOW_ALIAS = "meho approval touch"
# The keys Keycloak takes from the discovery document (OIDCIdentityProviderFactory).
_FROM_DISCOVERY = (
    "issuer",
    "authorizationUrl",
    "tokenUrl",
    "userInfoUrl",
    "jwksUrl",
    "useJwksUrl",
    "validateSignature",
    "logoutUrl",
    "tokenIntrospectionUrl",
    "metadataDescriptorUrl",
)
_SECRET_KEY = "clientSecret"

GroupLookup = Callable[[str], Awaitable[str | None]]


class CompanyLoginPlan(BaseModel):
    """``coreKeycloak.companyLogin`` as the chart renders it: no secret here."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    alias: str = Field(default="company", min_length=1)
    display_name: str = "Company login"
    discovery_url: str = ""
    client_id: str = ""
    scopes: str = "openid profile email"
    groups_claim: str = Field(default="groups", min_length=1)
    # Company group name -> MEHO group name.
    group_map: dict[str, str] = Field(default_factory=dict)
    auto_redirect: bool = True


@dataclass(frozen=True)
class CompanyLoginState:
    """The company login as Keycloak has it now."""

    enabled: bool
    discovery_url: str
    client_id: str
    group_map: dict[str, str]
    auto_redirect: bool


def _say(line: str) -> None:
    print(line, flush=True)


def _part(value: object) -> str:
    """*value* as one part of a path."""
    return quote(str(value), safe="")


class _CompanyLogin:
    def __init__(
        self,
        admin: Admin,
        plan: CompanyLoginPlan,
        client_secret: str,
        *,
        saved_addresses: bool = False,
    ) -> None:
        self.admin: Admin = WithoutErrorText(admin)
        self.plan = plan
        self.secret = client_secret
        self.saved_addresses = saved_addresses
        self.base = f"/admin/realms/{REALM}"
        self.idp_url = f"{self.base}/identity-provider/instances/{_part(plan.alias)}"
        self.label = f"identity provider {plan.alias}"
        self.people = CompanyPeople(self.admin, plan.alias)

    async def _current(self) -> dict[str, Any] | None:
        what = f"cannot read {self.label}"
        reply = expect(await self.admin.call("GET", self.idp_url), 200, 404, what=what)
        if reply.status == 404:
            return None
        current = json_object(reply.data, what=what)
        if not isinstance(current.get("enabled"), bool):
            raise RealmStageError(f"{what}: Keycloak does not say whether it is on")
        json_object(current.get("config"), what=f"{what}, its settings")
        return current

    async def _discover(self, current: Mapping[str, Any] | None) -> dict[str, str]:
        """The provider's addresses from the discovery document.

        With ``saved_addresses`` (the ``bootstrap`` Job), when the company
        login cannot be reached but the provider already exists with the
        same discovery address, the saved addresses stay. So
        a ``helm upgrade`` that turns ``autoRedirect`` off still works while
        the company login is down. "Cannot be reached" is an error reply
        from Keycloak or no reply at all, when the request to Keycloak times
        out while Keycloak waits for the company login.

        Every address is checked first
        (:mod:`meho_backplane.core.company_login_address`). The Job goes on with
        the saved addresses here too, so an update does not stop on a company
        login that worked until now; Keycloak then reads nothing new.
        """
        try:
            await check_https(self.plan.discovery_url, "the discovery address")
            found = await self._read_discovery(current)
            await check_discovered(found)
        except AddressRefusedError as exc:
            saved = self._saved(current)
            if saved is None:
                raise RealmStageError(str(exc)) from None
            _say(f"{self.label}: {exc}. Kept the saved addresses")
            return saved
        return found

    def _saved(self, current: Mapping[str, Any] | None) -> dict[str, str] | None:
        """The addresses from an earlier run, for the same discovery address."""
        saved = dict((current or {}).get("config") or {})
        if self.saved_addresses and saved.get("metadataDescriptorUrl") == self.plan.discovery_url:
            return {k: saved[k] for k in _FROM_DISCOVERY if k in saved}
        return None

    async def _read_discovery(self, current: Mapping[str, Any] | None) -> dict[str, str]:
        reply: Reply | None
        try:
            reply = await self.admin.call(
                "POST",
                f"{self.base}/identity-provider/import-config",
                json={
                    "providerId": "oidc",
                    "alias": self.plan.alias,
                    "fromUrl": self.plan.discovery_url,
                },
            )
        except RealmStageError as exc:
            reply = None
            failure = str(exc)
        if reply is not None and reply.status == 200 and isinstance(reply.data, dict):
            found = {k: str(v) for k, v in reply.data.items() if k in _FROM_DISCOVERY and v}
            if found.get("validateSignature") != "true" or not found.get("jwksUrl"):
                raise RealmStageError(
                    f"the company login at {self.plan.discovery_url} publishes no signing keys "
                    "(jwks_uri), so Keycloak cannot check its tokens; give it a signing key "
                    "such as RS256"
                )
            return found
        saved = self._saved(current)
        if saved is not None:
            _say(f"{self.label}: discovery document not readable, kept the saved addresses")
            return saved
        what = f"Keycloak cannot read the discovery document of {self.label}"
        if reply is None:
            raise RealmStageError(f"{what}: {failure}")
        expect(reply, 200, what=what)
        raise RealmStageError(f"the discovery document of {self.label} is not a JSON object")

    def _want(self, discovered: Mapping[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
        top = {
            "alias": self.plan.alias,
            "displayName": self.plan.display_name,
            "providerId": "oidc",
            "enabled": True,
            "trustEmail": False,
            "storeToken": False,
            "linkOnly": False,
            "hideOnLogin": False,
            "firstBrokerLoginFlowAlias": _FIRST_LOGIN_FLOW,
        }
        config = {
            **discovered,
            "clientId": self.plan.client_id,
            "clientAuthMethod": "client_secret_post",
            "defaultScope": self.plan.scopes,
            "pkceEnabled": "true",
            "pkceMethod": "S256",
            "syncMode": "FORCE",
        }
        return top, config

    async def ensure_provider(self) -> None:
        current = await self._current()
        top, config = self._want(await self._discover(current))
        if current is None:
            body = {**top, "config": {**config, _SECRET_KEY: self.secret}}
            expect(
                await self.admin.call(
                    "POST", f"{self.base}/identity-provider/instances", json=body
                ),
                201,
                what=f"cannot create {self.label}",
            )
            _say(f"{self.label}: created")
            return
        have = dict(current.get("config") or {})
        changed = sorted(
            [key for key, value in top.items() if current.get(key) != value]
            + [key for key, value in config.items() if have.get(key) != value]
        )
        # Keycloak never returns the secret, so it is always sent again: a
        # new value in the Secret reaches Keycloak at the next run.
        body = {**current, **top, "config": {**have, **config, _SECRET_KEY: self.secret}}
        expect(
            await self.admin.call("PUT", self.idp_url, json=body),
            204,
            what=f"cannot update {self.label}",
        )
        if changed:
            _say(f"{self.label}: updated ({', '.join(changed)}; secret set)")
        else:
            _say(f"{self.label}: kept (secret set)")

    def _mapper(self, company_group: str, meho_group: str) -> dict[str, Any]:
        claims = [{"key": self.plan.groups_claim, "value": company_group}]
        return {
            "name": f"{MAPPER_PREFIX}{company_group}",
            "identityProviderAlias": self.plan.alias,
            "identityProviderMapper": _GROUP_MAPPER,
            "config": {
                "syncMode": "FORCE",
                "claims": json.dumps(claims),
                "are.claim.values.regex": "false",
                "group": meho_group if meho_group.startswith("/") else f"/{meho_group}",
            },
        }

    @staticmethod
    def _same(have: Mapping[str, Any], want: Mapping[str, Any]) -> bool:
        have_config = dict(have.get("config") or {})
        want_config = dict(want["config"])
        try:
            claims_match = json.loads(have_config.pop("claims", "null")) == json.loads(
                want_config.pop("claims")
            )
        except ValueError:
            return False
        return (
            claims_match
            and have.get("identityProviderMapper") == want["identityProviderMapper"]
            and all(have_config.get(k) == v for k, v in want_config.items())
        )

    async def check_groups(self, groups: GroupLookup) -> None:
        for meho_group in sorted(set(self.plan.group_map.values())):
            if await groups(meho_group.lstrip("/")) is None:
                raise RealmStageError(
                    f"companyLogin.groupMap names the group {meho_group}, "
                    "which the realm does not have"
                )

    async def _our_mappers(self) -> dict[str, dict[str, Any]]:
        """The mappers this stage made, by name."""
        what = f"cannot list the mappers of {self.label}"
        reply = expect(await self.admin.call("GET", f"{self.idp_url}/mappers"), 200, what=what)
        listed = json_objects(reply.data, "id", "name", what=what)
        ours = {m["name"]: m for m in listed if m["name"].startswith(MAPPER_PREFIX)}
        for name, mapper in ours.items():
            # Without its group, nobody could tell whom to take out of what.
            config = json_object(mapper.get("config"), what=f"cannot read mapper {name}")
            if not isinstance(config.get("group"), str) or not config["group"]:
                raise RealmStageError(f"mapper {name} names no MEHO group; delete it in Keycloak")
        return ours

    async def ensure_mappers(self, groups: GroupLookup) -> None:
        current = await self._current() or {}
        url = f"{self.idp_url}/mappers"
        ours = await self._our_mappers()
        wanted = [self._mapper(c, g) for c, g in sorted(self.plan.group_map.items())]
        stale = {
            name: have for name, have in ours.items() if name not in {w["name"] for w in wanted}
        }
        # The MEHO groups that a removed or changed line granted until now,
        # plus those an earlier run noted but did not finish. The note goes
        # onto the provider before any mapper changes, because once a mapper
        # is changed or gone, nothing else says which group it granted.
        noted = self._noted_cleanup(current)
        old_groups = {self._group_of(m) for m in stale.values()} | {
            self._group_of(ours[w["name"]])
            for w in wanted
            if w["name"] in ours and self._group_of(ours[w["name"]]) != w["config"]["group"]
        }
        to_clean = noted | old_groups
        if noted:
            _say(f"{self.label}: finishing the group cleanup of an earlier run")
        if to_clean - noted:
            await self._note_cleanup(current, to_clean)
        for want in wanted:
            await self._ensure_mapper(url, want, ours.get(want["name"]))
        for name, old in sorted(stale.items()):
            expect(
                await self.admin.call("DELETE", f"{url}/{_part(old['id'])}"),
                204,
                what=f"cannot remove mapper {name}",
            )
            _say(f"mapper {name}: removed")
        if to_clean:
            await self._leave_groups(to_clean, groups)
            await self._note_cleanup(current, set())

    async def _ensure_mapper(
        self, url: str, want: Mapping[str, Any], have: Mapping[str, Any] | None
    ) -> None:
        name = want["name"]
        if have is None:
            expect(
                await self.admin.call("POST", url, json=want),
                201,
                what=f"cannot create mapper {name}",
            )
            _say(f"mapper {name}: created")
        elif self._same(have, want):
            _say(f"mapper {name}: kept")
        else:
            expect(
                await self.admin.call(
                    "PUT", f"{url}/{_part(have['id'])}", json={**want, "id": have["id"]}
                ),
                204,
                what=f"cannot update mapper {name}",
            )
            _say(f"mapper {name}: updated")

    def _noted_cleanup(self, current: Mapping[str, Any]) -> set[str]:
        raw = str((current.get("config") or {}).get(CLEANUP_CONFIG_KEY) or "[]")
        try:
            paths = json.loads(raw)
        except ValueError:
            paths = None
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise RealmStageError(
                f"{self.label} holds an unreadable {CLEANUP_CONFIG_KEY} value; remove it by hand"
            )
        return set(paths)

    async def _note_cleanup(self, current: Mapping[str, Any], paths: set[str]) -> None:
        config = {k: v for k, v in (current.get("config") or {}).items() if k != CLEANUP_CONFIG_KEY}
        if paths:
            config[CLEANUP_CONFIG_KEY] = json.dumps(sorted(paths))
        body = {**current, "config": {**config, _SECRET_KEY: self.secret}}
        expect(
            await self.admin.call("PUT", self.idp_url, json=body),
            204,
            what=f"cannot note the group cleanup on {self.label}",
        )

    @staticmethod
    def _group_of(mapper: Mapping[str, Any]) -> str:
        return str(mapper["config"]["group"])

    async def _members(self, group_id: str) -> list[dict[str, Any]]:
        return await self.people.pages(
            f"{self.base}/groups/{_part(group_id)}/members",
            "id",
            what="cannot list the members of a group",
            params={"briefRepresentation": "true"},
        )

    async def _linked(self, user_id: str) -> bool:
        what = "cannot read the linked logins of a person"
        url = f"{self.base}/users/{_part(user_id)}/federated-identity"
        reply = expect(await self.admin.call("GET", url), 200, what=what)
        links = json_objects(reply.data, "identityProvider", what=what)
        return any(link["identityProvider"] == self.plan.alias for link in links)

    async def _leave_groups(
        self, paths: set[str], groups: GroupLookup, *, keep_local: bool = False
    ) -> None:
        """Take the company login's people out of groups no line grants any more.

        Keycloak's FORCE sync fixes a membership only through a mapper that
        still exists, so without this a person would keep the old group.
        Only people linked to this provider leave, and only these groups;
        local accounts and other memberships stay. A person whom another
        line still maps to the group gets it back at the next login. With
        ``keep_local``, a linked person who has a Keycloak password stays when
        the company login did not create them: that is a local account, such
        as the first admin. A password that a company person set does not
        count.
        """
        created = await self.people.marked() if keep_local else set()
        for path in sorted(paths):
            group_id = await groups(path.lstrip("/"))
            if group_id is None:
                continue
            left = 0
            for member in await self._members(group_id):
                if not await self._linked(member["id"]):
                    continue
                if (
                    keep_local
                    and member["id"] not in created
                    and await self.people.has_own_sign_in(member["id"])
                ):
                    continue
                expect(
                    await self.admin.call(
                        "DELETE",
                        f"{self.base}/users/{_part(member['id'])}/groups/{_part(group_id)}",
                    ),
                    204,
                    what=f"cannot take a person out of group {path}",
                )
                left += 1
            _say(f"group {path}: {left} company login member(s) removed")

    async def _redirector(self, flow: str) -> dict[str, Any] | None:
        """The redirect step of login flow *flow*; ``None`` when it has none."""
        what = f"cannot list the steps of the login flow {flow}"
        url = f"{self.base}/authentication/flows/{_part(flow)}/executions"
        reply = expect(await self.admin.call("GET", url), 200, what=what)
        # A step that is a flow of its own has no providerId.
        steps = json_objects(reply.data, "id", what=what)
        return next((step for step in steps if step.get("providerId") == _REDIRECTOR), None)

    async def _touch_flow_exists(self) -> bool:
        what = "cannot list the login flows"
        reply = expect(
            await self.admin.call("GET", f"{self.base}/authentication/flows"), 200, what=what
        )
        flows = json_objects(reply.data, "alias", what=what)
        return any(flow["alias"] == TOUCH_FLOW_ALIAS for flow in flows)

    async def _browser_flow(self) -> str:
        """The name of the realm's login flow."""
        what = f"cannot read realm {REALM}"
        reply = expect(await self.admin.call("GET", self.base), 200, what=what)
        flow = json_object(reply.data, what=what).get("browserFlow")
        if not isinstance(flow, str) or not flow:
            raise RealmStageError(f"{what}: Keycloak does not name its login flow")
        return flow

    async def ensure_redirect(self) -> None:
        """Set the redirect default on the realm's login flow and on the touch flow.

        The console logs in through ``meho approval touch`` when the realm has
        it (#6213), so the company login must send people straight there too.
        """
        browser = await self._browser_flow()
        step = await self._redirector(browser)
        if step is None:
            if self.plan.auto_redirect:
                raise RealmStageError(
                    "the login flow has no Identity Provider Redirector step, "
                    "so autoRedirect cannot be set"
                )
            _say("auto-redirect: off")
        else:
            await self._set_redirect(step, REDIRECT_CONFIG_ALIAS, "auto-redirect")
        if browser == TOUCH_FLOW_ALIAS or not await self._touch_flow_exists():
            return
        step = await self._redirector(TOUCH_FLOW_ALIAS)
        if step is not None:
            await self._set_redirect(
                step, f"{REDIRECT_CONFIG_ALIAS}-touch", f"auto-redirect ({TOUCH_FLOW_ALIAS})"
            )

    async def _set_redirect(self, step: dict[str, Any], alias: str, label: str) -> None:
        config = await self._redirect_config(step)
        current = config["config"].get("defaultProvider") if config is not None else None
        config_url = self._config_url(step)
        if not self.plan.auto_redirect:
            if config is not None and current == self.plan.alias:
                expect(
                    await self.admin.call("DELETE", config_url),
                    204,
                    what="cannot remove the Identity Provider Redirector default",
                )
                _say(f"{label}: removed")
            else:
                _say(f"{label}: off")
            return
        if current == self.plan.alias:
            _say(f"{label}: kept")
            return
        if config is None:
            expect(
                await self.admin.call(
                    "POST",
                    f"{self.base}/authentication/executions/{_part(step['id'])}/config",
                    json={"alias": alias, "config": {"defaultProvider": self.plan.alias}},
                ),
                201,
                what="cannot set the Identity Provider Redirector default",
            )
        else:
            config["config"] = {**config["config"], "defaultProvider": self.plan.alias}
            expect(
                await self.admin.call("PUT", config_url, json=config),
                204,
                what="cannot set the Identity Provider Redirector default",
            )
        _say(f"{label}: set to {self.plan.alias}")

    async def check(self, groups: GroupLookup) -> None:
        """Every check of a run, with no write."""
        await self.check_groups(groups)
        await self._discover(await self._current())

    async def is_on(self) -> bool:
        current = await self._current()
        return current is not None and current["enabled"]

    async def state(self) -> CompanyLoginState | None:
        current = await self._current()
        if current is None:
            return None
        config = current["config"]
        if not isinstance(config.get("clientId"), str) or not config["clientId"]:
            raise RealmStageError(f"cannot read {self.label}: Keycloak names no client ID")
        step = await self._redirector(await self._browser_flow())
        redirect = await self._redirect_config(step) if step else None
        default = redirect["config"].get("defaultProvider") if redirect else None
        return CompanyLoginState(
            enabled=current["enabled"],
            discovery_url=str(config.get("metadataDescriptorUrl") or ""),
            client_id=config["clientId"],
            group_map=await self._lines(),
            auto_redirect=default == self.plan.alias,
        )

    async def _lines(self) -> dict[str, str]:
        """Company group -> MEHO group, from the mappers this stage made."""
        return {
            name.removeprefix(MAPPER_PREFIX): self._group_of(mapper).lstrip("/")
            for name, mapper in sorted((await self._our_mappers()).items())
        }

    async def lines(self) -> tuple[dict[str, str], set[str]]:
        current = await self._current()
        if current is None:
            return {}, set()
        noted = {path.lstrip("/") for path in self._noted_cleanup(current)}
        return await self._lines(), noted

    def _config_url(self, step: Mapping[str, Any]) -> str:
        return f"{self.base}/authentication/config/{_part(step.get('authenticationConfig'))}"

    async def _redirect_config(self, step: Mapping[str, Any]) -> dict[str, Any] | None:
        """The settings of a redirect step; ``None`` when it has none."""
        if not step.get("authenticationConfig"):
            return None
        what = "cannot read the Identity Provider Redirector settings"
        reply = expect(await self.admin.call("GET", self._config_url(step)), 200, what=what)
        settings = json_object(reply.data, what=what)
        json_object(settings.get("config"), what=what)
        return settings

    async def turn_off(self, groups: GroupLookup) -> bool:
        """Show the password form, disable the provider, take its people out, sign them out.

        The provider and its rules stay, so a run that stops half-way does
        the rest at the next run, and turning the login on again finds the
        same people. Keycloak keeps the client secret when it gets back the
        mask it showed.
        """
        current = await self._current()
        if current is None:
            return False
        await self.ensure_redirect()
        if current["enabled"]:
            expect(
                await self.admin.call("PUT", self.idp_url, json={**current, "enabled": False}),
                204,
                what=f"cannot disable {self.label}",
            )
            _say(f"{self.label}: disabled")
        paths = {self._group_of(m) for m in (await self._our_mappers()).values()}
        paths |= self._noted_cleanup(current)
        await self._leave_groups(paths, groups, keep_local=True)
        # Last, so nobody gets a new login in between.
        await self.people.sign_out()
        return True


async def ensure_company_login(
    admin: Admin,
    plan: CompanyLoginPlan,
    client_secret: str,
    groups: GroupLookup,
    *,
    saved_addresses: bool = False,
) -> None:
    """Create or update the company login. Safe to run again.

    With ``saved_addresses`` a run still works while the company login is
    down, with the addresses Keycloak has from an earlier run.
    """
    if not plan.discovery_url or not plan.client_id:
        raise RealmStageError("companyLogin needs discoveryUrl and clientId")
    if not client_secret:
        raise RealmStageError(f"{SECRET_ENV} is empty; check companyLogin.clientSecret")
    login = _CompanyLogin(admin, plan, client_secret, saved_addresses=saved_addresses)
    try:
        await login.check_groups(groups)
        await login.ensure_provider()
        await login.people.ensure_mark()
        await login.people.mark_earlier_people()
        await login.ensure_mappers(groups)
        await login.ensure_redirect()
    except RealmStageError as exc:
        if "HTTP 403" in str(exc):
            raise RealmStageError(
                f"{exc}. The Job's Keycloak account needs the realm-management roles "
                f"{' and '.join(ROLES)}; see docs/codebase/core-bootstrap.md"
            ) from None
        raise


async def check_company_login(admin: Admin, plan: CompanyLoginPlan, groups: GroupLookup) -> None:
    """The checks of :func:`ensure_company_login`. Writes nothing."""
    await _CompanyLogin(admin, plan, "").check(groups)


async def company_login_lines(admin: Admin, alias: str) -> tuple[dict[str, str], set[str]]:
    """Company group -> MEHO group now, and the MEHO groups an earlier run still has to clean."""
    return await _CompanyLogin(admin, CompanyLoginPlan(alias=alias), "").lines()


async def read_company_login(admin: Admin, alias: str) -> CompanyLoginState | None:
    """The company login as Keycloak has it, or ``None`` when it was never set up."""
    return await _CompanyLogin(admin, CompanyLoginPlan(alias=alias), "").state()


async def set_company_redirect(admin: Admin, alias: str, on: bool) -> bool:
    """Set the automatic redirect alone, also while the company login is down.

    ``False``, with nothing changed, when there is no enabled company login.
    """
    login = _CompanyLogin(admin, CompanyLoginPlan(alias=alias, auto_redirect=on), "")
    if not await login.is_on():
        return False
    await login.ensure_redirect()
    return True


async def turn_off_company_login(admin: Admin, alias: str, groups: GroupLookup) -> bool:
    """Turn the company login off. ``False`` when it was never set up."""
    plan = CompanyLoginPlan(alias=alias, auto_redirect=False)
    return await _CompanyLogin(admin, plan, "").turn_off(groups)
