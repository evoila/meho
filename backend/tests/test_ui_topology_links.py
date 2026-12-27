# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/links``: the evidence behind one line of the estate map.

What it says, for whom, and that a line of another tenant looks like one that
never existed. The map itself is tested in ``browser/estate_browser.py``.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphNode,
    ServicePrincipalReadScope,
    Target,
    Tenant,
)
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology import link_evidence
from meho_backplane.ui.routes.topology import links as links_route
from tests import test_ui_topology_overview as overview_tests
from tests.test_ui_operator_read_floor import _client

_bff_env = overview_tests._bff_env

_URL = "/ui/topology/links"
_TENANT_A, _TENANT_B = overview_tests._TENANT_A, overview_tests._TENANT_B
_NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
_SECRET = "planted-secret"
_HOSTILE = '<img src=x onerror="alert(1)"><script>alert(1)</script>"\'{{7*7}}'


@dataclass
class _Tenant:
    """The rows of one tenant, by a short name."""

    id: uuid.UUID
    targets: dict[str, uuid.UUID] = field(default_factory=dict)
    nodes: dict[str, uuid.UUID] = field(default_factory=dict)
    edges: dict[str, uuid.UUID] = field(default_factory=dict)
    rows: list[Any] = field(default_factory=list)

    def target(self, name: str) -> None:
        self.targets[name] = uuid.uuid4()
        self.rows.append(
            Target(
                id=self.targets[name],
                tenant_id=self.id,
                name=name,
                product="vmware",
                host=f"{name}.example.test",
            )
        )

    def node(self, name: str, target: str | None, **values: Any) -> None:
        self.nodes[name] = uuid.uuid4()
        row = {"kind": "vm", "source": "auto", "last_seen": _NOW} | values
        self.rows.append(
            GraphNode(
                id=self.nodes[name],
                tenant_id=self.id,
                name=name,
                target_id=self.targets[target] if target else None,
                properties={"password": _SECRET},
                discovered_by="test",
                first_seen=_NOW,
                **row,
            )
        )

    def edge(self, key: str, start: str, end: str, kind: str, **values: Any) -> None:
        self.edges[key] = uuid.uuid4()
        row = {"source": "auto", "discovered_by": "vmware", "last_seen": _NOW} | values
        row["properties"] = {"token": _SECRET, "annotated_by": _SECRET} | row.get("properties", {})
        self.rows.append(
            GraphEdge(
                id=self.edges[key],
                tenant_id=self.id,
                from_node_id=self.nodes[start],
                to_node_id=self.nodes[end],
                kind=kind,
                first_seen=_NOW - timedelta(days=9),
                **row,
            )
        )


async def _save(*tenants: _Tenant) -> None:
    async with get_sessionmaker()() as session, session.begin():
        for tenant in tenants:
            slug = f"tenant-{tenant.id.hex[:4]}"
            session.add(Tenant(id=tenant.id, slug=slug, name=slug))
            await session.flush()
            for model in (Target, GraphNode, GraphEdge):
                session.add_all(row for row in tenant.rows if isinstance(row, model))
                await session.flush()


def _estate(tenant_id: uuid.UUID) -> _Tenant:
    """Targets alpha and beta with links of every origin, and a node without a target."""
    made = _Tenant(tenant_id)
    for name in ("alpha", "beta"):
        made.target(name)
    made.node("app", "alpha")
    made.node("db", "alpha")
    made.node("host", "beta", kind="host")
    made.node("old-host", "beta", kind="host")
    made.node("feed", None, kind="power-feed", source="curated")
    made.edge("found", "app", "host", "mounts")
    made.edge(
        "stated",
        "host",
        "db",
        "runs-on",
        source="curated",
        discovered_by="login-person",
        properties={"note": "Seen on the rack.", "evidence_url": "https://wiki.example.test/rack"},
    )
    made.edge(
        "same",
        "app",
        "host",
        "same-as",
        discovered_by="stitcher",
        properties={"stitched": True, "stitched_by": "ip", "matched_value": "10.0.0.7"},
    )
    made.edge(
        "replaced", "db", "old-host", "runs-on", properties={"superseded_by": str(uuid.uuid4())}
    )
    made.edge("gone", "db", "host", "mounts", last_seen=None)
    made.edge("inner", "app", "db", "authenticates-via", properties={"conflicts_with": ["x"]})
    made.edge("power", "feed", "host", "depends-on")
    return made


@pytest.fixture
def two(_bff_env: None) -> Iterator[tuple[_Tenant, _Tenant]]:
    made = _estate(_TENANT_A), _estate(_TENANT_B)
    asyncio.run(_save(*made))
    yield made


def _get(tenant_id: uuid.UUID, params: Any, **options: Any) -> httpx.Response:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(overview_tests, "_URL", _URL)
        return overview_tests._get(tenant_id, params=params, **options)


def _between(tenant: _Tenant, a: str = "alpha", b: str = "beta") -> dict[str, str]:
    return {"a": str(tenant.targets[a]), "b": str(tenant.targets[b])}


def _text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split())


def _listed(tenant: _Tenant, html: str) -> dict[str, str]:
    """The text of each listed link by its short name, in the order of the page."""
    names = {str(edge_id): name for name, edge_id in tenant.edges.items()}
    parts = html.split('data-link-id="')[1:]
    return {names[part[:36]]: _text("<" + part.split("</li>")[0]) for part in parts}


def test_a_line_between_targets_lists_each_link_with_its_evidence(
    two: tuple[_Tenant, _Tenant],
) -> None:
    first, _ = two
    response = _get(_TENANT_A, _between(first))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    html = response.text
    assert "alpha and beta" in _text(html) and "3 links, and 1 replaced" in _text(html)
    links = _listed(first, html)
    # Replaced ones come last. A link that is gone, one inside alpha, and one
    # of the node without a target are not on this line.
    assert list(links) == ["found", "stated", "same", "replaced"]
    for name, words in {
        "found": (
            "app (vm in alpha) → mounts → host (host in beta)",
            "Not reviewed",
            "Status Found by MEHO",
            "Source vmware",
            "Last seen 2026-12-01 12:00 UTC",
            "First seen 2026-11-22 12:00 UTC",
            "vmware reported it",
        ),
        "stated": (
            "host (host in beta) → runs-on → db (vm in alpha)",
            "Meaning Runs on",
            "Status Added by a person",
            "Stays until a person removes it",
            "Seen on the rack. https://wiki.example.test/rack",
        ),
        "same": ("both nodes are the same thing", "the same ip: 10.0.0.7"),
        "replaced": ("Replaced by a link that a person added",),
    }.items():
        for word in words:
            assert word in links[name], (name, word)
    assert "Source" not in links["stated"] and "Source" not in links["same"]
    # The order of the two targets does not matter.
    turned = dict(zip("ab", reversed(_between(first).values()), strict=True))
    assert list(_listed(first, _get(_TENANT_A, turned).text)) == list(links)


def test_named_links_and_those_that_went_away(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two
    wanted = [str(first.edges[name]) for name in ("inner", "gone")]
    html = _get(_TENANT_A, {"edge": [*wanted, str(uuid.uuid4())], "left_out": "7"}).text
    links = _listed(first, html)
    assert list(links) == ["inner"]
    assert "Meaning Depends on" in links["inner"]
    assert "says something else" in links["inner"]
    assert "2 links are not there any more." in _text(html)
    assert "7 more links are not listed here." in _text(html)


def test_the_group_without_a_target_has_links_too(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two
    params = {"a": "unassigned", "b": str(first.targets["beta"])}
    html = _get(_TENANT_A, params).text
    assert list(_listed(first, html)) == ["power"]
    assert "Unassigned and beta" in _text(html)
    assert "1 link" in _text(html) and "1 links" not in _text(html)


def test_a_line_of_another_tenant_looks_like_one_that_never_existed(
    two: tuple[_Tenant, _Tenant],
) -> None:
    first, second = two
    unknown = _get(_TENANT_B, {"a": str(uuid.uuid4()), "b": str(uuid.uuid4())})
    assert unknown.status_code == 404
    assert "Link not found" in unknown.text and 'id="node-drawer"' in unknown.text
    for params in (
        _between(first),
        {"a": "unassigned", "b": str(first.targets["beta"])},
        {"a": str(second.targets["alpha"]), "b": str(first.targets["beta"])},
        {"edge": [str(edge) for edge in first.edges.values()]},
        {"edge": str(uuid.uuid4())},
    ):
        refused = _get(_TENANT_B, params)
        assert (refused.status_code, refused.text) == (404, unknown.text), params
    # A foreign id next to an own one is only "not there any more".
    for foreign in (first.edges["found"], uuid.uuid4()):
        mixed = _get(_TENANT_B, {"edge": [str(second.edges["found"]), str(foreign)]})
        assert list(_listed(second, mixed.text)) == ["found"]
        assert "1 link is not there any more." in _text(mixed.text)
        assert str(foreign) not in mixed.text
    # The caller cannot name a tenant.
    named = _between(first) | {"tenant_id": str(_TENANT_A)}
    assert _get(_TENANT_B, named).status_code == 404


def test_a_service_login_sees_only_links_of_its_read_scope(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two

    async def _scope() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ServicePrincipalReadScope(
                    tenant_id=_TENANT_A,
                    principal_sub="login-operator-service",
                    entries=[{"target_name_pattern": "alpha"}],
                    set_by_sub="person-admin",
                    set_at=_NOW,
                )
            )

    asyncio.run(_scope())
    assert _get(_TENANT_A, _between(first), kind="service").status_code == 404
    every = {"edge": [str(edge) for edge in first.edges.values()]}
    answer = _get(_TENANT_A, every, kind="service")
    assert list(_listed(first, answer.text)) == ["inner"]
    assert "beta" not in answer.text and "host" not in _text(answer.text)


def test_text_from_outside_is_only_text(_bff_env: None) -> None:
    made = _Tenant(_TENANT_A)
    made.target(_HOSTILE)
    made.target("beta")
    made.node(_HOSTILE + "-vm", _HOSTILE)
    made.node("host", "beta")
    made.edge("found", _HOSTILE + "-vm", "host", "mounts", discovered_by=_HOSTILE)
    for number, address in enumerate(
        (
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "https://" + "person" + ":" + "pass-word" + "@wiki.example.test/",
            "http://[broken",
            "//wiki.example.test/",
        )
    ):
        made.edge(
            f"stated-{number}",
            "host",
            _HOSTILE + "-vm",
            f"bad-{number}",
            source="curated",
            properties={"note": _HOSTILE, "evidence_url": address},
        )
    made.edge(
        "same",
        "host",
        _HOSTILE + "-vm",
        "same-as",
        discovered_by="stitcher",
        properties={"stitched_by": _HOSTILE, "matched_value": _HOSTILE},
    )
    asyncio.run(_save(made))
    response = _get(_TENANT_A, _between(made, _HOSTILE))
    assert response.status_code == 200
    html = response.text
    assert len(_listed(made, html)) == 7
    assert "&lt;img src=x" in html and "{{7*7}}" in html
    for danger in ("<img", "<script", "javascript:", "data:text", "pass-word", "[broken"):
        assert danger not in html
    hrefs = re.findall(r'href="([^"]*)"', html)
    assert hrefs and all(href.startswith("/ui/topology/estate?selected=") for href in hrefs)


def test_the_answer_cannot_change_anything_and_holds_no_raw_properties(
    two: tuple[_Tenant, _Tenant],
) -> None:
    first, _ = two
    for params in (_between(first), {"edge": str(first.edges["inner"])}):
        html = _get(_TENANT_A, params).text
        for word in ("<form", "<input", "hx-", "onclick", "<script", "login-person", _SECRET):
            assert word not in html, word


def test_more_links_than_fit_are_counted(
    two: tuple[_Tenant, _Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = two
    monkeypatch.setattr(link_evidence, "MAX_LISTED_LINKS", 2)
    html = _get(_TENANT_A, _between(first)).text
    assert list(_listed(first, html)) == ["found", "stated"]
    assert "3 links, and 1 replaced" in _text(html)
    assert "2 more links are not listed here." in _text(html)


def test_a_wrong_question_is_refused(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two
    a, b = _between(first).values()
    edge = str(first.edges["found"])
    for params in (
        {},
        {"a": a},
        {"a": a, "b": a},
        {"a": a, "b": "all"},
        {"a": a, "b": b, "edge": edge},
        {"edge": "x"},
        {"edge": [str(uuid.uuid4()) for _ in range(101)]},
        {"edge": edge, "left_out": "-1"},
    ):
        assert _get(_TENANT_A, params).status_code == 422, params


def test_a_reader_and_a_caller_without_a_session_get_nothing(
    two: tuple[_Tenant, _Tenant],
) -> None:
    first, _ = two
    refused = _get(_TENANT_A, _between(first), role=TenantRole.READ_ONLY)
    assert refused.status_code == 403 and "alpha" not in refused.text
    unknown = _client(uuid.uuid4()).get(_URL, params=_between(first))
    assert unknown.status_code == 302


@pytest.mark.parametrize(
    "fault", [OperationalError("select", {}, Exception(_SECRET)), NoTargetViewError()]
)
def test_a_failed_read_is_503_and_never_an_empty_list(
    two: tuple[_Tenant, _Tenant], monkeypatch: pytest.MonkeyPatch, fault: Exception
) -> None:
    async def _fail(*_args: object) -> None:
        raise fault

    first, _ = two
    monkeypatch.setattr(links_route, "read_links_between", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A, _between(first))
    assert (response.status_code, response.json()) == (
        503,
        {"detail": "topology_links_unavailable"},
    )
    assert any(entry["event"] == "ui_topology_links_unavailable" for entry in logs)
    assert _SECRET not in str(logs)
