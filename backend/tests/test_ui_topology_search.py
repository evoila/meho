# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/search`` and ``/branch``: sign-in, role, tenant, fields, errors.

The sessions hold real signed access tokens. What matches and what a branch
holds is tested in ``test_topology_search.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ServicePrincipalReadScope
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.routes.topology import search as search_route
from tests import test_ui_operator_read_floor as floor_tests
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_topology_grouping import _Estate, _save
from tests.test_ui_operator_read_floor import _client

_bff_env = floor_tests._bff_env

_SEARCH = "/ui/topology/api/search"
_BRANCH = "/ui/topology/api/branch"
_SECRET = "made-up-password-3390"
_KEY = make_rsa_keypair("kid-search")
_SERVICE_SUB = "login-service"


@pytest.fixture
def site(_bff_env: None) -> tuple[_Estate, uuid.UUID]:
    """A rack with three machines on one target, and one of them by id."""
    est = _Estate()
    vc = est.target("site-a")
    rack = est.node("rack-1", kind="rack", target=vc)
    vms = [est.node(f"app-{n}", target=vc) for n in range(3)]
    for vm in vms:
        est.edge(vm, "belongs-to", rack, properties={"token": _SECRET})
    est.targets[0].secret_ref = f"kv/{_SECRET}"
    for node in est.nodes:
        node.properties = {"password": _SECRET}
    asyncio.run(_save(est))
    return est, vms[0]


def _get(
    tenant_id: uuid.UUID,
    url: str,
    params: dict[str, str],
    *,
    role: TenantRole = TenantRole.OPERATOR,
    service: bool = False,
) -> httpx.Response:
    sub = _SERVICE_SUB if service else f"login-{role.value}"
    token = mint_token(
        _KEY,
        sub=sub,
        tenant_id=str(tenant_id),
        tenant_role=role.value,
        principal_kind="service" if service else None,
        extra_claims={"azp": f"{sub}-client"} if service else None,
    )

    async def _session() -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            row = await create_session(
                session,
                operator_sub=sub,
                tenant_id=tenant_id,
                access_token=token,
                refresh_token="made-up-refresh-token",
                lifetime=timedelta(hours=1),
            )
            return row.id

    session_id = asyncio.run(_session())
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(_KEY))
        return _client(session_id).get(url, params=params)


def test_an_operator_finds_a_node_and_opens_the_tree_to_it(
    site: tuple[_Estate, uuid.UUID],
) -> None:
    est, vm = site
    first = _get(est.tenant_id, _SEARCH, {"q": "app", "limit": "2"})
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    body = first.json()
    assert set(body) == {
        "matches",
        "returned_count",
        "total_count",
        "complete",
        "limit_reason",
        "next_cursor",
    }
    assert (body["total_count"], body["complete"], body["limit_reason"]) == (3, False, "page_limit")
    match = body["matches"][0]
    assert (match["id"], match["name"], match["matched_on"]) == (str(vm), "app-0", "name")
    assert [set(up) for up in match["ancestors"]] == [{"id", "kind", "name"}]

    last = _get(est.tenant_id, _SEARCH, {"q": "app", "limit": "2", "cursor": body["next_cursor"]})
    assert [m["name"] for m in last.json()["matches"]] == ["app-2"]

    opened = _get(est.tenant_id, _BRANCH, {"node": match["id"]})
    assert opened.status_code == 200, opened.text
    assert opened.headers["cache-control"] == "no-store"
    assert [step["name"] for step in opened.json()["branch"]] == ["rack-1", "app-0"]
    assert set(opened.json()["branch"][0]) == {"id", "kind", "name", "parent_state"}
    assert set(opened.json()) == {
        "node_id",
        "group",
        "group_label",
        "branch",
        "branch_complete",
    }
    for response in (first, last, opened):
        assert _SECRET not in response.text
        assert "example.com" not in response.text


def test_a_second_tenant_gets_the_answer_for_a_node_that_never_existed(
    site: tuple[_Estate, uuid.UUID],
) -> None:
    _est, vm = site
    other = _Estate()
    asyncio.run(_save(other))
    assert _get(other.tenant_id, _SEARCH, {"q": "app"}).json()["total_count"] == 0
    stolen = _get(other.tenant_id, _SEARCH, {"q": "app", "cursor": str(vm)})
    assert (stolen.status_code, stolen.json()) == (400, {"detail": "topology_cursor_invalid"})
    for node_id in (vm, uuid.uuid4()):
        response = _get(other.tenant_id, _BRANCH, {"node": str(node_id)})
        assert response.status_code == 404
        assert response.json() == {"detail": "topology_node_not_found"}


def test_the_read_scope_of_a_service_login_holds(site: tuple[_Estate, uuid.UUID]) -> None:
    est, vm = site

    async def _scope() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ServicePrincipalReadScope(
                    tenant_id=est.tenant_id,
                    principal_sub=_SERVICE_SUB,
                    entries=[{"target_name_pattern": "other-*"}],
                    set_by_sub="person-admin",
                    set_at=datetime.now(UTC),
                )
            )

    assert _get(est.tenant_id, _SEARCH, {"q": "app"}, service=True).json()["total_count"] == 3
    asyncio.run(_scope())
    assert _get(est.tenant_id, _SEARCH, {"q": "app"}, service=True).json()["total_count"] == 0
    assert _get(est.tenant_id, _BRANCH, {"node": str(vm)}, service=True).status_code == 404


@pytest.mark.parametrize(
    ("url", "params"),
    [
        (_SEARCH, {}),
        (_SEARCH, {"q": ""}),
        (_SEARCH, {"q": "   "}),
        (_SEARCH, {"q": "a\x00b"}),
        (_SEARCH, {"q": "a" * 256}),
        (_SEARCH, {"q": "a", "limit": "0"}),
        (_SEARCH, {"q": "a", "limit": "101"}),
        (_SEARCH, {"q": "a", "limit": "all"}),
        (_SEARCH, {"q": "a", "cursor": ""}),
        (_SEARCH, {"q": "a", "cursor": "app-1"}),
        (_BRANCH, {}),
        (_BRANCH, {"node": "app-1"}),
    ],
)
def test_wrong_parameters_get_422(
    site: tuple[_Estate, uuid.UUID], url: str, params: dict[str, str]
) -> None:
    assert _get(site[0].tenant_id, url, params).status_code == 422


@pytest.mark.parametrize("url", [_SEARCH, _BRANCH])
def test_a_viewer_and_a_visitor_get_nothing(site: tuple[_Estate, uuid.UUID], url: str) -> None:
    est, vm = site
    params = {"q": "app"} if url == _SEARCH else {"node": str(vm)}
    viewer = _get(est.tenant_id, url, params, role=TenantRole.READ_ONLY)
    assert viewer.status_code == 403
    visitor = _client(uuid.uuid4()).get(url, params=params, follow_redirects=False)
    assert visitor.status_code in (302, 303, 307, 401)
    for response in (viewer, visitor):
        assert "app-0" not in response.text


@pytest.mark.parametrize("error", ["database", "network"])
@pytest.mark.parametrize("url", [_SEARCH, _BRANCH])
def test_a_failed_read_is_503_without_nodes_or_details(
    site: tuple[_Estate, uuid.UUID], monkeypatch: pytest.MonkeyPatch, url: str, error: str
) -> None:
    est, vm = site

    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(_SECRET)
        raise OperationalError("SELECT 1", {"password": _SECRET}, Exception(_SECRET))

    monkeypatch.setattr(search_route, "search_topology", _fail)
    monkeypatch.setattr(search_route, "read_branch", _fail)
    params = {"q": "app"} if url == _SEARCH else {"node": str(vm)}
    with capture_logs() as logs:
        response = _get(est.tenant_id, url, params)

    assert response.status_code == 503
    assert response.json() == {"detail": "topology_search_unavailable"}
    assert any(entry["event"] == "ui_topology_search_unavailable" for entry in logs)
    assert _SECRET not in str(logs)
