# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The people of the company login in Keycloak: mark them, sign them out.

:meth:`CompanyPeople.ensure_mark` makes Keycloak tell MEHO who belongs to the
company login, so that MEHO refuses such a person's own Keycloak password
(:mod:`meho_backplane.auth.company_login_claim`):

* the realm role ``meho-company-login-<alias>``;
* a mapper on the client scope ``roles`` that puts the login a session came
  through into the claim ``meho_login_via``. Every client people sign in with
  has that scope, and the realm roles travel in it too, so a token never has
  the role without the mapper;
* a mapper on the company login that gives the role to each person it creates.
  Its sync mode is IMPORT: Keycloak runs it only when it creates the person. So
  a local account that links itself to the company login stays local.

:meth:`CompanyPeople.mark_earlier_people` gives the role to the people from
before the mark. A linked person who also has a password, a passkey or a
directory account is not marked, because nothing in Keycloak says whether that
is a local admin or a company person who set a password. The stage names them,
and an admin decides.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import quote

from meho_backplane.auth.company_login_claim import LOGIN_VIA_CLAIM, company_login_role
from meho_backplane.core.keycloak_api import (
    REALM,
    Admin,
    RealmStageError,
    expect,
    json_object,
    json_objects,
)

__all__ = ["MARK_MAPPER", "CompanyPeople"]

#: The name of both mappers.
MARK_MAPPER: Final = "meho-company-login"
_SCOPE: Final = "roles"
#: A person signs in with one of these alone.
_SIGN_IN_CREDENTIALS: Final = frozenset({"password", "webauthn-passwordless"})
_PAGE = 100
# A million people. Only a list that never ends has more pages.
_MAX_PAGES = 10_000


def _say(line: str) -> None:
    print(line, flush=True)


def _part(value: object) -> str:
    return quote(str(value), safe="")


class CompanyPeople:
    """The people linked to the company login *alias*."""

    def __init__(self, admin: Admin, alias: str) -> None:
        self.admin = admin
        self.alias = alias
        self.role = company_login_role(alias)
        self.base = f"/admin/realms/{REALM}"

    async def pages(
        self, url: str, *fields: str, what: str, params: Mapping[str, str] | None = None
    ) -> list[dict[str, Any]]:
        """Every entry of a list that Keycloak sends in pages. *fields* holds ``id``.

        A list that does not go on, such as the same page again and again, is an
        error and not an endless run.
        """
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _ in range(_MAX_PAGES):
            page_params = {**(params or {}), "first": str(len(found)), "max": str(_PAGE)}
            reply = expect(await self.admin.call("GET", url, params=page_params), 200, what=what)
            page = json_objects(reply.data, *fields, what=what)
            found.extend(page)
            if len(page) < _PAGE:
                return found
            ids = {entry["id"] for entry in page}
            if ids <= seen:
                break
            seen |= ids
        raise RealmStageError(
            f"{what}: Keycloak sends the same page again or a list without an end"
        )

    async def linked(self) -> list[dict[str, Any]]:
        """Everyone linked to the company login."""
        return await self.pages(
            f"{self.base}/users",
            "id",
            "username",
            what="cannot list the people of the company login",
            params={"idpAlias": self.alias, "briefRepresentation": "false"},
        )

    async def marked(self) -> set[str]:
        """The ids of the people the company login created. Empty before the mark exists."""
        if await self._role() is None:
            return set()
        url = f"{self.base}/roles/{_part(self.role)}/users"
        people = await self.pages(url, "id", what=f"cannot list the people with role {self.role}")
        return {person["id"] for person in people}

    async def has_own_sign_in(self, user_id: str) -> bool:
        """Whether the person has a password or a passkey in Keycloak."""
        what = "cannot read how a person logs in"
        url = f"{self.base}/users/{_part(user_id)}/credentials"
        reply = expect(await self.admin.call("GET", url), 200, what=what)
        credentials = json_objects(reply.data, "type", what=what)
        return any(credential["type"] in _SIGN_IN_CREDENTIALS for credential in credentials)

    async def _role(self) -> dict[str, Any] | None:
        what = f"cannot read role {self.role}"
        url = f"{self.base}/roles/{_part(self.role)}"
        reply = expect(await self.admin.call("GET", url), 200, 404, what=what)
        if reply.status == 404:
            return None
        (role,) = json_objects([reply.data], "id", "name", what=what)
        return role

    async def _ensure_role(self) -> None:
        if await self._role() is not None:
            _say(f"role {self.role}: kept")
            return
        body = {
            "name": self.role,
            "description": "This person was created by the company login. MEHO lets them in "
            "only through it.",
        }
        reply = await self.admin.call("POST", f"{self.base}/roles", json=body)
        expect(reply, 201, what=f"cannot create role {self.role}")
        _say(f"role {self.role}: created")

    async def _ensure_mapper(self, url: str, want: Mapping[str, Any], label: str) -> None:
        """Make the mapper named *want* at *url*, or set it back to *want*."""
        reply = await self.admin.call("GET", url)
        what = f"cannot list the mappers of {label}"
        listed = json_objects(expect(reply, 200, what=what).data, "id", "name", what=what)
        have = next((mapper for mapper in listed if mapper["name"] == want["name"]), None)
        line = f"mapper {want['name']} of {label}"
        if have is None:
            reply = await self.admin.call("POST", url, json=dict(want))
            expect(reply, 201, what=f"cannot create {line}")
            _say(f"{line}: created")
            return
        config = json_object(have.get("config"), what=f"cannot read {line}")
        same = all(have.get(key) == value for key, value in want.items() if key != "config")
        if same and all(config.get(key) == value for key, value in want["config"].items()):
            _say(f"{line}: kept")
            return
        reply = await self.admin.call(
            "PUT", f"{url}/{_part(have['id'])}", json={**want, "id": have["id"]}
        )
        expect(reply, 204, what=f"cannot update {line}")
        _say(f"{line}: updated")

    async def _scope_url(self) -> str:
        what = "cannot list client scopes"
        reply = expect(await self.admin.call("GET", f"{self.base}/client-scopes"), 200, what=what)
        for scope in json_objects(reply.data, "id", "name", what=what):
            if scope["name"] == _SCOPE:
                return f"{self.base}/client-scopes/{_part(scope['id'])}/protocol-mappers/models"
        raise RealmStageError(
            f"the realm has no client scope {_SCOPE}, so MEHO cannot see who came in through "
            "the company login"
        )

    async def ensure_mark(self) -> None:
        """Mark everyone the company login creates from now on.

        The claim comes before the role: a person with the role and no claim
        could not sign in at all.
        """
        await self._ensure_mapper(
            await self._scope_url(),
            {
                "name": MARK_MAPPER,
                "protocol": "openid-connect",
                "protocolMapper": "oidc-usersessionmodel-note-mapper",
                "config": {
                    # Keycloak notes the alias of the login on the session.
                    "user.session.note": "identity_provider",
                    "claim.name": LOGIN_VIA_CLAIM,
                    "jsonType.label": "String",
                    "access.token.claim": "true",
                    "id.token.claim": "false",
                },
            },
            f"client scope {_SCOPE}",
        )
        await self._ensure_role()
        await self._ensure_mapper(
            f"{self.base}/identity-provider/instances/{_part(self.alias)}/mappers",
            {
                "name": MARK_MAPPER,
                "identityProviderAlias": self.alias,
                "identityProviderMapper": "oidc-hardcoded-role-idp-mapper",
                "config": {"syncMode": "IMPORT", "role": self.role},
            },
            f"identity provider {self.alias}",
        )

    async def mark_earlier_people(self) -> None:
        """Mark the people the company login created before the mark existed."""
        role = await self._role()
        if role is None:
            raise RealmStageError(f"the realm has no role {self.role}")
        marked = await self.marked()
        done = 0
        unclear: list[str] = []
        for person in await self.linked():
            if person["id"] in marked:
                continue
            if person.get("federationLink") or await self.has_own_sign_in(person["id"]):
                unclear.append(person["username"])
                continue
            url = f"{self.base}/users/{_part(person['id'])}/role-mappings/realm"
            reply = await self.admin.call("POST", url, json=[role])
            expect(reply, 204, what=f"cannot give role {self.role} to a person")
            done += 1
        if done:
            _say(f"role {self.role}: given to {done} earlier company login member(s)")
        if unclear:
            _say(
                f"check these people: {', '.join(sorted(unclear))}. They use the company login "
                "and also have a sign-in of their own in Keycloak, so they get in without the "
                "company login. That is right for a local admin. For a company person, delete "
                "the password and the passkeys in Keycloak and run this again"
            )

    async def sign_out(self) -> None:
        """End every login of the company login's people, also offline ones.

        That is everyone linked to it and everyone it created: a person can
        remove the link on their account page.
        """
        people = {person["id"] for person in await self.linked()} | await self.marked()
        for user_id in sorted(people):
            await self._end_logins(f"{self.base}/users/{_part(user_id)}")
        _say(f"identity provider {self.alias}: {len(people)} member(s) signed out")

    async def _end_logins(self, user: str) -> None:
        """End the ordinary logins of the person at *user*, then the offline ones.

        Keycloak's ``logout`` keeps the offline logins and only refuses their
        older tokens, so one renewed in the same second would live on. They are
        removed with the consent of each client.
        """
        # 404 on any call: it is gone since the list was read.
        reply = await self.admin.call("POST", f"{user}/logout")
        expect(reply, 204, 404, what="cannot sign a person out")
        what = "cannot list the offline logins of a person"
        reply = expect(await self.admin.call("GET", f"{user}/consents"), 200, 404, what=what)
        if reply.status == 404:
            return
        for consent in json_objects(reply.data, "clientId", what=what):
            url = f"{user}/consents/{_part(consent['clientId'])}"
            reply = await self.admin.call("DELETE", url)
            expect(reply, 204, 404, what="cannot end an offline login of a person")
