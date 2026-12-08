# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Topology discovery for Proxmox VE (:class:`ProxmoxConnector`).

Single GET round-trip (``GET /api2/json/cluster/resources``) returns every
Proxmox node, QEMU VM, LXC container, and storage pool in one call:

* ``type == "node"`` -> ``kind="host"`` (``belongs-to`` target)
* ``type == "qemu"`` / ``"lxc"`` -> ``kind="vm"`` (``runs-on`` node; skips templates)
* ``type == "storage"`` -> ``kind="datastore"`` (node ``mounts`` datastore,
  datastore ``belongs-to`` target)
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from meho_backplane.connectors.schemas import (
    EdgeHint,
    IdentityHint,
    NodeHint,
    TopologyHints,
)

__all__ = [
    "ProxmoxGetJson",
    "build_proxmox_topology_hints",
    "discover_proxmox_topology",
]

ProxmoxGetJson = Callable[[str], Awaitable[dict[str, Any]]]


def _gb(raw_bytes: Any) -> float | None:
    if isinstance(raw_bytes, (int, float)) and raw_bytes >= 0:
        return round(float(raw_bytes) / (1024**3), 2)
    return None


def _datastore_node_name(item: Mapping[str, Any], storage_name: str, host_name: str) -> str:
    """Return the datastore node key, scoping local storage to its host."""
    if item.get("shared") not in (1, True) and host_name:
        return f"{host_name}:{storage_name}"
    return storage_name


def build_proxmox_topology_hints(
    target_name: str,
    resources: list[dict[str, Any]],
    *,
    target_host: str | None = None,
    now: datetime | None = None,
) -> TopologyHints:
    """Build :class:`TopologyHints` from Proxmox ``/cluster/resources`` rows."""
    discovered_at = datetime.now(UTC) if now is None else now
    nodes: dict[tuple[str, str], NodeHint] = {}
    edges: dict[tuple[str, str, str, str, str], EdgeHint] = {}

    def add_node(
        kind: str,
        name: str,
        properties: dict[str, Any] | None = None,
        identities: tuple[IdentityHint, ...] = (),
    ) -> None:
        nodes.setdefault(
            (kind, name),
            NodeHint(kind=kind, name=name, properties=properties or {}, identities=identities),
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

    target_props: dict[str, Any] = {"vendor": "proxmox", "product": "proxmox"}
    if target_host:
        target_props["host"] = target_host
    add_node("target", target_name, target_props)

    # First pass: nodes (hosts) and storage (datastores)
    for item in resources:
        if not isinstance(item, Mapping):
            continue
        rtype = str(item.get("type") or "").lower()
        if rtype == "node":
            node_name = str(item.get("node") or item.get("name") or "").strip()
            if not node_name:
                continue
            props: dict[str, Any] = {"proxmox_type": "node"}
            if isinstance(item.get("status"), str):
                props["status"] = item["status"]
            if isinstance(item.get("maxcpu"), int):
                props["cpu_cores"] = item["maxcpu"]
            mem_gb = _gb(item.get("maxmem"))
            if mem_gb is not None:
                props["memory_gb"] = mem_gb
            idents = (
                (IdentityHint(key_type="fqdn", key_value=node_name),) if "." in node_name else ()
            )
            add_node("host", node_name, props, idents)
            add_edge("host", node_name, "belongs-to", "target", target_name)

        elif rtype == "storage":
            storage_name = str(item.get("storage") or item.get("name") or "").strip()
            if not storage_name:
                continue
            host_name = str(item.get("node") or "").strip()
            ds_name = _datastore_node_name(item, storage_name, host_name)
            ds_props: dict[str, Any] = {
                "proxmox_type": "storage",
                "storage": storage_name,
            }
            if isinstance(item.get("plugintype"), str):
                ds_props["datastore_type"] = item["plugintype"]
            if isinstance(item.get("status"), str):
                ds_props["status"] = item["status"]
            cap_gb = _gb(item.get("maxdisk"))
            used_gb = _gb(item.get("disk"))
            if cap_gb is not None:
                ds_props["capacity_gb"] = cap_gb
            if cap_gb and used_gb is not None and cap_gb > 0:
                ds_props["free_gb"] = round(max(cap_gb - used_gb, 0.0), 2)
                ds_props["used_pct"] = round((used_gb / cap_gb) * 100.0, 1)
            if item.get("shared") is not None:
                ds_props["shared"] = bool(item["shared"])
            add_node("datastore", ds_name, ds_props)
            add_edge("datastore", ds_name, "belongs-to", "target", target_name)
            if host_name and ("host", host_name) in nodes:
                add_edge("host", host_name, "mounts", "datastore", ds_name)

    # Second pass: QEMU VMs & LXC containers (and link storage->host if host came later)
    for item in resources:
        if not isinstance(item, Mapping):
            continue
        rtype = str(item.get("type") or "").lower()
        if rtype == "storage":
            storage_name = str(item.get("storage") or item.get("name") or "").strip()
            host_name = str(item.get("node") or "").strip()
            if storage_name and host_name and ("host", host_name) in nodes:
                ds_name = _datastore_node_name(item, storage_name, host_name)
                add_edge("host", host_name, "mounts", "datastore", ds_name)
            continue

        if rtype not in ("qemu", "lxc"):
            continue
        if item.get("template") in (1, True):
            continue
        vmid = item.get("vmid")
        raw_name = str(item.get("name") or "").strip()
        label = (
            f"{raw_name} ({vmid})"
            if raw_name and vmid is not None
            else (raw_name or f"{rtype}-{vmid}")
        )
        vm_props: dict[str, Any] = {"proxmox_type": rtype}
        if vmid is not None:
            vm_props["vmid"] = vmid
        if isinstance(item.get("status"), str):
            vm_props["power_state"] = item["status"]
        if isinstance(item.get("maxcpu"), int):
            vm_props["cpu_count"] = item["maxcpu"]
        if isinstance(item.get("maxmem"), (int, float)) and item["maxmem"] > 0:
            vm_props["memory_mb"] = int(item["maxmem"] // (1024 * 1024))
        if isinstance(item.get("tags"), str) and item["tags"].strip():
            vm_props["tags"] = [t.strip() for t in item["tags"].split(";") if t.strip()]
        if isinstance(item.get("pool"), str) and item["pool"].strip():
            vm_props["pool"] = item["pool"].strip()
        vm_idents = (IdentityHint(key_type="fqdn", key_value=raw_name),) if "." in raw_name else ()
        add_node("vm", label, vm_props, vm_idents)
        host_name = str(item.get("node") or "").strip()
        if host_name and ("host", host_name) in nodes:
            add_edge("vm", label, "runs-on", "host", host_name)
        else:
            add_edge("vm", label, "belongs-to", "target", target_name)

    return TopologyHints(
        nodes=tuple(nodes.values()),
        edges=tuple(edges.values()),
        discovered_at=discovered_at,
    )


#: Per resource type, the fields of which at least one must name the resource.
_IDENTITY_FIELDS: dict[str, tuple[str, ...]] = {
    "node": ("node", "name"),
    "storage": ("storage", "name"),
    "qemu": ("name", "vmid"),
    "lxc": ("name", "vmid"),
}


def _check_identity_fields(resource: Mapping[str, Any]) -> None:
    """Fail the refresh when a resource has no type, or no field that names it.

    Such an entry would drop out of the snapshot, and the refresh would
    then mark the hosts and VMs MEHO knows as removed.
    """
    raw_type = resource.get("type")
    # The type is used as sent: an empty value or one with spaces (" qemu ") is invalid.
    if not isinstance(raw_type, str) or not raw_type or any(ch.isspace() for ch in raw_type):
        raise RuntimeError(
            "Proxmox /api2/json/cluster/resources listed an entry without a valid type"
        )
    rtype = raw_type.lower()
    fields = _IDENTITY_FIELDS.get(rtype)
    if fields is None:
        return
    if any(str(resource.get(field) or "").strip() for field in fields):
        return
    raise RuntimeError(
        f"Proxmox /api2/json/cluster/resources listed a {rtype!r} entry without "
        f"any of {', '.join(fields)}"
    )


async def discover_proxmox_topology(
    target_name: str,
    get_json: ProxmoxGetJson,
    *,
    target_host: str | None = None,
    now: datetime | None = None,
) -> TopologyHints:
    """Read ``/api2/json/cluster/resources`` and build :class:`TopologyHints`."""
    payload = await get_json("/api2/json/cluster/resources")
    raw = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(raw, list):
        raise RuntimeError("Proxmox /api2/json/cluster/resources response did not carry a list")
    if not all(isinstance(r, Mapping) for r in raw):
        raise RuntimeError(
            "Proxmox /api2/json/cluster/resources listed an entry that is not an object"
        )
    resources = [dict(r) for r in raw]
    for resource in resources:
        _check_identity_fields(resource)
    return build_proxmox_topology_hints(
        target_name,
        resources,
        target_host=target_host,
        now=now,
    )
