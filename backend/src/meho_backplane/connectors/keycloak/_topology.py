# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Topology discovery for Keycloak Admin REST (:class:`KeycloakConnector`).

Reads only GET admin endpoints scoped to the target's configured
``managed_realm`` (never ``GET /admin/realms`` across all realms):
* ``GET /admin/realms/{managed_realm}`` -> ``kind="realm"`` node (``belongs-to`` target)
* ``GET /admin/realms/{managed_realm}/identity-provider/instances``
  -> ``kind="identity-provider"`` nodes with ``realm --authenticates-via--> idp`` edges.

Fails closed on any HTTP error (403/404/501/5xx), a redirect, a
non-object/non-array body, or an identity provider with no ``alias`` and no
``internalId``, so a refresh never applies an incomplete list.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from meho_backplane.connectors.keycloak._paths import (
    _ADMIN_REALM_PATH,
    _IDENTITY_PROVIDERS_PATH,
    fill_path,
)
from meho_backplane.connectors.schemas import EdgeHint, NodeHint, TopologyHints

__all__ = [
    "KeycloakGetJson",
    "KeycloakGetList",
    "build_keycloak_topology_hints",
    "discover_keycloak_topology",
]

KeycloakGetJson = Callable[[str], Awaitable[Any]]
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
    managed_realm: str,
    get_json: KeycloakGetJson,
    get_list: KeycloakGetList,
    *,
    target_host: str | None = None,
    now: datetime | None = None,
) -> TopologyHints:
    """Query only the target's configured managed realm and its identity providers."""
    if not isinstance(managed_realm, str) or not managed_realm.strip():
        raise ValueError("Keycloak topology discovery requires a non-empty managed_realm")

    realm_path = fill_path(_ADMIN_REALM_PATH, {"realm": managed_realm})
    raw_realm = await get_json(realm_path)
    if not isinstance(raw_realm, Mapping):
        raise ValueError(
            f"Keycloak {realm_path} response must be a JSON object, got {type(raw_realm).__name__}"
        )
    if raw_realm.get("realm") != managed_realm:
        raise ValueError(f"Keycloak {realm_path} did not return managed realm {managed_realm!r}")

    idp_path = fill_path(_IDENTITY_PROVIDERS_PATH, {"realm": managed_realm})
    raw_idps = await get_list(idp_path)
    if not isinstance(raw_idps, list):
        raise ValueError(
            f"Keycloak {idp_path} response must be a JSON array, got {type(raw_idps).__name__}"
        )
    idps: list[dict[str, Any]] = []
    for item in raw_idps:
        if not isinstance(item, Mapping):
            raise ValueError(
                f"Keycloak {idp_path} returned a non-object identity provider entry: "
                f"{type(item).__name__}"
            )
        if not str(item.get("alias") or item.get("internalId") or "").strip():
            raise ValueError(
                f"Keycloak {idp_path} returned an identity provider with no alias or internalId"
            )
        idps.append(dict(item))

    return build_keycloak_topology_hints(
        target_name,
        [dict(raw_realm)],
        {managed_realm: idps},
        target_host=target_host,
        now=now,
    )
