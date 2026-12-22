# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The names of the fields (claims) that MEHO reads from a login token.

The names are fixed. The built-in login realm sends them, and a site with
its own login server must send the same names. No install variable changes
them.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "CAPABILITIES_CLAIM",
    "PLATFORM_ADMIN_CLAIM",
    "PRINCIPAL_KIND_CLAIM",
    "RUNNER_ID_CLAIM",
    "SCOPES_CLAIM",
    "SERVICE_ACCOUNT_USERNAME_CLAIM",
    "SERVICE_ACCOUNT_USERNAME_PREFIX",
    "TENANTS_CLAIM",
    "TENANT_CLAIM",
    "TENANT_ROLE_CLAIM",
]

#: The UUID of the login's tenant, for a token without a tenant list.
TENANT_CLAIM: Final[str] = "tenant_id"

#: Every tenant of a person: a list of ``<tenant-uuid>:<tenant>:<RoleGroup>``.
TENANTS_CLAIM: Final[str] = "meho_tenants"

#: The role in the tenant, for a token without a tenant list.
TENANT_ROLE_CLAIM: Final[str] = "tenant_role"

#: What kind of login it is: ``user``, ``service``, ``agent`` or ``runner``.
PRINCIPAL_KIND_CLAIM: Final[str] = "principal_kind"

#: The user name. MEHO reads it only to recognise a service account.
SERVICE_ACCOUNT_USERNAME_CLAIM: Final[str] = "preferred_username"

#: How Keycloak starts the user name of a client's service account.
SERVICE_ACCOUNT_USERNAME_PREFIX: Final[str] = "service-account-"

#: The add-ons the tenant has: a list of texts.
CAPABILITIES_CLAIM: Final[str] = "capabilities"

#: The OAuth 2.0 scopes of the session (RFC 9068 §2.2.3), separated by spaces.
SCOPES_CLAIM: Final[str] = "scope"

#: Whether the person is a platform admin: true or false.
PLATFORM_ADMIN_CLAIM: Final[str] = "platform_admin"

#: The UUID of the satellite runner, for a runner login.
RUNNER_ID_CLAIM: Final[str] = "runner_id"
