# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/palette``, the list of the command palette: who finds what, and errors.

The sessions hold real signed access tokens. What the dialog does with the list
is tested in a browser (``tests/browser/palette_browser.py``).
"""

from __future__ import annotations

import asyncio
import html
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock, call

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    ApprovalRequest,
    RunbookTemplate,
    ServicePrincipalReadScope,
    Target,
    Tenant,
)
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.navigation import WORKSPACES
from meho_backplane.ui.routes import palette
from tests import test_ui_operator_read_floor as floor_tests
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_ui_operator_read_floor import _client

_bff_env = floor_tests._bff_env

_URL = "/ui/palette"
_ONE, _TWO = uuid.UUID(int=1), uuid.UUID(int=2)
_KEY = make_rsa_keypair("kid-palette")
_SERVICE_SUB = "login-service"
_SECRET = "made-up-password-5522"
_HOSTILE = "<img src=x onerror=alert(1)>\"'{{7*7}}"
_NOW = datetime(2026, 12, 1, 9, 30, 15, 123456, tzinfo=UTC)


def _target(tenant: uuid.UUID, name: str, **more: Any) -> Target:
    values = {"product": "vcenter", "host": f"{name}.example", "secret_ref": f"kv/{_SECRET}"}
    return Target(id=uuid.uuid4(), tenant_id=tenant, name=name, **{**values, **more})


def _approval(tenant: uuid.UUID, op_id: str, **more: Any) -> ApprovalRequest:
    return ApprovalRequest(
        id=uuid.uuid4(),
        tenant_id=tenant,
        principal_sub="made-up-requester",
        op_id=op_id,
        connector_id="notes-1.x",
        params_hash="0" * 64,
        params={"password": _SECRET},
        proposed_effect={"value": _SECRET},
        **{"created_at": _NOW, **more},
    )


def _agent(tenant: uuid.UUID, name: str, **more: Any) -> AgentDefinition:
    return AgentDefinition(
        tenant_id=tenant,
        name=name,
        identity_ref="made-up",
        model_tier="standard",
        system_prompt=f"Keep {_SECRET} to yourself.",
        turn_budget=5,
        created_by_sub="made-up-admin",
        **more,
    )


def _runbook(tenant: uuid.UUID, slug: str, version: int = 1, **more: Any) -> RunbookTemplate:
    return RunbookTemplate(
        tenant_id=tenant,
        slug=slug,
        version=version,
        description=f"About {_SECRET}.",
        created_by="made-up-admin",
        edited_by="made-up-admin",
        steps=[],
        **{"title": f"Title of {slug}", "status": "published", **more},
    )


def _save(*rows: Any) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for tenant in (_ONE, _TWO):
                if await session.get(Tenant, tenant) is None:
                    session.add(Tenant(id=tenant, slug=f"t{tenant.int}", name="Made up"))
            await session.flush()
            session.add_all(rows)

    asyncio.run(_do())


@contextmanager
def _signed_in(
    tenant: uuid.UUID,
    role: TenantRole,
    *,
    service: bool = False,
    platform_admin: bool = False,
) -> Iterator[TestClient]:
    sub = _SERVICE_SUB if service else f"login-{role.value}"
    token = mint_token(
        _KEY,
        sub=sub,
        tenant_id=str(tenant),
        tenant_role=role.value,
        platform_admin=platform_admin,
        principal_kind="service" if service else None,
        extra_claims={"azp": f"{sub}-client"} if service else None,
    )

    async def _session() -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            row = await create_session(
                session,
                operator_sub=sub,
                tenant_id=tenant,
                access_token=token,
                refresh_token="made-up-refresh-token",
                lifetime=timedelta(hours=1),
            )
            return row.id

    session_id = asyncio.run(_session())
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(_KEY))
        yield _client(session_id)


def _ask(
    text: str | None, tenant: uuid.UUID = _ONE, role: TenantRole = TenantRole.OPERATOR, **who: Any
) -> httpx.Response:
    with _signed_in(tenant, role, **who) as client:
        params = {} if text is None else {"q": text}
        return client.get(_URL, params=params, headers={"HX-Request": "true"})


def _links(response: httpx.Response, kind: str | None = None) -> list[str]:
    """The addresses in the answer, of one kind or of all."""
    assert response.status_code == 200, response.text
    found = re.findall(r'href="([^"]*)"\s+data-palette-option="([a-z]+)"', response.text)
    assert len(found) == response.text.count("<a")
    return [html.unescape(href) for href, of in found if kind in (None, of)]


@pytest.fixture
def two_tenants(_bff_env: None) -> dict[uuid.UUID, ApprovalRequest]:
    """One record of each kind in both tenants, all with the word ``harbour``."""
    asked = {tenant: _approval(tenant, "harbour.item.change") for tenant in (_ONE, _TWO)}
    for tenant in (_ONE, _TWO):
        _save(
            _target(tenant, f"harbour-{tenant.int}"),
            _target(tenant, "harbour-same", host=f"host-{tenant.int}.example"),
            asked[tenant],
            _agent(tenant, f"harbour-agent-{tenant.int}"),
            _runbook(tenant, f"harbour-book-{tenant.int}"),
        )
    return asked


# -- what is found -----------------------------------------------------------


def test_one_word_finds_every_kind_of_record_of_the_own_tenant_only(
    two_tenants: dict[uuid.UUID, ApprovalRequest],
) -> None:
    for mine, other in ((_ONE, _TWO), (_TWO, _ONE)):
        response = _ask("harbour", mine)
        assert _links(response) == [
            f"/ui/connectors/target/harbour-{mine.int}",
            "/ui/connectors/target/harbour-same",
            f"/ui/approvals?open={two_tenants[mine].id}",
            f"/ui/agents/harbour-agent-{mine.int}",
            f"/ui/runbooks/harbour-book-{mine.int}",
        ]
        assert response.headers["cache-control"] == "no-store"
        for hidden in (
            f"harbour-{other.int}",
            f"host-{other.int}",
            f"agent-{other.int}",
            f"book-{other.int}",
            str(two_tenants[other].id),
        ):
            assert hidden not in response.text


def test_a_target_name_from_another_tenant_is_not_used_for_an_approval(_bff_env: None) -> None:
    foreign = _target(_TWO, "foreign-target")
    _save(foreign, _approval(_ONE, "item.change", target_id=foreign.id))
    assert _links(_ask("foreign"), "approvals") == []
    assert "foreign-target" not in _ask("item.change").text


def test_no_secret_is_shown_and_no_search_can_tell_that_there_is_one(
    two_tenants: dict[uuid.UUID, ApprovalRequest],
) -> None:
    assert _SECRET not in _ask("harbour").text
    assert _SECRET not in _ask(None).text
    # The text itself is on the page, as what was searched. No record is.
    assert _links(_ask(_SECRET)) == []
    assert _links(_ask("made-up-requester")) == []


def test_the_first_list_has_the_waiting_requests_and_the_pages(
    two_tenants: dict[uuid.UUID, ApprovalRequest],
) -> None:
    for text in (None, "", "   "):
        links = _links(_ask(text))
        assert links[0] == f"/ui/approvals?open={two_tenants[_ONE].id}"
        assert links[1:3] == ["/ui/", "/ui/get-started"]
        assert not any(link.startswith("/ui/connectors/target/") for link in links)


def test_a_time_is_shown_without_fractions_and_says_utc(_bff_env: None) -> None:
    _save(_approval(_ONE, "item.change", work_ref="gh:example/repo#7"))
    assert "notes-1.x · 2026-12-01 09:30 UTC · gh:example/repo#7" in _ask("item").text


def test_only_waiting_requests_live_targets_and_the_newest_runbook_are_found(
    _bff_env: None,
) -> None:
    _save(
        _approval(_ONE, "quay.done", status="approved"),
        _target(_ONE, "quay-gone", deleted_at=_NOW),
        _runbook(_ONE, "quay-book", 1, title="Old quay title"),
        _runbook(_ONE, "quay-book", 2, title="New quay title", status="draft"),
    )
    response = _ask("quay")
    assert _links(response) == ["/ui/runbooks/quay-book"]
    assert "New quay title" in response.text
    assert "quay-book · draft" in response.text
    assert _links(_ask("old quay")) == []


def test_the_whole_name_comes_first_then_its_start_then_the_rest(_bff_env: None) -> None:
    _save(*(_target(_ONE, name) for name in ("a-dock", "dock-2", "Dock", "x", "dock-10")))
    assert _links(_ask("dock"), "targets") == [
        f"/ui/connectors/target/{name}" for name in ("Dock", "dock-10", "dock-2", "a-dock")
    ]


def test_every_word_must_match_and_wildcards_are_plain_letters(_bff_env: None) -> None:
    _save(_target(_ONE, "pier-1", product="nsx"), _target(_ONE, "pier-2"), _target(_ONE, "p%r_1"))
    assert _links(_ask("  nsx   PIER ")) == ["/ui/connectors/target/pier-1"]
    assert _links(_ask("pier-2.example")) == ["/ui/connectors/target/pier-2"]
    assert _links(_ask("pier nothing")) == []
    _save(_target(_ONE, "buoy", aliases=["old-pier-name", "other"]))
    assert _links(_ask("old-pier")) == ["/ui/connectors/target/buoy"]
    assert _links(_ask("%")) == ["/ui/connectors/target/p%25r_1"]
    assert _links(_ask("r_"), "targets") == ["/ui/connectors/target/p%25r_1"]


def test_more_matches_than_fit_say_how_many_there_are(_bff_env: None) -> None:
    most = palette.MAX_PER_KIND
    _save(*(_target(_ONE, f"berth-{n}") for n in range(most)))
    full = _ask("berth")
    assert len(_links(full, "targets")) == most
    assert _links(full, "all") == []

    _save(*(_target(_ONE, f"berth-more-{n}") for n in range(3)), _target(_TWO, "berth-other"))
    cut = _ask("berth")
    assert len(_links(cut, "targets")) == most
    assert _links(cut, "all") == ["/ui/connectors"]
    assert f"{most} of {most + 3} shown" in cut.text
    assert f'data-palette-total="{most + 3}"' in cut.text


# -- names that are not what they look like ----------------------------------


def test_a_hostile_name_and_a_hostile_text_are_plain_text(_bff_env: None) -> None:
    _save(
        _target(_ONE, _HOSTILE, product=_HOSTILE),
        _approval(_ONE, _HOSTILE, work_ref=_HOSTILE),
        _agent(_ONE, _HOSTILE),
        _runbook(_ONE, _HOSTILE, title=_HOSTILE),
    )
    found = _ask("onerror")
    assert len(_links(found)) == 4
    empty = _ask(_HOSTILE + " nothing")
    assert "Nothing matches" in empty.text
    for response in (found, empty):
        assert "<img" not in response.text
        assert "&lt;img src=x onerror=alert(1)&gt;" in response.text
        assert "{{7*7}}" in response.text


@pytest.mark.parametrize("name", ["a/b", "a#b", "a?b=1", "../../auth/logout", "javascript:x", "ü"])
def test_a_name_cannot_change_where_a_link_goes(_bff_env: None, name: str) -> None:
    _save(_target(_ONE, name))
    (link,) = _links(_ask(name), "targets")
    address = httpx.URL("https://meho.test" + link)
    assert address.raw_path.decode().count("/") == 4
    assert (address.query, address.fragment) == (b"", "")
    assert address.path == f"/ui/connectors/target/{name}"


# -- who may see what --------------------------------------------------------


def test_a_reader_finds_no_record_and_only_the_pages_a_reader_opens(
    two_tenants: dict[uuid.UUID, ApprovalRequest],
) -> None:
    reader = TenantRole.READ_ONLY
    assert _links(_ask("harbour", role=reader)) == []
    assert _links(_ask(None, role=reader)) == [
        "/ui/",
        "/ui/automation",
        "/ui/memory",
        "/ui/settings/general",
        "/ui/account",
    ]


@pytest.mark.parametrize(
    ("role", "platform_admin"),
    [
        (TenantRole.READ_ONLY, False),
        (TenantRole.OPERATOR, False),
        (TenantRole.TENANT_ADMIN, False),
        (TenantRole.READ_ONLY, True),
    ],
)
def test_the_palette_offers_exactly_the_pages_that_open(
    _bff_env: None, role: TenantRole, platform_admin: bool
) -> None:
    """Ask every page itself, so the roles of the navigation cannot go out of date."""
    _save()
    with _signed_in(_ONE, role, platform_admin=platform_admin) as client:
        offered = set(_links(client.get(_URL), "pages"))
        opens = {p.href for p in palette.PAGES if client.get(p.href).status_code != 403}
    assert offered == opens


def test_an_admin_finds_every_page_of_the_navigation_in_its_order(_bff_env: None) -> None:
    _save()
    navigation = [page.href for workspace in WORKSPACES for page in workspace.all_pages]
    assert _links(_ask(None, role=TenantRole.TENANT_ADMIN)) == navigation


def test_the_name_of_a_workspace_finds_its_pages(_bff_env: None) -> None:
    _save()
    assert _links(_ask("infrastructure")) == [
        "/ui/connectors",
        "/ui/topology/estate",
        "/ui/connectors/registry",
        "/ui/runners",
        "/ui/pairing",
    ]
    # Event sources and the add-on have no tab of their own, and are found too.
    assert _links(_ask("automation")) == [
        "/ui/automation",
        "/ui/checks",
        "/ui/runbooks",
        "/ui/scheduler",
        "/ui/event-sources",
    ]
    assert _links(_ask("event sources")) == ["/ui/event-sources"]
    assert _links(_ask("INFRASTRUCTURE topo")) == ["/ui/topology/estate"]
    # A page with that name comes before the others of the workspace.
    assert _links(_ask("agents"))[0] == "/ui/agents"
    # Only the pages that open: Policy, Risk levels and Blocked people are for an Admin.
    assert _links(_ask("access")) == ["/ui/grants", "/ui/roles"]
    assert _links(_ask("access", role=TenantRole.TENANT_ADMIN)) == [
        "/ui/policy",
        "/ui/grants",
        "/ui/policy/risk-levels",
        "/ui/roles",
        "/ui/blocked-people",
    ]
    assert _links(_ask("access", role=TenantRole.READ_ONLY)) == []
    # The Settings file is for an Admin too.
    settings = [
        "/ui/settings/general",
        "/ui/vault",
        "/ui/vault/status",
        "/ui/keycloak",
        "/ui/keycloak/users",
        "/ui/account",
    ]
    assert _links(_ask("settings")) == settings
    assert set(_links(_ask("settings", role=TenantRole.TENANT_ADMIN))) == {
        *settings,
        "/ui/settings",
    }
    assert _links(_ask("settings", role=TenantRole.READ_ONLY)) == [
        "/ui/settings/general",
        "/ui/account",
    ]
    assert _links(_ask("knowledge", role=TenantRole.READ_ONLY)) == ["/ui/memory"]


def test_the_old_name_of_a_page_still_finds_it(_bff_env: None) -> None:
    _save()
    found = _ask("knowledge base")
    assert _links(found) == ["/ui/kb"]
    # The answer has the name that the tab has now.
    assert "Articles" in found.text
    assert _links(_ask("docs corpus")) == ["/ui/corpus"]
    assert _links(_ask("passkeys")) == ["/ui/account"]
    # The old name opens nothing that the role may not open.
    assert _links(_ask("knowledge base", role=TenantRole.READ_ONLY)) == []


def test_a_page_shows_its_workspace_unless_it_has_the_same_name(_bff_env: None) -> None:
    _save()
    assert 'title="Automation"' in _ask("sensors").text
    # The page, and beside the two others an Operator opens: Agent grants is for an Admin.
    assert _ask("agents").text.count('title="Agents"') == 3
    assert _ask("agents", role=TenantRole.TENANT_ADMIN).text.count('title="Agents"') == 4


def test_the_read_scope_of_a_service_login_holds(_bff_env: None) -> None:
    _save(_target(_ONE, "lock-a"), _target(_ONE, "lock-b"))
    assert len(_links(_ask("lock", service=True), "targets")) == 2
    _save(
        ServicePrincipalReadScope(
            tenant_id=_ONE,
            principal_sub=_SERVICE_SUB,
            entries=[{"target_name_pattern": "*-b"}],
            set_by_sub="person-admin",
            set_at=_NOW,
        )
    )
    assert _links(_ask("lock", service=True), "targets") == ["/ui/connectors/target/lock-b"]
    assert _links(_ask("lock-a", service=True), "targets") == []


def test_nobody_finds_anything_without_a_session(
    two_tenants: dict[uuid.UUID, ApprovalRequest],
) -> None:
    response = _client(uuid.uuid4()).get(_URL, params={"q": "harbour"})
    assert response.status_code in (302, 303, 401)
    assert "harbour-1" not in response.text


# -- what goes wrong ---------------------------------------------------------


@pytest.mark.parametrize(
    "read", ["_find_targets", "_find_approvals", "_find_agents", "_find_runbooks"]
)
@pytest.mark.parametrize(
    "error", [OperationalError(_SECRET, {}, Exception(_SECRET)), OSError(_SECRET)]
)
def test_one_failed_read_is_a_503_and_never_a_shorter_list(
    two_tenants: dict[uuid.UUID, ApprovalRequest],
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    error: Exception,
) -> None:
    async def _fails(*_: Any) -> None:
        raise error

    monkeypatch.setattr(palette, read, _fails)
    # Not ``capture_logs``: a logger that an earlier test used does not see it.
    log = Mock()
    monkeypatch.setattr(palette, "_log", log)
    response = _ask("harbour")
    assert (response.status_code, response.json()) == (503, {"detail": "palette_unavailable"})
    assert response.headers["cache-control"] == "no-store"
    # The whole line: neither the error text nor the search text is in it.
    assert log.mock_calls == [
        call.warning(
            "ui_palette_unavailable", tenant_id=str(_ONE), error_class=type(error).__name__
        )
    ]


@pytest.mark.parametrize("text", ["a\x00b", "a" * (palette.MAX_TEXT_LENGTH + 1)])
def test_a_text_that_cannot_match_gets_422(_bff_env: None, text: str) -> None:
    _save()
    assert _ask(text).status_code == 422
