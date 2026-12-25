# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The way back to the Vault page after "Sign in again" on a secret read.

* The sign-in comes back to the form of the refused read, with a note that
  says what comes next and one button that reads.
* The page itself never reads and never makes an approval request, also
  when somebody else made the address.
* The note shows only when the session really has a fresh second sign-in.
"""

from __future__ import annotations

import asyncio
import html
import re
import uuid
from typing import Any, Final
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.routes.vault import value_read as vault_value_read
from meho_backplane.ui.routes.vault.routes import vault_page_after_sign_in
from tests import test_ui_vault as vault_ui
from tests._secret_value_sign_in import second_sign_in_token, sign_in_clock_stopped
from tests._vault_fakes import install_fake_client
from tests.test_ui_approval_sign_in_routes import _patch_token_answers, _token_body
from tests.test_ui_auth_flow import _mock_oidc_metadata, sign_in_return_url
from tests.test_ui_vault import (
    _OP_OPERATOR,
    _SECRET_VALUE,
    _TENANT_A,
    _bff_env,
    _client_with_role,
    _register_vault,
    _secret_value_rows,
    _seed_tenant,
    _seed_vault_descriptor,
    _stub_embedding_service,
    _tenant_path,
)

# Fixtures: the env of the console and the stopped sign-in clock run for
# every test of this module (autouse); the embedding stand-in is asked for.
__all__ = ["_bff_env", "_stub_embedding_service", "sign_in_clock_stopped"]

_TENANT_B: Final[uuid.UUID] = uuid.UUID("22222222-2222-2222-2222-222222222222")
_NOTE: Final[str] = "data-vault-signed-in-again"
_BUTTON: Final[str] = "data-vault-read-again"


def _fields(page: str) -> dict[str, str]:
    """The three fields of the form on *page*, as the browser shows them."""
    form = page.split("data-vault-browser", 1)[1].split("</form>", 1)[0]
    found = re.findall(r'name="(target|mount|path)"\s+value="([^"]*)"', form)
    return {name: html.unescape(value) for name, value in found}


def _approval_requests() -> int:
    async def _do() -> int:
        async with get_sessionmaker()() as session:
            rows = await session.execute(select(func.count()).select_from(ApprovalRequest))
            return int(rows.scalar_one())

    return asyncio.run(_do())


def _sign_in_link(page: str) -> str:
    match = re.search(r'href="([^"]*)" data-secret-sign-in-link', page)
    assert match is not None, page
    return html.unescape(match.group(1))


def _open_page(
    address: str, *, tenant_id: uuid.UUID = _TENANT_A, second_sign_in_age: int | None = 0
) -> Any:
    _seed_tenant(tenant_id, f"tenant-{str(tenant_id)[0]}")
    _seed_vault_descriptor()
    client, mock = _client_with_role(
        tenant_id=tenant_id,
        operator_sub=_OP_OPERATOR,
        role=TenantRole.OPERATOR,
        second_sign_in_age=second_sign_in_age,
    )
    with mock:
        return client.get(address)


def test_the_sign_in_comes_back_to_the_filled_form_and_one_click_asks_for_the_approval(
    monkeypatch: pytest.MonkeyPatch, _stub_embedding_service: AsyncMock
) -> None:
    """The whole way: refused read, sign-in at Keycloak, the page, the button, the approval."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_vault_descriptor()
    _register_vault(_stub_embedding_service)
    install_fake_client(monkeypatch, secret={"password": _SECRET_VALUE}, kv_version=4)
    keypair, jwks = vault_ui._make_keypair_and_jwks()
    monkeypatch.setattr(vault_ui, "_make_keypair_and_jwks", lambda: (keypair, jwks))
    small_client, mock = _client_with_role(
        tenant_id=_TENANT_A,
        operator_sub=_OP_OPERATOR,
        role=TenantRole.OPERATOR,
        second_sign_in_age=301,
    )
    # The sign-in keeps a Secure cookie, so this browser speaks https.
    client = TestClient(small_client.app, base_url="https://testserver", follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, small_client.cookies[SESSION_COOKIE_NAME])
    new_sign_in = second_sign_in_token(
        keypair,
        sub=_OP_OPERATOR,
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.OPERATOR.value,
    )
    _patch_token_answers(monkeypatch, [_token_body(new_sign_in, refresh=False)])
    read = {"target": "", "mount": "secret", "path": _tenant_path(_TENANT_A, "app/db + #1 é")}

    with mock:
        _mock_oidc_metadata(mock, jwks=jwks)
        refused = client.get("/ui/vault/read", params=read, headers={"HX-Request": "true"})
        start = client.get(_sign_in_link(refused.text))
        assert start.status_code == 302, start.text
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        back = client.get(f"/ui/auth/approval-callback?code=approval-code&state={state}")
        page = client.get(sign_in_return_url(back))

        assert page.status_code == 200, page.text
        assert _fields(page.text) == read
        note = " ".join(page.text.split(_NOTE, 1)[1].split("</section>", 1)[0].split())
        assert "The secret is not read yet" in note
        assert "waits for one approval" in note
        assert 'click "Show value"' in note
        assert note.count("<button") == 1
        assert _BUTTON in note
        assert 'hx-get="/ui/vault/read"' in note
        assert 'hx-include="[data-vault-browser]"' in note
        # Up to here only the refused try ran.
        assert [row["reason"] for row in _secret_value_rows()] == ["sign_in_too_old"]
        assert _approval_requests() == 0

        waiting = client.get(
            "/ui/vault/read", params=_fields(page.text), headers={"HX-Request": "true"}
        )

    assert 'data-vault-error="awaiting_approval"' in waiting.text
    assert "data-vault-show-value" in waiting.text
    assert _approval_requests() == 1
    assert _SECRET_VALUE not in refused.text + page.text + waiting.text


def test_a_sign_in_that_got_too_old_during_the_read_comes_back_to_the_same_form() -> None:
    """The second refusal of the read builds its link in the same way as the first."""
    context = {"target": "example-vault", "mount": "kv", "path": "app/db"}
    link = vault_value_read._sign_in_url(context)
    return_to = dict(parse_qsl(urlsplit(link).query))["return_to"]
    assert dict(parse_qsl(urlsplit(return_to).query)) == {"signed_in": "1", **context}


@pytest.mark.parametrize("second_sign_in_age", [None, 301], ids=["none", "too-old"])
def test_the_address_alone_does_not_say_that_the_person_signed_in(
    second_sign_in_age: int | None,
) -> None:
    """An old or a made-up address fills in the form, and shows no note and no button."""
    page = _open_page(
        vault_page_after_sign_in("example-vault", "kv", "app/db"),
        second_sign_in_age=second_sign_in_age,
    )
    assert page.status_code == 200, page.text
    assert _fields(page.text) == {"target": "example-vault", "mount": "kv", "path": "app/db"}
    assert _NOTE not in page.text
    assert _BUTTON not in page.text
    assert _secret_value_rows() == []


@pytest.mark.parametrize("query", ["", "?signed_in=0", "?signed_in=true", "?signed_in="])
def test_without_the_mark_a_fresh_sign_in_shows_the_page_as_before(query: str) -> None:
    page = _open_page(f"/ui/vault{query}")
    assert page.status_code == 200, page.text
    assert _fields(page.text) == {
        "target": "",
        "mount": "secret",
        "path": _tenant_path(_TENANT_A),
    }
    assert _NOTE not in page.text


def test_fields_that_are_too_long_for_the_sign_in_are_left_out_and_the_note_says_so() -> None:
    """A path at the limit of the form can be longer than the sign-in takes once it is encoded."""
    address = vault_page_after_sign_in("", "secret", "é" * 1024)
    assert address == "/ui/vault?signed_in=1"

    page = _open_page(address)
    assert _fields(page.text)["path"] == _tenant_path(_TENANT_A)
    assert _NOTE in page.text
    assert "too long to keep. Fill in the form again" in page.text
    assert _BUTTON not in page.text


def test_empty_fields_stay_empty() -> None:
    """A person who cleared the form gets the empty form back, not the default path."""
    page = _open_page(vault_page_after_sign_in("", "", ""))
    assert _fields(page.text) == {"target": "", "mount": "", "path": ""}


def test_markup_in_the_address_stays_text() -> None:
    markup = '"><script>alert(1)</script>'
    page = _open_page(vault_page_after_sign_in(markup, markup, markup))
    assert page.status_code == 200, page.text
    assert _fields(page.text) == {"target": markup, "mount": markup, "path": markup}
    assert "<script>alert(1)" not in page.text


@pytest.mark.parametrize(
    "field", [{"target": "x" * 257}, {"mount": "x" * 257}, {"path": "x" * 1025}]
)
def test_a_field_above_its_limit_is_refused(field: dict[str, str]) -> None:
    assert _open_page(f"/ui/vault?{urlencode(field)}").status_code == 422


def test_an_address_of_another_tenant_shows_no_value_of_that_tenant(
    monkeypatch: pytest.MonkeyPatch, _stub_embedding_service: AsyncMock
) -> None:
    """A person of tenant B opens an address with a path of tenant A.

    The page fills in the form and does nothing else. A click on the button
    asks in tenant B, and also with an approval the read is refused.
    """
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_vault_descriptor()
    _register_vault(_stub_embedding_service)
    install_fake_client(monkeypatch, secret={"password": _SECRET_VALUE}, kv_version=4)
    client, mock = _client_with_role(
        tenant_id=_TENANT_B, operator_sub="op-of-b", role=TenantRole.OPERATOR
    )
    address = vault_page_after_sign_in("", "secret", _tenant_path(_TENANT_A, "app/db"))
    with mock:
        page = client.get(address)
        assert page.status_code == 200, page.text
        assert _secret_value_rows() == []
        assert _approval_requests() == 0

        waiting = client.get(
            "/ui/vault/read", params=_fields(page.text), headers={"HX-Request": "true"}
        )
        match = re.search(r"data-approval-request-id>([0-9a-f-]{36})<", waiting.text)
        assert match is not None, waiting.text
        # The approver of the shared step is of tenant B here.
        monkeypatch.setattr(vault_ui, "_TENANT_A", _TENANT_B)
        vault_ui._approve(match.group(1))
        shown = vault_ui._show_value(client, match.group(1))
    assert "VaultTenantScopeError" in shown.text
    assert 'data-vault-secret="ok"' not in shown.text
    assert _SECRET_VALUE not in page.text + waiting.text + shown.text
