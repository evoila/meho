# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/estate``: what the page says, for whom, and when it cannot say it.

The page in a real browser is tested in ``browser/estate_browser.py``. The
helpers and the two tenants come from the test of the JSON overview.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta
from html import escape

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode, ServicePrincipalReadScope, Target, Tenant
from meho_backplane.topology import overview as overview_module
from meho_backplane.topology.drift import DriftReport, NodeDrift
from meho_backplane.topology.estate_status import DiscoveryStatus, HealthCounts
from meho_backplane.topology.focus import MAX_FOCUS_HOPS
from meho_backplane.topology.focus_path import MAX_PATH_HOPS
from meho_backplane.ui.routes.topology import estate as estate_route
from tests import test_ui_topology_overview as overview_tests
from tests.test_ui_operator_read_floor import _client

_bff_env = overview_tests._bff_env
two_tenants = overview_tests.two_tenants

_TENANT_A, _TENANT_B = overview_tests._TENANT_A, overview_tests._TENANT_B
_SECRET = overview_tests._SECRET
_URL = "/ui/topology/estate"
_NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def _get(tenant_id: uuid.UUID, **options: object) -> httpx.Response:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(overview_tests, "_URL", _URL)
        return overview_tests._get(tenant_id, **options)  # type: ignore[arg-type]


def _card(html: str, name: str) -> str:
    """The text of the card called *name*."""
    canvas = html.split('id="estate-canvas"')[1].split('class="estate-links__title"')[0]
    cards = canvas.split('<li class="estate-card"')[1:]
    (found,) = [card for card in cards if f">{name}</h2>" in card]
    return " ".join(re.sub(r"<svg.*?</svg>|<[^>]*>", " ", "<" + found, flags=re.S).split())


def _names(html: str) -> list[str]:
    return re.findall(r'<h2 class="estate-card__name">(.*?)</h2>', html)


async def _write(*statements: sa.Executable) -> None:
    async with get_sessionmaker()() as session, session.begin():
        for statement in statements:
            await session.execute(statement)


def test_cards_and_links_of_the_estate(two_tenants: None) -> None:
    response = _get(_TENANT_A)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    html = response.text
    assert "2 targets, 2 nodes (2 assets)." in " ".join(re.sub(r"<[^>]+>", " ", html).split())
    assert _names(html) == ["alpha", "beta"]
    card = _card(html, "alpha")
    for part in ("vmware", "1 node", "1 without a sensor", "Never read", "Show what is inside"):
        assert part in card
    (link,) = re.findall(r'<li class="estate-link".*?</li>', html, re.S)
    words = " ".join(re.sub(r"<[^>]+>", " ", link).split())
    assert words in {"alpha and beta: 1 link (1 runs on)", "beta and alpha: 1 link (1 runs on)"}
    assert 'href="/ui/topology?view=table"' in html
    assert 'data-icon="server"' in html


def test_the_table_is_the_only_other_view(two_tenants: None) -> None:
    page = _get(_TENANT_A).text
    views = page.split('aria-label="Topology views"')[1].split("</nav>")[0]
    assert re.findall(r">([^<>]+)</a>", views) == ["Estate", "Table"]
    assert "view=graph" not in page


def test_nothing_but_names_and_counts_leaves_meho(two_tenants: None) -> None:
    html = _get(_TENANT_A).text
    assert _SECRET not in html
    assert "example.test" not in html


def test_the_focused_views_start_hidden_and_offer_only_steps_the_server_takes(
    two_tenants: None,
) -> None:
    html = _get(_TENANT_A).text
    modes = re.findall(r'data-mode="(.*?)"', html)
    assert modes == ["impact", "root-cause", "path", "unhealthy"]
    # Without the script the buttons and the second map would do nothing.
    for name in ("estate-modes", "estate-focus"):
        (tag,) = re.findall(rf'<\w+[^>]* id="{name}"[^>]*>|<\w+ id="{name}"[^>]*>', html)
        assert " hidden" in tag
    for name, most in (("hops", MAX_FOCUS_HOPS), ("path", MAX_PATH_HOPS)):
        choices = html.split(f'id="estate-focus-{name}"')[1].split("</select>")[0]
        values = [int(value) for value in re.findall(r'<option value="(\d+)"', choices)]
        assert (min(values) >= 1, max(values)) == (True, most)
        assert choices.count("selected") == 1


def test_a_card_names_the_own_node_of_its_target(two_tenants: None) -> None:
    """The one with the name of the target, not an old, gone or foreign one."""

    async def _seed() -> dict[str, uuid.UUID]:
        async with get_sessionmaker()() as session, session.begin():
            targets = {
                row.name: row.id for row in await session.execute(sa.select(Target.name, Target.id))
            }
            nodes = {}
            for tenant_id, target, name, seen in (
                (_TENANT_A, "alpha", "alpha", _NOW - timedelta(days=1)),
                (_TENANT_A, "alpha", "alpha-before", _NOW),
                (_TENANT_A, "beta", "beta", None),
                (_TENANT_B, "alpha", "alpha", _NOW),
            ):
                node = GraphNode(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    kind="target",
                    name=name,
                    target_id=targets[target],
                    source="auto",
                    properties={},
                    discovered_by="test",
                    first_seen=_NOW,
                    last_seen=seen,
                )
                session.add(node)
                nodes[f"{tenant_id}/{name}"] = node.id
            return nodes

    nodes = asyncio.run(_seed())
    html = _get(_TENANT_A).text
    assert re.findall(r'data-node="(.*?)"', html) == [str(nodes[f"{_TENANT_A}/alpha"])]


def test_a_second_tenant_gets_only_its_own(two_tenants: None) -> None:
    first, second = _get(_TENANT_A).text, _get(_TENANT_B).text
    assert (_names(first), _names(second)) == (["alpha", "beta"], ["gamma"])
    assert "estate-link" not in second
    other = _get(_TENANT_B, params={"tenant_id": str(_TENANT_A)}).text
    assert _names(other) == ["gamma"]


def test_a_service_login_sees_only_its_read_scope(two_tenants: None) -> None:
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
    html = _get(_TENANT_A, kind="service").text
    assert _names(html) == ["alpha"]
    assert "beta" not in html and "estate-link" not in html


def test_a_reader_and_a_caller_without_a_session_get_nothing(two_tenants: None) -> None:
    refused = _get(_TENANT_A, role=TenantRole.READ_ONLY)
    assert refused.status_code == 403
    assert "alpha" not in refused.text
    unknown = _client(uuid.uuid4()).get(_URL)
    assert unknown.status_code == 302
    assert "alpha" not in unknown.text


@pytest.mark.parametrize(
    "name",
    [
        '<img src=x onerror="alert(1)">',
        "</h2><script>alert(1)</script>",
        "\"'><svg onload=alert(1)>",
        "{{ 7 * 7 }}",
        "x" * 200,
    ],
)
def test_a_name_from_outside_is_only_text(two_tenants: None, name: str) -> None:
    asyncio.run(
        _write(sa.update(Target).where(Target.name == "alpha").values(name=name, product=name))
    )
    html = _get(_TENANT_A).text
    shown = escape(name, quote=True).replace("&quot;", "&#34;").replace("&#x27;", "&#39;")
    assert shown in _names(html)
    if "<" in name:
        assert name not in html


def test_an_empty_tenant_says_so_and_shows_no_card(_bff_env: None) -> None:
    asyncio.run(_tenant_only())
    html = _get(_TENANT_A).text
    assert 'data-test="estate-empty"' in html
    assert "There is nothing to show yet" in html
    assert not _names(html)


async def _tenant_only() -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=_TENANT_A, slug="empty", name="Empty"))


def test_a_target_without_nodes_has_a_card_and_nothing_to_open(two_tenants: None) -> None:
    asyncio.run(_write(sa.update(GraphNode).values(last_seen=None)))
    card = _card(_get(_TENANT_A).text, "beta")
    assert "0 nodes" in card
    assert "Show what is inside" not in card


def _unmapped(html: str) -> list[str]:
    """The names of the cards that the script may move to the tray."""
    cards = re.findall(r'<li class="estate-card"([^>]*)>(.*?)</h2>', html, re.S)
    return [body.rsplit(">", 1)[1] for tag, body in cards if "data-unmapped" in tag]


def test_only_a_target_without_nodes_can_go_to_the_tray(two_tenants: None) -> None:
    assert _unmapped(_get(_TENANT_A).text) == []
    beta = sa.select(Target.id).where(Target.name == "beta").scalar_subquery()
    asyncio.run(
        _write(sa.update(GraphNode).where(GraphNode.target_id == beta).values(last_seen=None))
    )
    html = _get(_TENANT_A).text
    assert _unmapped(html) == ["beta"]
    # It is still on the page and in the total, and it has no link.
    assert _names(html) == ["alpha", "beta"]
    assert "2 targets, 1 node (1 asset)." in " ".join(re.sub(r"<[^>]+>", " ", html).split())
    assert 'class="estate-link"' not in html
    # Without the script the tray is empty and hidden, and all cards stand in the grid.
    tray = html.split('<section id="estate-tray"')[1].split("</section>")[0]
    assert tray.split(">")[0].endswith(" hidden")
    assert "estate-card" not in tray and "beta" not in tray


def test_nodes_of_another_tenant_do_not_change_what_can_go_to_the_tray(two_tenants: None) -> None:
    gone = sa.update(GraphNode).where(GraphNode.tenant_id == _TENANT_A).values(last_seen=None)
    asyncio.run(_write(gone))
    assert _unmapped(_get(_TENANT_A).text) == ["alpha", "beta"]
    second = _get(_TENANT_B).text
    assert _names(second) == ["gamma"]
    assert "alpha" not in second and "beta" not in second


def test_every_page_says_what_is_missing(
    two_tenants: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(overview_module, "MAX_GROUPS", 1)
    first = _get(_TENANT_A).text
    assert "1 of 2 targets are on this page." in " ".join(first.split())
    assert "estate-link" not in first.split('id="estate-canvas"')[1].split("</section>")[0]
    (cursor,) = re.findall(r'estate\?cursor=([^"]+)">Next page', first)
    second = _get(_TENANT_A, params={"cursor": cursor}).text
    assert sorted(_names(first) + _names(second)) == ["alpha", "beta"]
    assert "Next page" not in second and "First page" in second
    after = _get(_TENANT_A, params={"cursor": "f" * 8 + "-ffff" * 3 + "-" + "f" * 12}).text
    assert "There are no targets on this page." in after


def test_links_that_do_not_fit_are_announced(
    two_tenants: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert 'data-test="estate-links-cut"' not in _get(_TENANT_A).text
    monkeypatch.setattr(overview_module, "MAX_LINKS", 0)
    monkeypatch.setattr(
        overview_module, "_page", _page_without_rows(overview_module._page), raising=True
    )
    assert 'data-test="estate-links-cut"' in _get(_TENANT_A).text


def _page_without_rows(real: object) -> object:
    def _page(rows: object, cursor: object, limit: int, as_of: datetime) -> object:
        if limit:
            return real(rows, cursor, limit, as_of)  # type: ignore[operator]
        fields = real(rows, cursor, 1, as_of)[1]  # type: ignore[operator]
        return [], {**fields, "complete": False, "limit_reason": "page_limit", "returned_count": 0}

    return _page


@pytest.mark.parametrize("cursor", ["", "unassigned", "' OR 1=1 --", "0a0a"])
def test_a_wrong_cursor_is_refused(two_tenants: None, cursor: str) -> None:
    assert _get(_TENANT_A, params={"cursor": cursor}).status_code == 422


@pytest.mark.parametrize("part", ["read_estate", "read_topology_status", "compute_drift"])
@pytest.mark.parametrize("error", ["database", "network", "timeout"])
def test_a_failed_read_is_503_without_any_number(
    two_tenants: None, monkeypatch: pytest.MonkeyPatch, part: str, error: str
) -> None:
    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(_SECRET)
        if error == "timeout":
            raise TimeoutError(_SECRET)
        raise OperationalError("SELECT 1", {"password": _SECRET}, Exception(_SECRET))

    monkeypatch.setattr(estate_route, part, _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A)
    assert response.status_code == 503
    assert 'data-test="estate-unavailable"' in response.text
    assert 'data-test="estate-totals"' not in response.text and not _names(response.text)
    assert 'href="/ui/topology?view=table"' in response.text
    assert any(entry["event"] == "ui_topology_estate_unavailable" for entry in logs)
    assert _SECRET not in response.text and _SECRET not in str(logs)


def test_nothing_on_the_map_changes_data(two_tenants: None) -> None:
    html = _get(_TENANT_A).text
    maps = html.split('id="estate-view"')[1].split('id="node-drawer"')[0]
    whole, focused = maps.split('id="estate-focus"')
    for word in ("<form", "contenteditable", "draggable", "hx-", "onclick"):
        assert word not in maps
    assert "<input" not in whole
    # The focused views have the two fields that find an asset, and no other.
    assert re.findall(r'<input\s+type="(.*?)"', focused) == ["search", "search"]
    assert focused.count("<input") == 2


# ---- the words on a card ---------------------------------------------------


def _health(**counts: int) -> HealthCounts:
    fields = dict.fromkeys(HealthCounts.model_fields, 0)
    return HealthCounts(**{**fields, **counts})


def test_own_failures_and_failures_from_others_are_apart() -> None:
    health = _health(nodes=1500, critical=2, healthy=3, unmonitored=1495, impacted_critical=1204)
    direct = [(pill.state, pill.text) for pill in estate_route._direct_pills(health)]
    assert direct == [
        ("critical", "2 critical"),
        ("healthy", "3 healthy"),
        ("unmonitored", "1,495 without a sensor"),
    ]
    propagated = [(pill.state, pill.text) for pill in estate_route._propagated_pills(health)]
    assert propagated == [("critical", "1,204 affected by a critical node")]
    assert estate_route._worst(health) == "critical"


def test_a_failure_from_others_does_not_make_a_card_critical() -> None:
    health = _health(nodes=2, healthy=2, impacted_critical=2, impacted_warning=1)
    assert estate_route._worst(health) == "healthy"
    assert [pill.state for pill in estate_route._propagated_pills(health)] == [
        "critical",
        "warning",
    ]


def test_health_that_is_not_known_is_never_shown_as_good() -> None:
    assert estate_route._worst(None) == "unknown"
    assert [pill.text for pill in estate_route._direct_pills(None)] == ["Health not known"]
    assert estate_route._freshness_pill(None, None, _NOW).state == "unknown"
    assert estate_route._worst(_health(unknown=1, healthy=5)) == "unknown"
    assert estate_route._worst(_health(nodes=4, unmonitored=4)) == "unmonitored"


@pytest.mark.parametrize(
    ("state", "hours", "expected"),
    [
        ("fresh", 1, ("healthy", "Read 1 h ago")),
        ("stale", 50, ("warning", "Stale: last read 2 d ago")),
        ("never", None, ("warning", "Never read")),
        ("skipped", None, ("unmonitored", "Not read for the map")),
        ("removed", 1, ("unmonitored", "Not read any more")),
        ("not_applicable", None, ("unmonitored", "No target to read")),
    ],
)
def test_freshness(state: str, hours: int | None, expected: tuple[str, str]) -> None:
    at = _NOW - timedelta(hours=hours) if hours is not None else None
    discovery = DiscoveryStatus.model_validate({"state": state, "last_success_at": at})
    pill = estate_route._freshness_pill(discovery, _health(), _NOW)
    assert (pill.state, pill.text) == expected
    old = estate_route._freshness_pill(discovery, _health(old_observations=1200), _NOW)
    assert (old.state, old.text) == ("warning", f"{expected[1]}, 1,200 nodes not seen lately")


def _drift(*kinds: str, target: uuid.UUID | None, **flags: bool) -> DriftReport:
    nodes = tuple(
        NodeDrift(uuid.uuid4(), kind, "vm", "vm", target, _NOW)  # type: ignore[arg-type]
        for kind in kinds
    )
    return DriftReport(
        since=_NOW,
        nodes=nodes,
        edges=(),
        capped=flags.get("capped", False),
        older_than_history=flags.get("older", False),
    )


def _drift_text(report: DriftReport, group_id: object) -> tuple[str, str]:
    group = overview_module.OverviewGroup.model_validate(
        {
            "id": group_id,
            "name": "one",
            "product": None,
            "removed": False,
            "node_count": 1,
            "asset_count": 1,
        }
    )
    drift = estate_route._count_drift(report, [group])
    pill = estate_route._drift_pill(drift.by_group[str(group_id)], complete=drift.complete)
    return pill.state, pill.text


def test_drift_counts_the_changes_of_this_target_only() -> None:
    one, other = uuid.uuid4(), uuid.uuid4()
    kinds = ("created", "created", "updated", "removed")
    text = ("drift", "2 new, 1 changed, 1 gone in 24 h")
    assert _drift_text(_drift(*kinds, target=one), one) == text
    assert _drift_text(_drift(*kinds, target=None), "unassigned") == text
    assert _drift_text(_drift(*kinds, target=other), one) == ("unmonitored", "No change in 24 h")
    # A target that is not on the page is not put under "no target".
    assert _drift_text(_drift(*kinds, target=other), "unassigned")[0] == "unmonitored"


@pytest.mark.parametrize("flag", ["capped", "older"])
def test_drift_that_is_not_complete_is_never_shown_as_no_change(flag: str) -> None:
    one = uuid.uuid4()
    some = _drift_text(_drift("created", target=one, **{flag: True}), one)
    assert some == ("drift", "At least 1 new in 24 h")
    none = _drift_text(_drift("created", target=uuid.uuid4(), **{flag: True}), one)
    assert none == ("unknown", "Changes in 24 h not known")
