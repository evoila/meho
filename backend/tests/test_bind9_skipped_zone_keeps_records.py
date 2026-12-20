# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A DNS zone that MEHO cannot read keeps its known records on the map.

Each test makes two real refreshes of a bind9 target with stand-in SSH
answers (no host). The first reads both zones, so the name
``vault.secret.example.com`` of the second zone is on the map. In the
second refresh the read of the second zone file:

* fails with a plain error text: the refresh fails and stores nothing;
* is refused (``Permission denied``): the zone is skipped as
  ``not_allowed``;
* gives an answer that is not UTF-8 text and the ``cat`` failed: the zone
  is skipped as ``read_failed``;
* gives an answer that is not UTF-8 text and the ``cat`` worked: the zone
  is skipped as ``not_text``.

In every case the known name stays on the map with its edge, and the
target node names the skipped zone and why. A zone that was read and has
lost a name, and a zone that is gone from the server's configuration,
lose their names. A name that is in two views keeps the records
of the view that could not be read.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.connectors._shared.dns_topology import DnsRecord, dns_records_of
from meho_backplane.connectors.bind9.connector import Bind9Connector
from meho_backplane.connectors.bind9.topology import Bind9TopologyReadError
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, Target
from meho_backplane.settings import get_settings
from meho_backplane.topology.refresh import refresh_target_topology
from tests.test_connectors_dns_topology import _CHECKCONF, _ZONEFILE, _bind9_runner, _proc
from tests.test_topology_refresh_incomplete_lists import (
    _live_nodes,
    _op,
    _refresh_with,
    _seed_target,
)

_KNOWN = "vault.secret.example.com"
_SECRET_ZONE = (
    "$TTL 300\n@ IN SOA ns1 hostmaster 1 3600 600 86400 300\n@ IN NS ns1\nvault IN A 192.0.2.20\n"
)
_SECRET_CAT = "cat '/etc/bind/db.secret'"
_SECRET_STATUS = "cat '/etc/bind/db.secret' > /dev/null"
_NOT_UTF8 = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _runner(secret: dict[str, Any], checkconf: str = _CHECKCONF) -> Any:
    """The SSH stand-in: the zone list, the first zone, and *secret* for the second zone."""
    return _bind9_runner(
        {
            "named-checkconf -p": _proc(checkconf),
            "cat '/etc/bind/db.example.com'": _proc(_ZONEFILE),
            **secret,
        }
    )


async def _target_node(tenant_id: uuid.UUID) -> GraphNode:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id,
                    GraphNode.kind == "target",
                    GraphNode.name == "dns-test",
                )
            )
        ).scalar_one()


async def _live_edges_of(tenant_id: uuid.UUID, name: str) -> int:
    async with get_sessionmaker()() as session:
        node_id = (
            await session.execute(
                select(GraphNode.id).where(GraphNode.tenant_id == tenant_id, GraphNode.name == name)
            )
        ).scalar_one()
        rows = await session.execute(
            select(GraphEdge.id).where(
                GraphEdge.from_node_id == node_id, GraphEdge.last_seen.is_not(None)
            )
        )
        return len(rows.all())


async def _two_refreshes(monkeypatch: pytest.MonkeyPatch, second: Any) -> tuple[uuid.UUID, Any]:
    """Refresh with both zones read, then with *second*; return the tenant and the 2nd result."""
    tenant_id = uuid.uuid4()
    target = await _seed_target(tenant_id, name="dns-test", product="bind9", host="192.0.2.53")
    connector = Bind9Connector()
    with _refresh_with(Bind9Connector, connector):
        monkeypatch.setattr(connector, "_run_command", _runner({_SECRET_CAT: _proc(_SECRET_ZONE)}))
        await refresh_target_topology(target, _op(tenant_id))
        assert ("dns-record", _KNOWN) in await _live_nodes(tenant_id)
        assert await _live_edges_of(tenant_id, _KNOWN) == 1
        monkeypatch.setattr(connector, "_run_command", second)
        try:
            result: Any = await refresh_target_topology(target, _op(tenant_id))
        except Bind9TopologyReadError as exc:
            result = exc
    return tenant_id, result


@pytest.mark.parametrize(
    ("secret", "reason"),
    [
        ({_SECRET_CAT: _proc("", "cat: /etc/bind/db.secret: Permission denied", 1)}, "not_allowed"),
        ({_SECRET_STATUS: _proc("1\n"), _SECRET_CAT: _NOT_UTF8}, "read_failed"),
        ({_SECRET_STATUS: _proc("0\n"), _SECRET_CAT: _NOT_UTF8}, "not_text"),
    ],
    ids=["permission-denied", "not-utf8-failed-read", "not-utf8-file"],
)
async def test_a_skipped_zone_keeps_its_known_records_and_says_why(
    monkeypatch: pytest.MonkeyPatch, secret: dict[str, Any], reason: str
) -> None:
    tenant_id, result = await _two_refreshes(monkeypatch, _runner(secret))

    assert result.removed_nodes == 0, result
    assert result.removed_edges == 0, result
    assert ("dns-record", _KNOWN) in await _live_nodes(tenant_id)
    assert await _live_edges_of(tenant_id, _KNOWN) == 1
    target = await _target_node(tenant_id)
    assert target.properties["zones_skipped"] == [{"zone": "secret.example.com", "reason": reason}]


async def test_a_plain_failed_read_fails_the_refresh_and_keeps_the_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = {_SECRET_CAT: _proc("", "cat: /etc/bind/db.secret: Input/output error", 1)}

    tenant_id, result = await _two_refreshes(monkeypatch, _runner(error))

    assert isinstance(result, Bind9TopologyReadError)
    assert ("dns-record", _KNOWN) in await _live_nodes(tenant_id)
    assert await _live_edges_of(tenant_id, _KNOWN) == 1


async def test_a_name_that_a_read_zone_lost_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_zone = _SECRET_ZONE.replace("vault IN A 192.0.2.20\n", "")

    tenant_id, result = await _two_refreshes(monkeypatch, _runner({_SECRET_CAT: _proc(empty_zone)}))

    assert result.removed_nodes == 1, result
    assert ("dns-record", _KNOWN) not in await _live_nodes(tenant_id)


async def test_the_names_of_a_zone_gone_from_the_configuration_are_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkconf = _CHECKCONF.replace(
        'zone "secret.example.com" {\n\ttype master;\n\tfile "/etc/bind/db.secret";\n};\n', ""
    )

    tenant_id, result = await _two_refreshes(monkeypatch, _runner({}, checkconf))

    assert result.removed_nodes == 1, result
    assert ("dns-record", _KNOWN) not in await _live_nodes(tenant_id)


_VIEWS = (
    'view "internal" {\n\tzone "example.com" {\n\t\ttype master;\n'
    '\t\tfile "/etc/bind/internal/db.example.com";\n\t};\n};\n'
    'view "external" {\n\tzone "example.com" {\n\t\ttype master;\n'
    '\t\tfile "/etc/bind/external/db.example.com";\n\t};\n};\n'
)
_INTERNAL = "$TTL 300\n@ IN SOA ns1 hostmaster 1 3600 600 86400 300\nweb01 IN A 10.0.0.10\n"
_EXTERNAL = "$TTL 300\n@ IN SOA ns1 hostmaster 1 3600 600 86400 300\nweb01 IN A 192.0.2.10\n"


async def test_a_name_in_two_views_keeps_the_records_of_the_view_that_was_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid.uuid4()
    target = await _seed_target(tenant_id, name="dns-test", product="bind9", host="192.0.2.53")
    connector = Bind9Connector()
    both = {
        "named-checkconf -p": _proc(_VIEWS),
        "cat '/etc/bind/internal/db.example.com'": _proc(_INTERNAL),
        "cat '/etc/bind/external/db.example.com'": _proc(_EXTERNAL),
    }
    refused = {
        **both,
        "cat '/etc/bind/internal/db.example.com'": _proc(
            "", "cat: /etc/bind/internal/db.example.com: Permission denied", 1
        ),
    }
    with _refresh_with(Bind9Connector, connector):
        monkeypatch.setattr(connector, "_run_command", _bind9_runner(both))
        await refresh_target_topology(target, _op(tenant_id))
        monkeypatch.setattr(connector, "_run_command", _bind9_runner(refused))
        await refresh_target_topology(target, _op(tenant_id))

    async with get_sessionmaker()() as session:
        node = (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id, GraphNode.name == "web01.example.com"
                )
            )
        ).scalar_one()
    assert node.last_seen is not None
    assert node.properties["records"] == [
        {"type": "A", "value": "10.0.0.10", "zone": "example.com", "view": "internal"},
        {"type": "A", "value": "192.0.2.10", "zone": "example.com", "view": "external"},
    ]


# The review findings of pull request 8060: each case below lost or invented
# a record, edge or link before the refresh read live rows of this target only.
_IN = "cat '/etc/bind/internal/db.example.com'"
_EX = "cat '/etc/bind/external/db.example.com'"
_HEAD = "$TTL 300\n@ IN SOA ns1 hostmaster 1 3600 600 86400 300\n"
_IN_REC = {"type": "A", "value": "10.0.0.10", "zone": "example.com", "view": "internal"}
_EX_REC = {"type": "A", "value": "192.0.2.10", "zone": "example.com", "view": "external"}


def _views(internal: Any, external: Any) -> Any:
    """The SSH stand-in of a server with two views; a ``str`` is a zone file."""

    def answer(path: str, zone: Any) -> Any:
        if zone is None:
            return _proc("", f"cat: {path}: Permission denied", 1)
        return _proc(_HEAD + zone)

    return _bind9_runner(
        {
            "named-checkconf -p": _proc(_VIEWS),
            _IN: answer("/etc/bind/internal/db.example.com", internal),
            _EX: answer("/etc/bind/external/db.example.com", external),
        }
    )


async def _refresh_each(
    monkeypatch: pytest.MonkeyPatch, tenant_id: uuid.UUID, target: Any, *runners: Any
) -> None:
    connector = Bind9Connector()
    with _refresh_with(Bind9Connector, connector):
        for runner in runners:
            monkeypatch.setattr(connector, "_run_command", runner)
            await refresh_target_topology(target, _op(tenant_id))


async def _new_target(tenant_id: uuid.UUID | None = None, name: str = "dns-test") -> Any:
    """A bind9 target; a new tenant unless *tenant_id* is given."""
    fields: dict[str, Any] = {"name": name, "product": "bind9", "host": "192.0.2.53"}
    if tenant_id is None:
        return await _seed_target(uuid.uuid4(), **fields)
    target = Target(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        port=443,
        secret_ref="vault:secret/data/topology-refresh",
        auth_model="shared_service_account",
        **fields,
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(target)
    return target


async def _node(tenant_id: uuid.UUID, name: str) -> GraphNode:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(
                select(GraphNode).where(GraphNode.tenant_id == tenant_id, GraphNode.name == name)
            )
        ).scalar_one()


async def _edge(tenant_id: uuid.UUID, from_name: str, to_name: str) -> GraphEdge:
    from_node, to_node = await _node(tenant_id, from_name), await _node(tenant_id, to_name)
    async with get_sessionmaker()() as session:
        return (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.from_node_id == from_node.id, GraphEdge.to_node_id == to_node.id
                )
            )
        ).scalar_one()


async def test_a_kept_name_keeps_its_link_to_a_vm_and_when_both_were_last_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await _new_target()
    tenant_id = target.tenant_id
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                kind="vm",
                name="vault",
                properties={},
                discovered_by="test",
                last_seen=datetime.now(UTC),
            )
        )
    await _refresh_each(monkeypatch, tenant_id, target, _runner({_SECRET_CAT: _proc(_SECRET_ZONE)}))
    link = await _edge(tenant_id, _KNOWN, "vault")
    seen = (await _node(tenant_id, _KNOWN)).last_seen
    refused = _proc("", "cat: /etc/bind/db.secret: Permission denied", 1)

    await _refresh_each(monkeypatch, tenant_id, target, _runner({_SECRET_CAT: refused}))

    after = await _edge(tenant_id, _KNOWN, "vault")
    assert after.last_seen is not None
    assert after.last_seen == link.last_seen
    assert (await _node(tenant_id, _KNOWN)).last_seen == seen


async def test_a_kept_name_drops_the_record_of_the_view_that_was_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await _new_target()
    first = _views("web01 IN A 10.0.0.10\n", "web01 IN A 192.0.2.10\n")

    await _refresh_each(monkeypatch, target.tenant_id, target, first, _views(None, ""))

    node = await _node(target.tenant_id, "web01.example.com")
    assert node.last_seen is not None
    assert node.properties["records"] == [_IN_REC]


async def test_a_name_removed_earlier_does_not_bring_back_its_old_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await _new_target()
    runners = (
        _views("web01 IN A 10.0.0.10\n", ""),
        _views("", ""),
        _views(None, "web01 IN A 192.0.2.10\n"),
    )

    await _refresh_each(monkeypatch, target.tenant_id, target, *runners)

    node = await _node(target.tenant_id, "web01.example.com")
    assert node.properties["records"] == [_EX_REC]


async def test_a_name_never_gets_a_record_of_another_dns_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_a = await _new_target(name="dns-a")
    server_b = await _new_target(server_a.tenant_id, name="dns-b")
    both = _views("web01 IN A 10.0.0.10\n", "web01 IN A 192.0.2.10\n")

    await _refresh_each(monkeypatch, server_a.tenant_id, server_a, both)
    await _refresh_each(
        monkeypatch, server_a.tenant_id, server_b, _views(None, "web01 IN A 192.0.2.10\n")
    )

    node = await _node(server_a.tenant_id, "web01.example.com")
    assert node.properties["records"] == [_EX_REC]


async def test_an_alias_of_the_skipped_view_keeps_its_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await _new_target()
    names = "web01 IN A 10.0.0.10\ndb IN A 10.0.0.20\n"
    first = _views(names + "www IN CNAME web01\n", names + "www IN CNAME db\n")

    await _refresh_each(
        monkeypatch, target.tenant_id, target, first, _views(None, names + "www IN CNAME db\n")
    )

    for alias_target in ("web01.example.com", "db.example.com"):
        edge = await _edge(target.tenant_id, "www.example.com", alias_target)
        assert edge.last_seen is not None, alias_target


async def test_a_name_a_person_promoted_keeps_its_edge_to_the_dns_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = await _new_target()
    tenant_id = target.tenant_id
    await _refresh_each(monkeypatch, tenant_id, target, _runner({_SECRET_CAT: _proc(_SECRET_ZONE)}))
    async with get_sessionmaker()() as session, session.begin():
        (await session.get(GraphNode, (await _node(tenant_id, _KNOWN)).id)).source = "curated"
    refused = _proc("", "cat: /etc/bind/db.secret: Permission denied", 1)

    await _refresh_each(monkeypatch, tenant_id, target, _runner({_SECRET_CAT: refused}))

    assert (await _edge(tenant_id, _KNOWN, "dns-test")).last_seen is not None
    assert (await _node(tenant_id, _KNOWN)).properties["records"] == [
        {"type": "A", "value": "192.0.2.20", "zone": "secret.example.com"}
    ]


def test_a_stored_record_with_a_missing_or_wrong_field_is_left_out() -> None:
    rows = [
        {"type": "A", "value": "192.0.2.10", "zone": "example.com", "view": 7},
        {"type": "A", "value": None, "zone": "example.com"},
        {"type": "A", "zone": "example.com"},
        {},
    ]

    assert dns_records_of("web01.example.com", rows) == [
        DnsRecord(name="web01.example.com", type="A", value="192.0.2.10", zone="example.com")
    ]


def test_malformed_skipped_zones_and_records_properties_do_not_crash() -> None:
    from meho_backplane.connectors._shared.dns_topology import records_of_zones, skipped_zones
    from meho_backplane.connectors.schemas import NodeHint

    bad_target = NodeHint(kind="target", name="dns-1", properties={"zones_skipped": "bad"})
    assert skipped_zones([bad_target]) == frozenset()

    list_view_target = NodeHint(
        kind="target",
        name="dns-2",
        properties={"zones_skipped": [{"zone": "example.com", "view": ["not-a-str"]}]},
    )
    zones = skipped_zones([list_view_target])
    assert zones == frozenset({("example.com", None)})

    assert records_of_zones({"records": "not-a-list"}, zones) == []
    assert records_of_zones(
        {"records": [{"type": "A", "value": "192.0.2.10", "zone": "example.com", "view": ["x"]}]},
        zones,
    ) == [{"type": "A", "value": "192.0.2.10", "zone": "example.com", "view": ["x"]}]


@pytest.mark.parametrize(
    "status_proc",
    [
        _proc("", "", 0),
        _proc("not-a-number\n", "", 0),
        _proc("²\n", "", 0),
        _proc("0\n", "ssh failed", 1),
    ],
    ids=["empty-stdout", "non-numeric", "unicode-digit", "nonzero-exit"],
)
async def test_cat_exit_status_failure_raises_and_keeps_existing_records(
    monkeypatch: pytest.MonkeyPatch, status_proc: Any
) -> None:
    from meho_backplane.connectors.bind9.topology import Bind9TopologyReadError

    target = await _new_target()
    tenant_id = target.tenant_id
    await _refresh_each(monkeypatch, tenant_id, target, _runner({_SECRET_CAT: _proc(_SECRET_ZONE)}))
    seen_before = (await _node(tenant_id, _KNOWN)).last_seen

    status_cmd = "cat '/etc/bind/db.secret' > /dev/null 2>&1; echo $?"
    bad_runner = _runner(
        {
            status_cmd: status_proc,
            _SECRET_CAT: UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
        }
    )
    connector = Bind9Connector()
    with _refresh_with(Bind9Connector, connector):
        monkeypatch.setattr(connector, "_run_command", bad_runner)
        with pytest.raises(Bind9TopologyReadError):
            await refresh_target_topology(target, _op(tenant_id))

    after = await _node(tenant_id, _KNOWN)
    assert after.last_seen == seen_before


async def test_scoped_mode_keeps_own_records_and_isolates_second_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _scoped_mode(*_args: Any, **_kwargs: Any) -> str:
        return "scoped"

    monkeypatch.setattr("meho_backplane.topology.refresh.read_identity_mode", _scoped_mode)
    target_a = await _new_target(name="dns-tenant-a")
    target_b = await _new_target(name="dns-tenant-b")
    await _refresh_each(
        monkeypatch, target_a.tenant_id, target_a, _runner({_SECRET_CAT: _proc(_SECRET_ZONE)})
    )
    refused = _proc("", "cat: /etc/bind/db.secret: Permission denied", 1)
    await _refresh_each(monkeypatch, target_a.tenant_id, target_a, _runner({_SECRET_CAT: refused}))
    await _refresh_each(monkeypatch, target_b.tenant_id, target_b, _runner({_SECRET_CAT: refused}))

    node_a = await _node(target_a.tenant_id, _KNOWN)
    assert node_a.last_seen is not None
    assert node_a.source_scope == f"target:{target_a.id}"
    assert node_a.properties["records"] == [
        {"type": "A", "value": "192.0.2.20", "zone": "secret.example.com"}
    ]
    async with get_sessionmaker()() as session:
        nodes_b = (
            (
                await session.execute(
                    select(GraphNode).where(
                        GraphNode.tenant_id == target_b.tenant_id, GraphNode.name == _KNOWN
                    )
                )
            )
            .scalars()
            .all()
        )
    assert nodes_b == []
