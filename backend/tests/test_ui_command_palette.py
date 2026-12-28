# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The command palette: ``GET /ui/palette/search`` and the window on every page.

The sessions hold real signed access tokens. The keys and the look are tested
in ``browser/command_palette_browser.py``.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    ApprovalRequest,
    RunbookTemplate,
    Target,
    Tenant,
)
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.routes import palette
from tests import test_ui_operator_read_floor as floor_tests
from tests._console_app import (
    console_app,
    console_app_guard,  # noqa: F401 -- autouse fixture
)
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)

_bff_env = floor_tests._bff_env

_SEARCH = "/ui/palette/search"
_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER = uuid.UUID("22222222-2222-2222-2222-222222222222")
_SECRET = "made-up-password-7741"
_HOSTILE = "<img src=x onerror=alert(1)>\"'{{7*7}}"
_NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
_KEY = make_rsa_keypair("kid-palette")


def _target(name: str, tenant: uuid.UUID = _TENANT, **values: Any) -> Target:
    return Target(
        **{
            "tenant_id": tenant,
            "name": name,
            "product": "vcenter",
            "host": f"{name}.example.test",
            "secret_ref": f"kv/{_SECRET}",
        }
        | values
    )


def _approval(op_id: str, tenant: uuid.UUID = _TENANT, **values: Any) -> ApprovalRequest:
    return ApprovalRequest(
        **{
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "principal_sub": "agent-7",
            "op_id": op_id,
            "connector_id": "notes-1.x",
            "params_hash": "0" * 64,
            "params": {"password": _SECRET},
            "proposed_effect": {"op_id": op_id, "note": _SECRET},
            "status": "pending",
            "created_at": _NOW,
        }
        | values
    )


def _agent(name: str, tenant: uuid.UUID = _TENANT, **values: Any) -> AgentDefinition:
    return AgentDefinition(
        **{
            "tenant_id": tenant,
            "name": name,
            "identity_ref": f"agent:{name}",
            "model_tier": "standard",
            "system_prompt": f"Never say {_SECRET}.",
            "toolset": {},
            "turn_budget": 5,
            "enabled": True,
            "created_by_sub": "ada",
        }
        | values
    )


def _runbook(slug: str, title: str, tenant: uuid.UUID = _TENANT, **values: Any) -> RunbookTemplate:
    return RunbookTemplate(
        **{
            "tenant_id": tenant,
            "slug": slug,
            "version": 1,
            "title": title,
            "description": f"Restricted until a run is complete: {_SECRET}",
            "steps": [],
            "status": "published",
            "created_by": "ada",
            "edited_by": "ada",
        }
        | values
    )


@pytest.fixture
def tenants(_bff_env: None) -> Iterator[None]:
    _save(
        Tenant(id=_TENANT, slug="tenant-a", name="Tenant A"),
        Tenant(id=_OTHER, slug="tenant-b", name="Tenant B"),
    )
    yield


pytestmark = pytest.mark.usefixtures("tenants")


def _save(*rows: object) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(rows)

    asyncio.run(_do())


def _client(session_id: uuid.UUID) -> TestClient:
    client = TestClient(console_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    return client


def _get(
    path: str,
    params: dict[str, str] | None = None,
    *,
    role: TenantRole = TenantRole.OPERATOR,
    tenant: uuid.UUID = _TENANT,
) -> httpx.Response:
    sub = f"login-{role.value}"
    token = mint_token(
        _KEY, sub=sub, tenant_id=str(tenant), tenant_role=role.value, principal_kind="user"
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
        return _client(session_id).get(path, params=params)


def _find(text: str, **who: Any) -> str:
    response = _get(_SEARCH, {"q": text}, **who)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert _SECRET not in response.text
    return response.text


def _links(html: str) -> list[str]:
    return [unescape(link) for link in re.findall(r'href="([^"]*)"', html)]


def test_one_text_finds_each_kind_and_links_to_its_page() -> None:
    target = _target("prod-site", id=uuid.uuid4())
    request = _approval("notes.item.change", target_id=target.id)
    _save(target)
    _save(
        request,
        _agent("prod-helper", enabled=False),
        _runbook("restart-prod", "Restart production", status="draft"),
    )

    html = _find("PROD")

    assert _links(html) == [
        "/ui/connectors/target/prod-site",
        f"/ui/approvals?open={request.id}",
        "/ui/agents/prod-helper",
        "/ui/runbooks/restart-prod",
    ]
    for title in ("Targets", "Waiting approvals", "Agents", "Runbooks"):
        assert f'aria-label="{title}"' in html
    # Where the request goes, when it was made, and what is not in use.
    assert "prod-site · " in html
    assert 'title="2026-12-01 09:30:00 UTC"' in html
    assert "disabled" in html and "draft" in html


@pytest.mark.parametrize(
    "text",
    ["10.0.0.7", "vc.example.test", "main-vcenter", "VCENTER"],
    ids=["host", "fqdn", "alias", "product"],
)
def test_a_target_is_found_by_its_other_names(text: str) -> None:
    _save(
        _target("site-a", host="10.0.0.7", fqdn="vc.example.test", aliases=["old", "main-vcenter"]),
        _target("site-b", host="10.9.9.9", product="vault"),
    )
    assert _links(_find(text)) == ["/ui/connectors/target/site-a"]


def test_a_request_is_found_by_its_ticket() -> None:
    request = _approval("notes.item.change", work_ref="gh:example/repo#7")
    _save(request, _approval("notes.item.other"))
    html = _find("repo#7")
    assert _links(html) == [f"/ui/approvals?open={request.id}"]
    assert "no target" in html


def test_a_second_tenant_finds_only_its_own_records() -> None:
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    rows: list[object] = []
    for tenant, word, target_id in ((_TENANT, "alpha", mine), (_OTHER, "bravo", theirs)):
        _save(_target(f"shared-{word}", tenant, id=target_id))
        rows += [
            _approval(f"shared.{word}", tenant, target_id=target_id),
            _agent(f"shared-{word}", tenant),
            # The same slug, and a later version in the other tenant.
            _runbook("shared", f"Shared {word}", tenant, version=1 if word == "alpha" else 5),
        ]
    # A row that points at a target of the other tenant never shows its name.
    rows.append(_approval("shared.crossed", target_id=theirs))
    _save(*rows)

    a, b = _find("shared"), _find("shared", tenant=_OTHER)
    assert "alpha" in a and "bravo" not in a
    assert "bravo" in b and "alpha" not in b
    assert (len(_links(a)), len(_links(b))) == (5, 4)
    assert "shared.crossed" in a and "shared.crossed" not in b
    assert _links(_find("bravo")) == []


def test_only_what_the_list_pages_show_is_found() -> None:
    _save(
        _target("gone-site", deleted_at=_NOW),
        *(_approval(f"gone.{s}", status=s) for s in ("approved", "rejected", "expired")),
        _runbook("deploy", "Gone title", version=1),
        _runbook("deploy", "New title", version=2, status="deprecated"),
    )
    assert _links(_find("gone")) == []
    html = _find("new title")
    assert _links(html) == ["/ui/runbooks/deploy"]
    assert "deprecated" in html


def test_a_search_cannot_test_for_a_hidden_text() -> None:
    _save(
        _target("site-a", notes=_SECRET),
        _approval("notes.item.change"),
        _agent("helper"),
        _runbook("deploy", "Deploy"),
    )
    assert _links(_find(_SECRET)) == []


def test_the_best_match_is_first_and_a_cut_list_says_so() -> None:
    names = ["x-web", "web-2", "web", "WEB-1", "other"]
    _save(*(_target(name, host="web.example.test") for name in names))
    html = _find("web")
    assert _links(html) == [
        f"/ui/connectors/target/{name}" for name in ("web", "WEB-1", "web-2", "x-web", "other")
    ]
    assert "More match" not in html

    _save(_target("web-3"))
    assert "More match" not in _find("web")  # exactly as many as fit
    _save(_target("web-4"))
    html = _find("web")
    assert len(_links(html)) == palette.ROWS_PER_KIND
    assert "More match" in html


@pytest.mark.parametrize("text", ["%", "_", "\\", "/"])
def test_a_wildcard_is_a_plain_character(text: str) -> None:
    _save(_target("plain", host="plain"), _target(f"a{text}b", host="other"))
    html = _find(text)
    assert len(_links(html)) == 1
    assert "plain" not in html


def test_hostile_names_stay_text_and_stay_in_their_address() -> None:
    _save(
        _target(_HOSTILE, product=_HOSTILE),
        _target("img ../../auth/logout?x=1#y"),
        _target("img \u202egnp.exe"),
        _approval(f"img {_HOSTILE}"),
        _agent(f"img-{_HOSTILE}"),
        _runbook("img", _HOSTILE),
    )
    html = _find("img")
    assert "<img" not in html
    assert "{{7*7}}" in unescape(html)
    assert len(_links(html)) == 6
    assert "/ui/connectors/target/img%20..%2F..%2Fauth%2Flogout%3Fx%3D1%23y" in _links(html)
    assert "\u202e" not in html and "\\u202e" in html
    # The text of the person is not in the answer.
    assert "onmouseover" not in _find('"onmouseover=1')


@pytest.mark.parametrize(
    "params",
    [None, {"q": ""}, {"q": "   "}, {"q": "a\x00b"}, {"q": "x" * 201}],
    ids=["missing", "empty", "blank", "nul", "too-long"],
)
def test_a_text_that_cannot_be_searched_is_refused(params: dict[str, str] | None) -> None:
    assert _get(_SEARCH, params).status_code == 422


def test_spaces_around_the_text_and_the_longest_text_are_fine() -> None:
    _save(_target("site-a"))
    assert _links(_find("  site-a \n")) == ["/ui/connectors/target/site-a"]
    assert _links(_find("x" * palette.MAX_TEXT_LENGTH)) == []


def test_a_reader_gets_no_records() -> None:
    _save(_target("site-a"))
    response = _get(_SEARCH, {"q": "site"}, role=TenantRole.READ_ONLY)
    assert response.status_code == 403
    assert response.json() == {"detail": "operator_required"}
    assert _links(_find("site", role=TenantRole.TENANT_ADMIN)) == ["/ui/connectors/target/site-a"]


def test_without_a_session_there_is_no_answer() -> None:
    _save(_target("site-a"))
    response = _client(uuid.uuid4()).get(_SEARCH, params={"q": "site"})
    assert response.status_code in (302, 303, 401)
    assert "site-a" not in response.text


@pytest.mark.parametrize("kind", ["_targets", "_approvals", "_agents", "_runbooks"])
@pytest.mark.parametrize(
    "error",
    [OperationalError(f"SELECT '{_SECRET}'", {}, Exception(_SECRET)), TimeoutError(_SECRET)],
    ids=["database", "timeout"],
)
def test_one_failed_read_is_a_503_and_never_a_shorter_list(
    monkeypatch: pytest.MonkeyPatch, kind: str, error: Exception
) -> None:
    _save(_target("site-a"), _agent("site-agent"))

    async def _fails(*_: object) -> None:
        raise error

    monkeypatch.setattr(palette, kind, _fails)
    with capture_logs() as logs:
        response = _get(_SEARCH, {"q": "site"})
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"detail": "palette_search_unavailable"}
    (line,) = [log for log in logs if log["event"] == "ui_palette_search_unavailable"]
    assert line["error_class"] == type(error).__name__
    assert _SECRET not in str(logs) and "site" not in str(line)


def _pages(html: str) -> set[str]:
    palette_html = html.split('id="meho-palette"', 1)[1].split("</dialog>", 1)[0]
    return set(_links(palette_html))


def _menu(html: str) -> set[str]:
    return set(_links(html.split('class="meho-nav', 1)[1].split("</nav>", 1)[0]))


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.TENANT_ADMIN])
def test_the_window_lists_the_same_pages_as_the_menu(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole
) -> None:
    # The menu knows an admin from the last token check: check on every page.
    monkeypatch.setenv("UI_SESSION_READ_REVALIDATION_SECONDS", "0")
    get_settings.cache_clear()
    html = _get("/ui/runbooks", role=role).text
    assert html.count('id="meho-palette"') == 1
    assert "data-palette-open" in html
    assert _pages(html) == _menu(html)
    assert ("/ui/blocked-people" in _pages(html)) == (role is TenantRole.TENANT_ADMIN)


def test_the_postgres_search_reads_the_aliases_as_text() -> None:
    """The array branch runs in ``integration/test_ui_command_palette_pg.py``."""
    seen: list[str] = []

    class _Postgres:
        dialect = postgresql.dialect()

        async def connection(self) -> _Postgres:
            return self

        async def execute(self, statement: Any) -> list[Any]:
            seen.append(str(statement.compile(dialect=self.dialect)))
            return []

    asyncio.run(palette._targets(_Postgres(), _TENANT, "a"))  # type: ignore[arg-type]
    assert "array_to_string(targets.aliases, " in seen[0]
    assert "secret_ref" not in seen[0]
