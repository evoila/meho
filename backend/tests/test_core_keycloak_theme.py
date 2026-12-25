# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The realm stage sets the MEHO login theme on a realm that already runs.

Only an empty login theme changes. A theme an admin picked stays, a missing
right gives one line, and an answer that is not the realm stops the stage
before it writes.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.core.keycloak import RealmStageError, Reply, finish_realm
from meho_backplane.core.keycloak_theme import ensure_login_theme
from tests.test_core_keycloak_stage import _ENV, _REALM_FILE, FakeStore, _fresh, _plan

_REALM = "/admin/realms/meho"


class _Admin:
    """Answers the realm read and write with fixed replies and records the calls."""

    def __init__(self, read: Reply, write: Reply | None = None) -> None:
        self._read = read
        self._write = write or Reply(204, None)
        self.writes: list[Any] = []

    async def realm_ready(self) -> bool:
        return True

    async def login(self, realm: str, client_id: str, client_secret: str) -> bool:
        return True

    async def check_login(self, realm: str, client_id: str, client_secret: str) -> bool:
        return True

    async def call(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, str] | None = None,
    ) -> Reply:
        assert path == _REALM, "the step reads and writes realm meho only"
        if method == "GET":
            return self._read
        assert method == "PUT"
        self.writes.append(json)
        return self._write


async def test_an_older_realm_gets_the_theme_and_a_second_run_writes_nothing(
    capfd: pytest.CaptureFixture[str],
) -> None:
    kc = _fresh()
    kc.login_theme = None
    store = FakeStore()
    before = kc.state()["realm_attributes"]

    await finish_realm(_plan(Path(_REALM_FILE)), _ENV, kc, store)

    assert kc.login_theme == "meho"
    assert kc.realm_attributes == before
    assert "login theme: set (meho)" in capfd.readouterr().out

    kc.calls.clear()
    await finish_realm(_plan(Path(_REALM_FILE)), _ENV, kc, store)

    assert ("PUT", _REALM) not in kc.calls
    assert "login theme: kept (meho)" in capfd.readouterr().out


@pytest.mark.parametrize("empty", [{}, {"loginTheme": None}, {"loginTheme": ""}])
async def test_an_empty_theme_is_set_and_nothing_else_is_sent(empty: dict[str, Any]) -> None:
    admin = _Admin(Reply(200, {"realm": "meho", "rememberMe": True, **empty}))

    await ensure_login_theme(admin)

    assert admin.writes == [{"loginTheme": "meho"}]


async def test_a_theme_an_admin_picked_stays(capfd: pytest.CaptureFixture[str]) -> None:
    kc = _fresh()
    kc.login_theme = "keycloak.v2"

    await finish_realm(_plan(Path(_REALM_FILE)), _ENV, kc, FakeStore())

    assert kc.login_theme == "keycloak.v2"
    (line,) = [x for x in capfd.readouterr().out.splitlines() if x.startswith("login theme:")]
    assert "kept (keycloak.v2" in line
    assert "Realm settings, Themes, Login theme meho" in line


async def test_without_the_right_to_read_the_stage_says_so_and_goes_on(
    capfd: pytest.CaptureFixture[str],
) -> None:
    admin = _Admin(Reply(403, {"error": "HTTP 403 Forbidden"}))

    await ensure_login_theme(admin)

    assert admin.writes == []
    (line,) = capfd.readouterr().out.splitlines()
    assert line.startswith("login theme: not checked (no right to read")
    assert "The MEHO sign-in look" in line


async def test_without_the_right_to_write_the_stage_says_so_and_goes_on(
    capfd: pytest.CaptureFixture[str],
) -> None:
    admin = _Admin(Reply(200, {"realm": "meho"}), Reply(403, {"error": "HTTP 403 Forbidden"}))

    await ensure_login_theme(admin)

    (line,) = capfd.readouterr().out.splitlines()
    assert line.startswith("login theme: not set (no right to change")


@pytest.mark.parametrize(
    "read",
    [
        Reply(200, None),
        Reply(200, {}),
        Reply(200, []),
        Reply(200, "meho"),
        Reply(200, {"realm": "other"}),
        Reply(404, {"error": "Realm not found."}),
        Reply(500, None),
    ],
)
async def test_a_bad_answer_stops_before_a_write(read: Reply) -> None:
    admin = _Admin(read)

    with pytest.raises(RealmStageError, match="cannot read realm meho"):
        await ensure_login_theme(admin)

    assert admin.writes == []


async def test_a_failed_write_is_not_reported_as_set(capfd: pytest.CaptureFixture[str]) -> None:
    admin = _Admin(Reply(200, {"realm": "meho"}), Reply(500, None))

    with pytest.raises(RealmStageError, match="cannot set the login theme"):
        await ensure_login_theme(admin)

    assert "login theme: set" not in capfd.readouterr().out
