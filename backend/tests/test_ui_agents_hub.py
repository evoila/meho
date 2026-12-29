# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Agents workspace: the tabs of one agent, and lists that say when they are cut.

Two tenants have an agent with the same name. Each must see its own runs, login
and grants on every tab, and nothing of the other.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import respx
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    AgentPermission,
    AgentPrincipal,
    AgentRun,
    Target,
    Tenant,
)
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, mint_csrf_token
from meho_backplane.ui.routes.agents import agent_tabs, principals_views, views
from meho_backplane.ui.routes.agents.grants import views as grant_views
from tests._console_app import console_app, console_app_guard  # noqa: F401
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_ui_operator_read_floor import _bff_env  # noqa: F401

_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_WORD = {_A: "amber", _B: "cobalt"}
_SECRET = "made-up-password-7734"
_KEY = make_rsa_keypair("kid-agents-hub")
_NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
_TABS = ("", "/runs", "/identity", "/grants")
ADMIN, OPERATOR = TenantRole.TENANT_ADMIN, TenantRole.OPERATOR


def _save(*rows: Any) -> None:
    async def run() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(rows)

    asyncio.run(run())


def _agent(name: str, tenant: uuid.UUID, login: str) -> AgentDefinition:
    return AgentDefinition(
        id=uuid.uuid4(),
        tenant_id=tenant,
        name=name,
        identity_ref=login,
        model_tier="standard",
        system_prompt=f"First line\n{_SECRET}",
        toolset={},
        turn_budget=5,
        enabled=True,
        created_by_sub="made-up-admin",
    )


def _login(client_id: str, tenant: uuid.UUID, *, revoked: bool = False) -> AgentPrincipal:
    return AgentPrincipal(
        tenant_id=tenant,
        name=client_id.removeprefix("agent:"),
        keycloak_client_id=client_id,
        keycloak_internal_id=_SECRET,
        owner_sub=f"{_WORD[tenant]}-owner",
        created_by_sub="made-up-admin",
        revoked=revoked,
    )


def _grant(login: str, tenant: uuid.UUID, op: str, **more: Any) -> AgentPermission:
    return AgentPermission(
        **{
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "principal_sub": login,
            "op_pattern": op,
            "target_scope": "*",
            "verdict": "auto-execute",
            "created_by_sub": "made-up-admin",
        }
        | more
    )


def _run(agent: AgentDefinition, **more: Any) -> AgentRun:
    return AgentRun(
        **{
            "id": uuid.uuid4(),
            "agent_definition_id": agent.id,
            "tenant_id": agent.tenant_id,
            "identity_sub": "made-up-operator",
            "trigger": "direct",
            "model_tier": "standard",
            "status": "succeeded",
            "turns": 1,
            "output": {"text": _SECRET},
            "created_at": _NOW,
        }
        | more
    )


@pytest.fixture
def two_tenants(_bff_env: None) -> dict[uuid.UUID, dict[str, str]]:  # noqa: F811
    """The agent "triage" in both tenants, each with its own login, run and grant."""
    _save(*(Tenant(id=t, slug=w, name=w) for t, w in _WORD.items()))
    found = {}
    for tenant, word in _WORD.items():
        agent = _agent("triage", tenant, f"agent:{word}-login")
        run = _run(agent)
        found[tenant] = {"run": str(run.id)}
        _save(agent, _login(f"agent:{word}-login", tenant))
        _save(run, _grant(f"agent:{word}-login", tenant, f"{word}.item.read"))
    return found


def _call(
    path: str,
    *,
    tenant: uuid.UUID = _A,
    role: TenantRole = ADMIN,
    data: dict[str, str] | None = None,
    htmx: bool = False,
) -> httpx.Response:
    """GET *path*, or POST *data* to it, as a person of *tenant*."""
    sub = "made-up-person"
    token = mint_token(_KEY, sub=sub, tenant_id=str(tenant), tenant_role=role.value)

    async def session() -> uuid.UUID:
        async with get_sessionmaker()() as db, db.begin():
            row = await create_session(
                db,
                operator_sub=sub,
                tenant_id=tenant,
                access_token=token,
                refresh_token="made-up-refresh-token",
                lifetime=timedelta(hours=1),
            )
            return row.id

    session_id = str(asyncio.run(session()))
    headers = {"HX-Request": "true"} if htmx or data is not None else {}
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(_KEY))
        client = TestClient(console_app(), follow_redirects=False, raise_server_exceptions=False)
        client.cookies.set(SESSION_COOKIE_NAME, session_id)
        if data is None:
            return client.get(path, headers=headers)
        csrf = mint_csrf_token(session_id)
        client.cookies.set(CSRF_COOKIE_NAME, csrf)
        return client.post(path, data=data, headers=headers | {"X-CSRF-Token": csrf})


def _page(path: str, **more: Any) -> str:
    response = _call(path, **more)
    assert response.status_code == 200, response.text[:500]
    return response.text


def _tabs(page: str) -> dict[str, bool]:
    """The tabs of the agent -> whether the page is on that tab."""
    nav = re.search(r'<nav[^>]*aria-label="Pages of this agent">.*?</nav>', page, re.S)
    assert nav is not None
    links = re.findall(r'<a class="[^"]*" href="([^"]+)"([^>]*)>', nav.group(0))
    return {href: "aria-current" in rest for href, rest in links}


# --- the tabs ------------------------------------------------------------------


@pytest.mark.parametrize("tab", _TABS)
def test_every_tab_has_the_header_and_marks_itself(two_tenants: Any, tab: str) -> None:
    page = _page(f"/ui/agents/triage{tab}")

    assert _tabs(page) == {f"/ui/agents/triage{t}": t == tab for t in _TABS}
    assert re.search(r"<h1[^>]*>triage</h1>", page)
    for action in ("run", "edit", "disable", "delete"):
        assert f'data-action="{action}"' in page


def test_the_run_console_is_a_page_of_the_agent_under_runs(two_tenants: Any) -> None:
    page = _page("/ui/agents/triage/run")

    assert [href for href, current in _tabs(page).items() if current] == ["/ui/agents/triage/runs"]
    assert 'data-form="agent-run"' in page


def test_an_operator_sees_no_grants_tab_and_no_admin_action(two_tenants: Any) -> None:
    for tab in ("", "/runs", "/identity", "/run"):
        page = _page(f"/ui/agents/triage{tab}", role=OPERATOR)
        assert "/ui/agents/triage/grants" not in _tabs(page)
        assert 'data-action="edit"' not in page
        assert 'data-action="delete"' not in page

    refused = _call("/ui/agents/triage/grants", role=OPERATOR)
    assert refused.status_code == 403
    assert "amber.item.read" not in refused.text


def test_a_reader_opens_no_tab(two_tenants: Any) -> None:
    for tab in _TABS:
        refused = _call(f"/ui/agents/triage{tab}", role=TenantRole.READ_ONLY)
        assert refused.status_code == 403
        assert "amber" not in refused.text


# --- a second tenant -----------------------------------------------------------


@pytest.mark.parametrize("tenant", [_A, _B])
def test_the_same_name_in_two_tenants_shows_only_the_own_records(
    two_tenants: dict[uuid.UUID, dict[str, str]], tenant: uuid.UUID
) -> None:
    other = _B if tenant == _A else _A
    pages = {tab: _page(f"/ui/agents/triage{tab}", tenant=tenant) for tab in _TABS}

    assert two_tenants[tenant]["run"] in pages["/runs"]
    assert f"agent:{_WORD[tenant]}-login" in pages["/identity"]
    assert f"{_WORD[tenant]}.item.read" in pages["/grants"]
    lists = [
        _page(f"/ui/agents{p}", tenant=tenant) for p in ("", "/runs", "/principals", "/grants")
    ]
    for page in (*pages.values(), *lists):
        assert _WORD[other] not in page
        assert two_tenants[other]["run"] not in page


def test_an_agent_of_another_tenant_is_not_found_on_any_tab_or_form(two_tenants: Any) -> None:
    _save(_agent("only-cobalt", _B, "agent:cobalt-login"))

    paths = [f"/ui/agents/only-cobalt{tab}" for tab in (*_TABS, "/run")]
    paths += [f"/ui/agents/grants/{mode}?agent=only-cobalt" for mode in ("create", "elevate")]
    for path in paths:
        missing = _call(path)
        assert missing.status_code == 404, path
        assert "cobalt-login" not in missing.text
    assert 'id="agent-runs-table"' in _page("/ui/agents/runs?agent=only-cobalt")
    assert two_tenants[_B]["run"] not in _page("/ui/agents/runs?agent=only-cobalt")


# --- secrets -------------------------------------------------------------------


def test_only_the_overview_shows_the_prompt_and_no_page_shows_the_internal_id(
    two_tenants: Any,
) -> None:
    assert _page("/ui/agents/triage").count(_SECRET) == 1
    paths = [f"/ui/agents/triage{tab}" for tab in ("/runs", "/identity", "/grants", "/run")]
    paths += ["/ui/agents", "/ui/agents/runs", "/ui/agents/principals", "/ui/agents/grants"]
    for path in paths:
        assert _SECRET not in _page(path), path


# --- identity ------------------------------------------------------------------


def test_the_identity_tab_says_when_the_login_is_revoked_or_not_registered(
    two_tenants: Any,
) -> None:
    _save(_agent("stopped", _A, "agent:gone"), _login("agent:gone", _A, revoked=True))
    # Registered in the other tenant only: for this one it is not registered.
    _save(_agent("lost", _A, "agent:cobalt-login"))

    assert "is revoked" not in _page("/ui/agents/triage/identity")
    assert "The login of this agent is revoked" in _page("/ui/agents/stopped/identity")
    lost = _page("/ui/agents/lost/identity")
    assert "The login of this agent is not registered" in lost
    assert "cobalt-owner" not in lost


def test_the_agents_of_one_login_are_listed_on_both_sides(two_tenants: Any) -> None:
    _save(*(_agent(f"twin-{n}", _A, "agent:amber-login") for n in range(4)))

    identity = _page("/ui/agents/twin-0/identity")
    assert 'href="/ui/agents/triage"' in identity
    assert 'href="/ui/agents/twin-3"' in identity
    principals = _page("/ui/agents/principals")
    assert 'href="/ui/agents/triage"' in principals
    assert "and 2 more" in principals


def test_the_names_of_one_login_are_bounded_and_the_count_is_complete(
    two_tenants: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_tabs, "AGENTS_PER_LOGIN", 4)
    _save(*(_agent(f"twin-{n}", _A, "agent:amber-login") for n in range(9)))
    _save(_agent("solo", _A, "agent:solo"), _agent("far", _B, "agent:amber-login"))

    found = asyncio.run(
        agent_tabs.agents_by_login(_A, ["agent:amber-login", "agent:solo", "agent:nobody"])
    )
    assert found == {
        "agent:amber-login": agent_tabs.LoginAgents(("triage", "twin-0", "twin-1", "twin-2"), 10),
        "agent:solo": agent_tabs.LoginAgents(("solo",), 1),
    }
    # The agent of the page is not one of the others, also not in the count.
    identity = _page("/ui/agents/twin-0/identity")
    assert 'href="/ui/agents/twin-3"' in identity
    assert 'href="/ui/agents/twin-4"' not in identity
    assert "and 5 more" in identity
    assert "and 7 more" in _page("/ui/agents/principals")


def test_no_login_asks_the_database_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> None:
        raise AssertionError("a query for no login")

    monkeypatch.setattr(agent_tabs, "get_sessionmaker", fail)
    assert asyncio.run(agent_tabs.agents_by_login(_A, [])) == {}


def test_the_login_of_the_identity_tab_has_no_internal_id_and_a_utc_time(two_tenants: Any) -> None:
    login = asyncio.run(agent_tabs._login_of(_A, "agent:amber-login"))
    assert login is not None
    assert set(login) == {"name", "owner_sub", "created_by_sub", "revoked", "created_at"}
    created = login["created_at"]
    assert isinstance(created, datetime)
    assert created.utcoffset() == timedelta(0)
    assert asyncio.run(agent_tabs._login_of(_A, "agent:cobalt-login")) is None


# --- runs ----------------------------------------------------------------------


def _many_runs(tenant: uuid.UUID, count: int) -> set[str]:
    """*count* runs of one new agent, all of the same moment."""
    agent = _agent("busy", tenant, "agent:amber-login")
    runs = [_run(agent, status="failed") for _ in range(count)]
    _save(agent)
    _save(*runs)
    return {str(run.id) for run in runs}


@pytest.mark.parametrize(
    "start", ["/ui/agents/busy/runs", "/ui/agents/runs?agent=busy&status=failed"]
)
def test_the_pages_lose_and_repeat_no_run(two_tenants: Any, start: str) -> None:
    expected = _many_runs(_A, 120)

    seen: list[str] = []
    path: str | None = start
    pages = 0
    while path is not None:
        page = _page(path)
        pages += 1
        seen += re.findall(r'data-run-id="([^"]+)"', page)
        older = re.search(r'<a href="([^"]+)"[^>]*rel="next"', page)
        path = older.group(1).replace("&amp;", "&") if older else None
    assert pages == 3
    assert len(seen) == 120
    assert set(seen) == expected


def test_the_last_page_the_console_opens_says_that_older_runs_exist(
    two_tenants: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from meho_backplane.ui.routes.agents.runs import pages

    _many_runs(_A, 5)
    monkeypatch.setattr(pages, "PAGE_SIZE", 2)
    monkeypatch.setattr(pages, "MAX_OFFSET", 2)

    first, last = _page("/ui/agents/busy/runs"), _page("/ui/agents/busy/runs?offset=2")
    assert "Older runs exist" not in first
    assert 'rel="next"' in first
    assert "Older runs exist" in last
    assert 'rel="next"' not in last
    assert 'rel="prev"' in last


@pytest.mark.parametrize("offset", ["-1", "10001", "x", "1.5"])
def test_a_wrong_start_is_refused(two_tenants: Any, offset: str) -> None:
    for path in ("/ui/agents/triage/runs", "/ui/agents/runs"):
        assert _call(f"{path}?offset={offset}").status_code == 422


def test_an_unknown_agent_finds_no_runs_and_an_empty_filter_finds_all(two_tenants: Any) -> None:
    mine = two_tenants[_A]["run"]
    assert "No agent runs match" in _page("/ui/agents/runs?agent=nobody")
    assert mine in _page("/ui/agents/runs?agent=&status=&work_ref=")
    assert mine in _page("/ui/agents/runs?agent=%20triage%20")
    assert _call("/ui/agents/runs?agent=a%00b").status_code == 422
    assert _call(f"/ui/agents/runs?agent={'a' * 129}").status_code == 422


# --- grants --------------------------------------------------------------------


def test_the_grants_tab_names_targets_and_leaves_ended_grants_out(two_tenants: Any) -> None:
    def target(tenant: uuid.UUID) -> Target:
        return Target(
            id=uuid.uuid4(),
            tenant_id=tenant,
            name=f"{_WORD[tenant]}-vault",
            product="vault",
            host="vault.example.test",
        )

    mine, other = target(_A), target(_B)
    _save(mine, other)
    login = "agent:amber-login"
    now = datetime.now(UTC)
    _save(
        _grant(login, _A, "own.target", target_scope=str(mine.id)),
        # A target of another tenant: its name must not show.
        _grant(login, _A, "other.target", target_scope=str(other.id), verdict="deny"),
        _grant(login, _A, "ended.one", expires_at=now - timedelta(hours=1)),
    )

    tab, all_grants = _page("/ui/agents/triage/grants"), _page("/ui/agents/grants")
    for page in (tab, all_grants):
        assert "amber-vault" in page
        assert "other.target" in page
        assert "cobalt-vault" not in page
        assert "ended.one" not in page
    assert "a target that no longer exists" in tab


def test_grants_that_cannot_be_read_are_an_error_and_not_an_empty_tab(
    two_tenants: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_: Any) -> None:
        raise OperationalError(_SECRET, {}, Exception(_SECRET))

    monkeypatch.setattr(agent_tabs, "load_live_grants", fail)
    response = _call("/ui/agents/triage/grants")

    assert response.status_code >= 500
    assert "no live grants" not in response.text
    assert _SECRET not in response.text


@pytest.mark.parametrize("mode", ["create", "elevate"])
def test_a_grant_form_of_an_agent_knows_the_principal(two_tenants: Any, mode: str) -> None:
    tab = _page("/ui/agents/triage/grants")
    assert f'hx-get="/ui/agents/grants/{mode}?agent=triage"' in tab

    form = _page(f"/ui/agents/grants/{mode}?agent=triage", htmx=True)
    (field,) = re.findall(r'<input[^>]*name="principal_sub"[^>]*>', form)
    assert 'value="agent:amber-login"' in field
    assert "readonly" in field
    # Without an agent the field is a search field.
    (field,) = re.findall(
        r'<input[^>]*name="principal_sub"[^>]*>', _page(f"/ui/agents/grants/{mode}", htmx=True)
    )
    assert "readonly" not in field
    assert 'data-picker="principals"' in field


def _count(where: Callable[[Any], Any]) -> int:
    async def run() -> int:
        async with get_sessionmaker()() as session:
            stmt = sa.select(sa.func.count()).select_from(AgentPermission)
            return (await session.execute(stmt.where(where(AgentPermission)))).scalar_one()

    return asyncio.run(run())


def _new_grant(**more: str) -> dict[str, str]:
    return {
        "principal_sub": "agent:amber-login",
        "op_pattern": "amber.new",
        "target_scope": "",
        "verdict": "deny",
        "expires_at": "",
    } | more


def test_a_grant_from_an_agent_goes_back_to_its_tab_also_after_an_error(two_tenants: Any) -> None:
    refused = _call("/ui/agents/grants/create", data=_new_grant(agent="triage", op_pattern=""))
    assert refused.status_code == 422
    assert '<input type="hidden" name="agent" value="triage"' in refused.text
    assert "readonly" in refused.text

    saved = _call("/ui/agents/grants/create", data=_new_grant(agent="triage"))
    assert saved.status_code == 204, saved.text
    assert saved.headers["hx-redirect"] == "/ui/agents/triage/grants"
    assert _count(lambda g: (g.tenant_id == _A) & (g.op_pattern == "amber.new")) == 1


@pytest.mark.parametrize(
    "agent",
    ["", ".", "..", "../..", "%2e%2e", "//evil.example", "a/../../x", 'a"b', "a b", "a\nb"],
)
def test_a_crafted_agent_name_never_gets_into_the_address(two_tenants: Any, agent: str) -> None:
    refused = _call("/ui/agents/grants/create", data=_new_grant(agent=agent, op_pattern=""))
    assert refused.status_code == 422
    assert 'name="agent"' not in refused.text

    saved = _call("/ui/agents/grants/create", data=_new_grant(agent=agent))
    assert saved.status_code == 204, saved.text
    assert saved.headers["hx-redirect"] == "/ui/agents/grants"

    page = _page("/ui/agents/triage/grants")
    (grant, *_) = re.findall(r'data-live-grant="([^"]+)"', page)
    form = _call(f"/ui/agents/grants/{grant}/revoke?agent={quote(agent, safe='')}", htmx=True)
    assert form.status_code == 200
    assert 'name="agent"' not in form.text
    revoked = _call(f"/ui/agents/grants/{grant}/revoke", data={"agent": agent})
    assert revoked.headers["hx-redirect"] == "/ui/agents/grants"


@pytest.mark.parametrize("name", [".", ".."])
def test_a_path_step_is_no_agent_name(two_tenants: Any, name: str) -> None:
    assert not views.is_agent_name(name)
    assert views.is_agent_name(f"a{name}")
    for mode in ("create", "elevate"):
        assert _call(f"/ui/agents/grants/{mode}?agent={name}").status_code == 404


def test_revoke_from_an_agent_goes_back_and_spares_the_other_tenant(two_tenants: Any) -> None:
    def grant_id(tenant: uuid.UUID) -> str:
        page = _page("/ui/agents/triage/grants", tenant=tenant)
        (found,) = re.findall(r'data-live-grant="([^"]+)"', page)
        return found

    mine, other = grant_id(_A), grant_id(_B)
    assert 'name="agent" value="triage"' in _page(
        f"/ui/agents/grants/{mine}/revoke?agent=triage", htmx=True
    )
    assert _call(f"/ui/agents/grants/{other}/revoke", data={"agent": "triage"}).status_code == 404
    done = _call(f"/ui/agents/grants/{mine}/revoke", data={"agent": "triage"})
    assert done.headers["hx-redirect"] == "/ui/agents/triage/grants"
    assert _count(lambda g: g.tenant_id == _A) == 0
    assert _count(lambda g: g.tenant_id == _B) == 1


# --- lists that are cut --------------------------------------------------------


@pytest.mark.parametrize(
    ("module", "path", "row"),
    [
        (views, "/ui/agents", "data-agent-name="),
        (principals_views, "/ui/agents/principals", "data-principal-name="),
        (grant_views, "/ui/agents/grants", "data-grant-id="),
    ],
)
@pytest.mark.parametrize("htmx", [False, True], ids=["page", "swap"])
def test_a_cut_list_says_that_more_exist(
    two_tenants: Any, monkeypatch: pytest.MonkeyPatch, module: Any, path: str, row: str, htmx: bool
) -> None:
    assert "More exist" not in _page(path, htmx=htmx)
    _save(
        _agent("second", _A, "agent:second"),
        _login("agent:second", _A),
        _grant("agent:second", _A, "second.read"),
    )
    monkeypatch.setattr(module, "LIST_LIMIT", 1)

    page = _page(path, htmx=htmx)
    assert ("<html" in page) is not htmx
    assert "More exist" in page
    assert page.count(row) == 1


def test_the_notice_and_the_count_of_the_grants_follow_the_filter(
    two_tenants: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended = datetime.now(UTC) - timedelta(hours=1)
    _save(
        _grant("agent:amber-login", _A, "ended.read", expires_at=ended),
        _grant("agent:second", _A, "second.read"),
    )
    monkeypatch.setattr(grant_views, "LIST_LIMIT", 1)

    def swap(query: str) -> str:
        return _page(f"/ui/agents/grants?{query}", htmx=True)

    everyone = swap("principal_sub=")
    assert "filter by principal" in everyone
    assert re.search(r"data-list-count>1\+ grant<", everyone)
    one = swap("principal_sub=agent:amber-login")
    assert "More exist" not in one
    assert re.search(r"data-list-count>1 grant<", one)
    with_ended = swap("principal_sub=agent:amber-login&include_expired=true")
    assert "of this principal. More exist." in with_ended
    assert re.search(r"data-list-count>1\+ grant<", with_ended)


# --- messages ------------------------------------------------------------------


def test_every_message_of_the_agent_pages_has_the_soft_colours() -> None:
    """A solid alert is one bright block on the dark theme."""
    ui = Path(views.__file__).parents[2]
    files = [*(ui / "templates/agents").rglob("*.html"), *(ui / "routes/agents").rglob("*.py")]
    alerts = [
        (file.name, classes)
        for file in files
        for classes in re.findall(r"class=\"(alert [^\"]*)", file.read_text())
    ]
    assert len(alerts) >= 8
    assert [found for found in alerts if "alert-soft" not in found[1]] == []


def test_a_grant_change_that_needs_a_passkey_says_so_in_a_soft_message(
    two_tenants: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from meho_backplane.ui.routes.agents.grants import forms

    monkeypatch.setattr(forms, "grant_touch_required", lambda: True)
    page = _page("/ui/agents/triage/grants")
    (grant,) = re.findall(r'data-live-grant="([^"]+)"', page)

    created = _call("/ui/agents/grants/create", data=_new_grant(agent="triage"))
    assert created.status_code == 422
    (message,) = re.findall(r'data-error-for="__root__">(.*?)</p>', created.text, re.S)
    assert "alert-soft" in message
    assert "passkey" in message
    revoked = _call(f"/ui/agents/grants/{grant}/revoke", data={"agent": "triage"})
    assert "alert-soft" in revoked.text
    assert _count(lambda g: g.tenant_id == _A) == 1
