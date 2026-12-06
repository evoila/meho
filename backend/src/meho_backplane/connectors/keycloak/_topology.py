# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Topology discovery for Keycloak Admin REST (:class:`KeycloakConnector`).

Reads only GET admin endpoints (fail-closed on HTTP/schema errors):
* ``GET /admin/realms`` -> ``kind="realm"`` nodes (``belongs-to`` target)
* ``GET /admin/realms/{realm}/identity-provider/instances``
  -> ``kind="identity-provider"`` nodes with ``realm --authenticates-via--> idp`` edges.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from meho_backplane.connectors.schemas import EdgeHint, NodeHint, TopologyHints

__all__ = [
    "KeycloakGetList",
    "build_keycloak_topology_hints",
    "discover_keycloak_topology",
]

KeycloakGetList = Callable[[str], Awaitable[list[Any]]]


def build_keycloak_topology_hints(
    target_name: str,
    realms: list[dict[str, Any]],
    idps_by_realm: Mapping[str, list[dict[str, Any]]] | None = None,
    *,
    target_host: str | None = None,
    now: datetime | None = None,
) -> TopologyHints:
    """Build :class:`TopologyHints` from Keycloak realms and identity providers."""
    discovered_at = datetime.now(UTC) if now is None else now
    nodes: dict[tuple[str, str], NodeHint] = {}
    edges: dict[tuple[str, str, str, str, str], EdgeHint] = {}

    def add_node(kind: str, name: str, properties: dict[str, Any] | None = None) -> None:
        nodes.setdefault(
            (kind, name),
            NodeHint(kind=kind, name=name, properties=properties or {}),
        )

    def add_edge(from_kind: str, from_name: str, kind: str, to_kind: str, to_name: str) -> None:
        if (from_kind, from_name) == (to_kind, to_name):
            return
        ekey = (from_kind, from_name, to_kind, to_name, kind)
        edges.setdefault(
            ekey,
            EdgeHint(
                from_kind=from_kind,
                from_name=from_name,
                to_kind=to_kind,
                to_name=to_name,
                kind=kind,
            ),
        )

    target_props: dict[str, Any] = {"vendor": "keycloak", "product": "keycloak"}
    if target_host:
        target_props["host"] = target_host
    add_node("target", target_name, target_props)

    for realm in realms:
        rname = str(realm.get("realm") or realm.get("id") or "").strip()
        if not rname:
            continue
        r_props: dict[str, Any] = {"enabled": bool(realm.get("enabled", True))}
        if isinstance(realm.get("displayName"), str) and realm["displayName"].strip():
            r_props["display_name"] = realm["displayName"].strip()
        if realm.get("sslRequired"):
            r_props["ssl_required"] = str(realm["sslRequired"])
        add_node("realm", rname, r_props)
        add_edge("realm", rname, "belongs-to", "target", target_name)

        for idp in (idps_by_realm or {}).get(rname, ()):
            alias = str(idp.get("alias") or idp.get("internalId") or "").strip()
            if not alias:
                continue
            idp_label = f"{rname}/{alias}"
            idp_props: dict[str, Any] = {
                "alias": alias,
                "realm": rname,
                "enabled": bool(idp.get("enabled", True)),
            }
            if isinstance(idp.get("providerId"), str):
                idp_props["provider_id"] = idp["providerId"]
            add_node("identity-provider", idp_label, idp_props)
            add_edge("realm", rname, "authenticates-via", "identity-provider", idp_label)

    return TopologyHints(
        nodes=tuple(nodes.values()),
        edges=tuple(edges.values()),
        discovered_at=discovered_at,
    )


async def discover_keycloak_topology(
    target_name: str,
    get_list: KeycloakGetList,
    *,
    target_host: str | None = None,
    now: datetime | None = None,
) -> TopologyHints:
    """Query Keycloak realms and federated identity providers (fail-closed)."""
    raw_realms = await get_list("/admin/realms")
    if not isinstance(raw_realms, list):
        raise RuntimeError("Keycloak /admin/realms response was not a list")
    realms = [dict(r) for r in raw_realms if isinstance(r, Mapping)]
    idps_by_realm: dict[str, list[dict[str, Any]]] = {}
    for realm in realms:
        rname = str(realm.get("realm") or "").strip()
        if not rname:
            continue
        raw_idps = await get_list(
            f"/admin/realms/{quote(rname, safe='')}/identity-provider/instances"
        )
        if not isinstance(raw_idps, list):
            raise RuntimeError(f"Keycloak IdP list for realm {rname!r} was not a list")
        idps_by_realm[rname] = [dict(i) for i in raw_idps if isinstance(i, Mapping)]
    return build_keycloak_topology_hints(
        target_name,
        realms,
        idps_by_realm,
        target_host=target_host,
        now=now,
    )
