# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What changed on the estate map, and the details of a removed node: for whom and in what words.

How MEHO works out a change is tested in ``test_topology_drift_service.py``, and
the marks on the map in ``browser/estate_browser.py``.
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

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdgeHistory,
    GraphNode,
    GraphNodeHistory,
    ServicePrincipalReadScope,
    Target,
    Tenant,
)
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import (
    WHOLE_TENANT,
    NoTargetViewError,
    TargetView,
    bound_target_view,
)
from meho_backplane.topology import drift as drift_service
from meho_backplane.topology import estate_drift as service
from meho_backplane.ui.routes.topology import estate_drift as route
from meho_backplane.ui.routes.topology.drift import parse_drift_window
from tests import test_ui_topology_overview as overview_tests
from tests.test_ui_operator_read_floor import _client

_bff_env = overview_tests._bff_env

_URL = "/ui/topology/api/drift"
_TENANT_A, _TENANT_B = overview_tests._TENANT_A, overview_tests._TENANT_B
_SECRET = "planted-" + "secret-4711"
_HOSTILE = '<img src=x onerror="alert(1)"><script>alert(1)</script>"\'{{7*7}}'


@dataclass
class _Tenant:
    """The rows of one tenant, by a short name."""

    id: uuid.UUID
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    targets: dict[str, uuid.UUID] = field(default_factory=dict)
    nodes: dict[str, uuid.UUID] = field(default_factory=dict)
    rows: list[Any] = field(default_factory=list)

    def target(self, name: str, **values: Any) -> None:
        self.targets[name] = uuid.uuid4()
        self.rows.append(
            Target(
                id=self.targets[name],
                tenant_id=self.id,
                name=name,
                product="vmware",
                host="host.example.test",
                **values,
            )
        )

    def _state(self, name: str, target: str | None, **values: Any) -> dict[str, Any]:
        target_id = str(self.targets[target]) if target else None
        return {
            "id": str(self.nodes[name]),
            "kind": "vm",
            "name": name,
            "target_id": target_id,
            "source": "auto",
            "discovered_by": "vmware",
            "first_seen": "2026-11-01T08:00:00+00:00",
            "last_seen": "2026-12-19T23:00:00+00:00",
            "properties": {},
        } | values

    def _change(self, name: str, kind: str, before: Any, after: Any, hours: float) -> None:
        self.rows.append(
            GraphNodeHistory(
                tenant_id=self.id,
                node_id=None if kind == "removed" else self.nodes[name],
                change_kind=kind,
                snapshot={"before": before, "after": after},
                valid_from=self.now - timedelta(hours=hours),
            )
        )

    def live(self, name: str, target: str | None) -> None:
        self.nodes[name] = uuid.uuid4()
        self.rows.append(
            GraphNode(
                id=self.nodes[name],
                tenant_id=self.id,
                kind="vm",
                name=name,
                target_id=self.targets[target] if target else None,
                source="auto",
                properties={},
                discovered_by="vmware",
                first_seen=self.now,
                last_seen=self.now,
            )
        )

    def added(self, name: str, target: str | None, hours: float = 1) -> None:
        self.live(name, target)
        self._change(name, "created", None, self._state(name, target), hours)

    def changed(
        self, name: str, target: str | None, before: dict, after: dict, hours: float = 1
    ) -> None:
        self.live(name, target)
        states = (self._state(name, target, properties=side) for side in (before, after))
        self._change(name, "updated", *states, hours)

    def removed(self, name: str, target: str | None, hours: float = 1, **values: Any) -> None:
        self.nodes[name] = uuid.uuid4()
        self._change(name, "removed", self._state(name, target, **values), None, hours)

    def old_record(self, days: float = 80) -> None:
        """A change of a link long ago, so that the history covers every window."""
        self.rows.append(
            GraphEdgeHistory(
                tenant_id=self.id,
                edge_id=None,
                change_kind="created",
                snapshot={"before": None, "after": {"id": str(uuid.uuid4()), "kind": "runs-on"}},
                valid_from=self.now - timedelta(days=days),
            )
        )


async def _save(*tenants: _Tenant) -> None:
    async with get_sessionmaker()() as session, session.begin():
        for tenant in tenants:
            slug = f"tenant-{tenant.id.hex[:4]}"
            session.add(Tenant(id=tenant.id, slug=slug, name=slug))
            await session.flush()
            for model in (Target, GraphNode, GraphNodeHistory, GraphEdgeHistory):
                session.add_all(row for row in tenant.rows if isinstance(row, model))
                await session.flush()


def _estate(tenant_id: uuid.UUID) -> _Tenant:
    made = _Tenant(tenant_id)
    made.target("alpha")
    made.target("beta")
    made.old_record()
    made.added("new", "alpha")
    made.changed(
        "moved",
        "alpha",
        {"power_state": "off", "version": "1", "password": "a", "x_token": "a"},
        {"power_state": "on", "version": "2", "password": "b", "x_token": "b"},
    )
    made.removed("gone", "alpha", hours=2, properties={"cpu": 4, "password": _SECRET})
    made.removed("gone-beta", "beta", hours=3, properties={"note": f"password={_SECRET}"})
    made.removed("gone-feed", None, hours=4, kind="power-feed")
    made.removed("gone-long-ago", "alpha", hours=24 * 10)
    return made


@pytest.fixture
def two(_bff_env: None) -> Iterator[tuple[_Tenant, _Tenant]]:
    made = _estate(_TENANT_A), _estate(_TENANT_B)
    asyncio.run(_save(*made))
    yield made


def _get(tenant_id: uuid.UUID, drift: str = "24h", url: str = _URL, **options: Any) -> Any:
    options.setdefault("params", {"drift": drift})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(overview_tests, "_URL", url)
        response: httpx.Response = overview_tests._get(tenant_id, **options)
    return response


def _open(tenant_id: uuid.UUID, node_id: uuid.UUID, hours: float = 24, **options: Any) -> Any:
    since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    url = f"/ui/topology/removed/{node_id}"
    return _get(tenant_id, url=url, params={"since": since}, **options)


def _words(answer: dict[str, Any], tenant: _Tenant, target: str) -> tuple[Any, ...]:
    own = str(tenant.targets[target])
    group = next((one for one in answer["groups"] if one["id"] == own), answer["other_groups"])
    return group["state"], group["text"], [badge["text"] for badge in group["badges"]]


def _text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split())


async def _scope(*entries: dict[str, Any]) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalReadScope(
                tenant_id=_TENANT_A,
                principal_sub="login-operator-service",
                entries=list(entries),
                set_by_sub="person-admin",
                set_at=datetime.now(UTC),
            )
        )


# ---- the marks ---------------------------------------------------------------


def test_the_answer_names_what_was_added_changed_and_removed(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two
    response = _get(_TENANT_A)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    answer = response.json()
    assert (answer["complete"], answer["notices"]) == (True, [])
    assert answer["summary"] == "Nodes in 24 h: 1 added, 1 changed, 3 removed."
    counts = ["1 added", "1 changed", "1 removed"]
    assert _words(answer, first, "alpha") == ("drift", "Changes in 24 h", counts)
    assert _words(answer, first, "beta") == ("drift", "Changes in 24 h", ["1 removed"])
    changed = {one["id"]: (one["change"], one["fields"]) for one in answer["changed"]}
    assert changed == {
        str(first.nodes["new"]): ("created", None),
        str(first.nodes["moved"]): ("updated", "Power state, Version and 2 other fields"),
    }
    removed = [(one["name"], one["kind"], one["group_label"]) for one in answer["removed"]]
    assert removed == [
        ("gone", "vm", "alpha"),
        ("gone-beta", "vm", "beta"),
        ("gone-feed", "power-feed", "Unassigned"),
    ]
    assert answer["removed"][2]["group"] == "unassigned"


def test_no_value_and_no_unknown_field_name_leaves_meho(two: tuple[_Tenant, _Tenant]) -> None:
    text = _get(_TENANT_A).text
    for word in (_SECRET, "password", "x_token", "token", "example.test"):
        assert word not in text, word


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ((), None),
        (("power_state",), "Power state"),
        (("api_token",), "1 field"),
        (("api_token", "password"), "2 fields"),
        (("name", "api_token"), "Name and 1 other field"),
        (("hostname", "fqdn"), "Host name"),
        (("name", "size", "state", "zone"), "Name, Size, State and 1 other field"),
        (("<b>name</b>",), "1 field"),
    ],
)
def test_changed_fields_in_words(keys: tuple[str, ...], expected: str | None) -> None:
    assert route._fields(keys) == expected


def test_no_reviewed_field_can_hold_a_secret() -> None:
    risky = re.compile(r"pass|secret|token|key|cred|auth|cert|login|user|note|descr|url")
    assert not [name for name in route._FIELD_WORDS if risky.search(name)]


def test_a_window_without_a_change_says_so(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two
    at = f"{datetime.now(UTC) - timedelta(minutes=2):%Y-%m-%dT%H:%M}Z"
    answer = _get(_TENANT_A, at).json()
    words = f"{at[:10]} {at[11:16]} UTC"
    assert answer["summary"] == f"No node was added, changed or removed since {words}."
    assert _words(answer, first, "alpha") == ("none", f"No change since {words}", [])
    assert (answer["groups"], answer["changed"], answer["removed"]) == ([], [], [])


def test_every_choice_of_the_page_has_words(two: tuple[_Tenant, _Tenant]) -> None:
    page = _get(_TENANT_A, url="/ui/topology/estate", params={"drift": "7d"}).text
    choices = page.split('id="estate-drift-window"')[1].split("</select>")[0]
    values = re.findall(r'<option value="(.*?)"', choices)
    assert values == ["", "1h", "24h", "7d", "30d", "custom"]
    for value in values[1:-1]:
        assert route._PRESET_WORDS[value] in _get(_TENANT_A, value).json()["summary"]
    # Without the script the controls would do nothing.
    assert re.search(r'<div id="estate-drift"[^>]* hidden>', page)


@pytest.mark.parametrize("drift", ["", "foo", "2999-01-01T00:00:00Z", "25h", "x" * 65, "<b>"])
def test_a_time_meho_cannot_use_is_refused_and_never_an_empty_answer(
    two: tuple[_Tenant, _Tenant], drift: str
) -> None:
    assert _get(_TENANT_A, drift).status_code == 422


def test_a_time_with_a_plain_plus_sign_works(two: tuple[_Tenant, _Tenant]) -> None:
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=5)
    answer = _get(_TENANT_A, at.isoformat().replace("+", " "))
    assert answer.status_code == 200
    assert datetime.fromisoformat(answer.json()["since"]) == at


# ---- what is missing ---------------------------------------------------------


def test_a_time_too_long_ago_says_where_the_changes_really_start(
    two: tuple[_Tenant, _Tenant],
) -> None:
    answer = _get(_TENANT_A, "2020-01-01T00:00:00Z").json()
    since = datetime.fromisoformat(answer["since"])
    assert timedelta(days=30) - (datetime.now(UTC) - since) < timedelta(minutes=1)
    (notice,) = answer["notices"]
    assert "30 days at most" in notice and f"{since:%Y-%m-%d %H:%M} UTC" in notice


def test_history_that_is_not_kept_is_never_no_change(
    two: tuple[_Tenant, _Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = two
    monkeypatch.setenv("TOPOLOGY_HISTORY_RETENTION_DAYS", "7")
    get_settings.cache_clear()
    answer = _get(_TENANT_A, "30d").json()
    assert answer["complete"] is False
    assert any("MEHO keeps changes for 7 days." in notice for notice in answer["notices"])
    assert answer["summary"].startswith("Nodes in 30 days: at least 1 added")
    assert _words(answer, first, "alpha")[:2] == ("drift", "At least these changes in 30 days")
    assert answer["other_groups"]["state"] == "unknown"
    assert answer["other_groups"]["text"] == "Changes in 30 days not known"


def test_too_many_changes_say_so(
    two: tuple[_Tenant, _Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(drift_service, "MAX_CHANGED", 2)
    answer = _get(_TENANT_A).json()
    assert answer["complete"] is False
    assert any("Pick a shorter time." in notice for notice in answer["notices"])
    assert "at least" in answer["summary"]
    assert answer["other_groups"]["state"] == "unknown"


def test_a_record_that_starts_late_is_named(_bff_env: None) -> None:
    made = _Tenant(_TENANT_A)
    made.target("alpha")
    made.added("new", "alpha", hours=2)
    asyncio.run(_save(made))
    answer = _get(_TENANT_A, "7d").json()
    (notice,) = answer["notices"]
    assert notice.startswith("The oldest change on record is from ")
    assert answer["other_groups"]["text"] == "No recorded change in 7 days"
    assert _get(_TENANT_A, "1h").json()["notices"] == []


def test_an_estate_without_any_record_does_not_say_no_change(_bff_env: None) -> None:
    made = _Tenant(_TENANT_A)
    made.target("alpha")
    made.live("vm", "alpha")
    asyncio.run(_save(made))
    answer = _get(_TENANT_A).json()
    assert answer["notices"] == ["MEHO has no record of any change in this estate yet."]
    assert answer["summary"].startswith("MEHO has no record that a node was added")


def test_removed_nodes_without_a_card_are_counted(
    two: tuple[_Tenant, _Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(route, "MAX_REMOVED_CARDS", 1)
    answer = _get(_TENANT_A).json()
    assert [one["name"] for one in answer["removed"]] == ["gone"]
    assert answer["removed_total"] == 3
    assert answer["notices"] == ["The map has cards for 1 of 3 removed nodes."]


# ---- who sees what -----------------------------------------------------------


def test_a_second_tenant_gets_only_its_own_changes(two: tuple[_Tenant, _Tenant]) -> None:
    first, second = two
    for own, other in ((first, second), (second, first)):
        text = _get(own.id).text
        assert str(own.nodes["gone"]) in text and str(own.targets["alpha"]) in text
        for foreign in (*other.nodes.values(), *other.targets.values()):
            assert str(foreign) not in text
    named = {"drift": "24h", "tenant_id": str(_TENANT_A)}
    assert str(first.nodes["gone"]) not in _get(_TENANT_B, params=named).text


def test_a_service_login_sees_only_changes_of_its_read_scope(
    two: tuple[_Tenant, _Tenant],
) -> None:
    first, _ = two
    asyncio.run(_scope({"target_name_pattern": "alpha"}))
    response = _get(_TENANT_A, kind="service")
    answer = response.json()
    assert answer["summary"] == "Nodes in 24 h: 1 added, 1 changed, 1 removed."
    assert [one["name"] for one in answer["removed"]] == ["gone"]
    assert "beta" not in response.text and "feed" not in response.text
    unknown = _open(_TENANT_A, uuid.uuid4(), kind="service")
    for hidden in ("gone-beta", "gone-feed"):
        refused = _open(_TENANT_A, first.nodes[hidden], kind="service")
        assert (refused.status_code, refused.text) == (404, unknown.text)
    assert _open(_TENANT_A, first.nodes["gone"], kind="service").status_code == 200


def _as(first: _Tenant, view: TargetView) -> tuple[set[str | None], list[str]]:
    """The changes a signed-in person gets with *view*, and which removed nodes open."""
    operator = _operator(first.id)

    async def read() -> tuple[set[str | None], list[str]]:
        with bound_target_view(view):
            since = first.now - timedelta(hours=24)
            drift = await service.read_estate_drift(operator, since=since, now=datetime.now(UTC))
            opened = []
            for name in ("gone", "gone-beta", "gone-feed"):
                try:
                    await service.read_removed_asset(operator, first.nodes[name], since=since)
                    opened.append(name)
                except service.RemovedAssetNotFoundError:
                    pass
            return {one.node.name for one in drift.changes}, opened

    return asyncio.run(read())


def _operator(tenant_id: uuid.UUID) -> Any:
    return Operator(
        sub="person",
        name="Person",
        email=None,
        raw_jwt="not-a-real-token",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


def test_a_view_that_hides_targets_hides_their_changes(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two
    everything = {"new", "moved", "gone", "gone-beta", "gone-feed"}
    assert _as(first, WHOLE_TENANT) == (everything, ["gone", "gone-beta", "gone-feed"])
    assert _as(first, TargetView("caller", sees_nothing=True)) == (set(), [])


def test_a_target_meho_does_not_know_is_for_those_who_see_everything(_bff_env: None) -> None:
    made = _Tenant(_TENANT_A)
    made.target("alpha")
    made.target("beta")
    made.removed("lost", None, target_id=str(uuid.uuid4()))
    asyncio.run(_save(made))
    asyncio.run(_scope({"target_name_pattern": "alpha"}, {"no_target": True}))
    assert [one["name"] for one in _get(_TENANT_A).json()["removed"]] == ["lost"]
    assert _get(_TENANT_A, kind="service").json()["removed"] == []
    assert _open(_TENANT_A, made.nodes["lost"], kind="service").status_code == 404


def test_a_deleted_target_stays_hidden_when_the_read_scope_covers_all_that_are_left(
    _bff_env: None,
) -> None:
    made = _Tenant(_TENANT_A)
    made.target("alpha")
    made.old_record()
    made.removed("gone", "alpha")
    deleted = str(uuid.uuid4())
    made.removed("lost", None, target_id=deleted)
    made.live("lost-changed", None)
    states = (
        made._state("lost-changed", None, target_id=deleted, properties={"version": version})
        for version in ("1", "2")
    )
    made._change("lost-changed", "updated", *states, 1)
    asyncio.run(_save(made))
    asyncio.run(_scope({"target_name_pattern": "alpha"}, {"no_target": True}))

    person = _get(_TENANT_A).json()
    assert {one["name"] for one in person["removed"]} == {"gone", "lost"}
    assert [one["id"] for one in person["changed"]] == [str(made.nodes["lost-changed"])]
    assert _open(_TENANT_A, made.nodes["lost"]).status_code == 200

    response = _get(_TENANT_A, kind="service")
    answer = response.json()
    assert [one["name"] for one in answer["removed"]] == ["gone"]
    assert (answer["changed"], answer["removed_total"]) == ([], 1)
    assert answer["summary"] == "Nodes in 24 h: 0 added, 0 changed, 1 removed."
    assert "lost" not in response.text and str(made.nodes["lost-changed"]) not in response.text
    unknown = _open(_TENANT_A, uuid.uuid4(), kind="service")
    refused = _open(_TENANT_A, made.nodes["lost"], kind="service")
    assert (refused.status_code, refused.text) == (404, unknown.text)
    assert _open(_TENANT_A, made.nodes["gone"], kind="service").status_code == 200


def test_a_read_scope_of_no_target_shows_only_nodes_that_never_had_one(_bff_env: None) -> None:
    made = _Tenant(_TENANT_A)
    made.removed("lost", None, target_id=str(uuid.uuid4()))
    made.removed("gone-feed", None)
    asyncio.run(_save(made))

    # A service login without a read scope may see every target, like a person.
    for kind in (None, "service"):
        names = {one["name"] for one in _get(_TENANT_A, kind=kind).json()["removed"]}
        assert names == {"lost", "gone-feed"}, kind

    asyncio.run(_scope({"no_target": True}))
    answer = _get(_TENANT_A, kind="service").json()
    assert [one["name"] for one in answer["removed"]] == ["gone-feed"]
    assert answer["removed_total"] == 1
    assert _open(_TENANT_A, made.nodes["gone-feed"], kind="service").status_code == 200
    assert _open(_TENANT_A, made.nodes["lost"], kind="service").status_code == 404
    assert _open(_TENANT_A, made.nodes["lost"]).status_code == 200


def test_a_reader_and_a_caller_without_a_session_get_nothing(
    two: tuple[_Tenant, _Tenant],
) -> None:
    first, _ = two
    gone = first.nodes["gone"]
    for refused in (
        _get(_TENANT_A, role=TenantRole.READ_ONLY),
        _open(_TENANT_A, gone, role=TenantRole.READ_ONLY),
    ):
        assert refused.status_code == 403 and "gone" not in refused.text
    for path in (f"{_URL}?drift=24h", f"/ui/topology/removed/{gone}?since=2026-12-01T00:00:00Z"):
        assert _client(uuid.uuid4()).get(path).status_code == 302


# ---- the details of a removed node -------------------------------------------


def test_the_details_of_a_removed_node_only_read(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two
    response = _open(_TENANT_A, first.nodes["gone"])
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    html, text = response.text, _text(response.text)
    for words in (
        "Removed — historical view",
        "Kind vm",
        "Was in alpha",
        "Last seen 2026-12-19 23:00 UTC",
        "First seen 2026-11-01 08:00 UTC",
        "Found by vmware",
        "Cpu 4",
        "Password (hidden)",
    ):
        assert words in text, words
    assert _SECRET not in html
    assert _SECRET not in _open(_TENANT_A, first.nodes["gone-beta"]).text
    for word in ("<form", "<input", "<a ", "hx-", "onclick", "<script", "annotate", "refresh"):
        assert word not in html.lower(), word
    assert re.findall(r"<button[^>]*>(.*?)</button>", html) == ["Close"]


def test_every_other_id_gives_one_and_the_same_404(two: tuple[_Tenant, _Tenant]) -> None:
    first, second = two
    unknown = _open(_TENANT_B, uuid.uuid4())
    assert unknown.status_code == 404
    assert "Removed node not found" in unknown.text and 'id="node-drawer"' in unknown.text
    for tenant_id, node_id in (
        (_TENANT_B, first.nodes["gone"]),  # of another tenant
        (_TENANT_B, first.nodes["new"]),
        (_TENANT_B, second.nodes["new"]),  # live
        (_TENANT_B, second.nodes["gone-long-ago"]),  # before the window
    ):
        refused = _open(tenant_id, node_id)
        assert (refused.status_code, refused.text) == (404, unknown.text)
        assert str(node_id) not in refused.text


@pytest.mark.parametrize("since", ["0001-01-01T00:00:00", "0001-01-01T00:00:00+05:00"])
def test_a_very_old_start_does_not_open_more_than_the_longest_window(
    two: tuple[_Tenant, _Tenant], since: str
) -> None:
    first, _ = two
    first.rows = []
    first.removed("gone-in-autumn", "alpha", hours=24 * 60)

    async def _add() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(first.rows)

    asyncio.run(_add())

    def opened(name: str) -> int:
        url = f"/ui/topology/removed/{first.nodes[name]}"
        return int(_get(_TENANT_A, url=url, params={"since": since}).status_code)

    assert (opened("gone-long-ago"), opened("gone-in-autumn")) == (200, 404)


def test_a_start_too_far_in_the_future_is_404(two: tuple[_Tenant, _Tenant]) -> None:
    first, _ = two
    url = f"/ui/topology/removed/{first.nodes['gone']}"
    for since in ("9999-12-31T23:59:59-05:00", "9999-12-31T23:59:59Z"):
        assert _get(_TENANT_A, url=url, params={"since": since}).status_code == 404, since


def test_text_from_outside_is_only_text(_bff_env: None) -> None:
    made = _Tenant(_TENANT_A)
    made.target(_HOSTILE)
    made.removed(
        _HOSTILE,
        _HOSTILE,
        kind=_HOSTILE,
        discovered_by=_HOSTILE,
        last_seen=_HOSTILE,
        properties={"os_name": _HOSTILE, _HOSTILE: "x", "list": [_HOSTILE]},
    )
    asyncio.run(_save(made))
    html = _open(_TENANT_A, made.nodes[_HOSTILE]).text
    assert "&lt;img src=x" in html and "{{7*7}}" in html
    assert "Last seen Not known" in _text(html)
    for danger in ("<img", "<script"):
        assert danger not in html


@pytest.mark.parametrize(
    "fault", [OperationalError("select", {}, Exception(_SECRET)), NoTargetViewError()]
)
@pytest.mark.parametrize("part", ["drift", "removed"])
def test_a_failed_read_is_503_and_never_no_change(
    two: tuple[_Tenant, _Tenant], monkeypatch: pytest.MonkeyPatch, fault: Exception, part: str
) -> None:
    async def _fail(*_args: object, **_kwargs: object) -> None:
        raise fault

    first, _ = two
    monkeypatch.setattr(route, "read_estate_drift", _fail)
    monkeypatch.setattr(route, "read_removed_asset", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A) if part == "drift" else _open(_TENANT_A, first.nodes["gone"])
    assert (response.status_code, response.json()) == (
        503,
        {"detail": f"topology_{part}_unavailable"},
    )
    assert any(entry["event"] == f"ui_topology_{part}_unavailable" for entry in logs)
    assert _SECRET not in str(logs)


@pytest.mark.parametrize(
    ("given", "since"),
    [
        (None, None),
        ("", None),
        ("invalid", None),
        ("24h", datetime(2026, 12, 5, 12, tzinfo=UTC)),
        ("2026-12-05T10:00:00Z", datetime(2026, 12, 5, 10, tzinfo=UTC)),
        # Now, later, and times that do not fit into a UTC date give no window.
        ("2026-12-06T12:00:00Z", None),
        ("2026-12-07T12:00:00Z", None),
        ("0001-01-01T00:00:00+01:00", None),
        ("9999-12-31T23:59:59-01:00", None),
        # Never more than 30 days back.
        ("2020-01-01T00:00:00Z", datetime(2026, 11, 6, 12, tzinfo=UTC)),
    ],
)
def test_the_start_of_the_changes(given: str | None, since: datetime | None) -> None:
    now = datetime(2026, 12, 6, 12, tzinfo=UTC)
    label, start = parse_drift_window(given, now=now)
    assert start == since
    assert label == ("24h" if given == "24h" else since.isoformat() if since else "")
