# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The MEHO look on the sign-in pages of a realm that already runs.

The Keycloak subchart ships the login theme ``meho`` and names it in the
realm file. Keycloak reads that file at its first start only, so the realm
stage sets the theme on an older realm. It sets it only when the realm has
no login theme: a theme an admin picked stays. No other realm setting
changes.

Reading and changing the realm needs ``manage-realm``. Without it the stage
says so in one line and goes on: a look must not stop an upgrade.
"""

from __future__ import annotations

from meho_backplane.core.keycloak_api import REALM, Admin, RealmStageError, expect

__all__ = ["LOGIN_THEME", "ensure_login_theme"]

LOGIN_THEME = "meho"
#: Where an operator reads how to set the theme by hand.
HOW_TO = "docs-site/install/keycloak-realm.md, 'The MEHO sign-in look'"


def _say(line: str) -> None:
    print(line, flush=True)


async def ensure_login_theme(admin: Admin) -> None:
    """Set the login theme of the realm when it has none. Safe to run again."""
    url = f"/admin/realms/{REALM}"
    reply = await admin.call("GET", url)
    if reply.status == 403:
        _say(f"login theme: not checked (no right to read the realm settings); see {HOW_TO}")
        return
    realm = expect(reply, 200, what=f"cannot read realm {REALM}").data
    # An answer without the realm says nothing about its theme, so do not
    # write over a theme that may be there.
    if not isinstance(realm, dict) or realm.get("realm") != REALM:
        raise RealmStageError(f"cannot read realm {REALM}: the answer is not the realm")
    theme = realm.get("loginTheme")
    if theme == LOGIN_THEME:
        _say(f"login theme: kept ({LOGIN_THEME})")
        return
    if theme:
        _say(
            f"login theme: kept ({theme}, set by an admin). For the MEHO look, pick "
            f"Realm settings, Themes, Login theme {LOGIN_THEME} in the Keycloak admin console"
        )
        return
    # Keycloak changes only the settings the body names.
    reply = await admin.call("PUT", url, json={"loginTheme": LOGIN_THEME})
    if reply.status == 403:
        _say(f"login theme: not set (no right to change the realm settings); see {HOW_TO}")
        return
    expect(reply, 204, what=f"cannot set the login theme of realm {REALM}")
    _say(f"login theme: set ({LOGIN_THEME})")
