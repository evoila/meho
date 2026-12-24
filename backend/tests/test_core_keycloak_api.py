# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``HttpAdmin`` on answers of Keycloak that are not what it should send (#8512)."""

from __future__ import annotations

import httpx
import pytest

from meho_backplane.core.keycloak_api import HttpAdmin, RealmStageError, Reply

_JSON = {"content-type": "application/json"}


def _admin(answer: httpx.Response) -> HttpAdmin:
    transport = httpx.MockTransport(lambda request: answer)
    return HttpAdmin(httpx.AsyncClient(transport=transport, base_url="http://keycloak.test"))


async def test_a_success_that_is_not_json_is_an_error_without_the_text() -> None:
    admin = _admin(httpx.Response(200, headers=_JSON, content=b"<html>made-up-text"))
    with pytest.raises(RealmStageError, match="not valid JSON") as stopped:
        await admin.call("GET", "/x")
    assert "made-up-text" not in str(stopped.value)


async def test_an_error_that_is_not_json_keeps_its_status() -> None:
    admin = _admin(httpx.Response(403, headers=_JSON, content=b"<html>"))
    assert await admin.call("GET", "/x") == Reply(403, None)


@pytest.mark.parametrize("body", [b"<html>", b"[]", b"null", b"{}", b'{"access_token": null}'])
async def test_a_login_answer_without_a_token_is_an_error(body: bytes) -> None:
    admin = _admin(httpx.Response(200, headers=_JSON, content=body))
    with pytest.raises(RealmStageError, match="Keycloak token request"):
        await admin.login("meho", "meho-admin", "made-up")
