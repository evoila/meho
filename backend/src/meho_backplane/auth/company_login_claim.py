# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A person of the company login gets into MEHO only through the company login.

Keycloak lets every person set a password or a passkey of their own on their
account page, also a person whom the company login created. With it they
could sign in after the company disabled their account, or after the company
login was turned off. Keycloak has no setting that forbids this for one
person, so MEHO refuses the token.

The setup of the company login (:mod:`meho_backplane.core.company_login_people`)
makes Keycloak put two facts into the token:

* the realm role ``meho-company-login-<alias>`` (:func:`company_login_role`):
  the company login ``<alias>`` created this person. Nobody can take the role
  off themselves.
* the claim ``meho_login_via`` (:data:`LOGIN_VIA_CLAIM`): the alias of the
  login that this session came through. A session that started with a
  Keycloak password or passkey has no such claim.

A token with the role and without the matching claim is refused, on REST, MCP
and in the web console. A local account that linked itself to the company
login does not have the role, so a local admin still signs in with a password
when the company login is down.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

import structlog
from fastapi import HTTPException, status

__all__ = [
    "COMPANY_LOGIN_REQUIRED",
    "LOGIN_VIA_CLAIM",
    "company_login_role",
    "refuse_company_person_without_company_login",
]

#: The claim with the alias of the login the session came through.
LOGIN_VIA_CLAIM: Final[str] = "meho_login_via"

_ROLE_PREFIX: Final[str] = "meho-company-login-"

#: The ``detail`` of the refusal. It starts with a code a client can match.
COMPANY_LOGIN_REQUIRED: Final[str] = (
    "company_login_required: this account belongs to the company login, and a Keycloak "
    "password or passkey does not open MEHO for it. Sign out, then sign in again with the "
    "company login."
)


def company_login_role(alias: str) -> str:
    """The realm role of the people whom the company login *alias* created."""
    return f"{_ROLE_PREFIX}{alias}"


def _company_logins(claims: Mapping[str, Any]) -> set[str]:
    """The aliases of the company logins that created this person."""
    realm_access = claims.get("realm_access")
    roles = realm_access.get("roles") if isinstance(realm_access, Mapping) else None
    if not isinstance(roles, list):
        return set()
    # An odd entry next to the role does not hide the role. The bare prefix
    # names no login; MEHO never makes such a role.
    return {
        role.removeprefix(_ROLE_PREFIX)
        for role in roles
        if isinstance(role, str) and role.startswith(_ROLE_PREFIX) and role != _ROLE_PREFIX
    }


def refuse_company_person_without_company_login(claims: Mapping[str, Any]) -> None:
    """Raise 403 ``company_login_required`` for a company person's local sign-in.

    Another login of the realm does not count either: a person could link an
    account of their own there. A missing, empty or odd claim is a refusal.
    """
    aliases = _company_logins(claims)
    if not aliases:
        return
    via = claims.get(LOGIN_VIA_CLAIM)
    if isinstance(via, str) and via and via in aliases:
        return
    structlog.get_logger(__name__).warning("company_login_required", sub=claims.get("sub"))
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=COMPANY_LOGIN_REQUIRED)
