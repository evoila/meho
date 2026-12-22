# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Declarative topology projection rules for :class:`Rke2SshConnector`.

Passively harvests RKE2 cluster nodes and installed RKE2 systemd services from
safe read-only SSH operations:

* ``rke2.about`` -> ``node`` representing the target node with RKE2 release
  and OS version (``belongs-to`` target).
* ``rke2.node.service.status`` -> ``service`` nodes for installed
  ``rke2-server`` / ``rke2-agent`` units (skipping ``load_state: not-found``
  phantom units) linked via ``runs-on`` to the ``node`` and ``belongs-to``
  the target.

Note: ``rke2.node.config.get`` is classified as ``dangerous`` /
``credential="read"`` because free-text config files may contain inline
secrets, so it is intentionally excluded from passive topology harvesting.
"""

from __future__ import annotations

from meho_backplane.topology.declarative import (
    DeclarativeProjectionRule,
    EdgeProjectionSpec,
    NodeProjectionSpec,
    register_declarative_rules,
)

__all__ = ["TOPOLOGY_RULES", "register_topology_rules"]

TOPOLOGY_RULES: tuple[DeclarativeProjectionRule, ...] = (
    DeclarativeProjectionRule(
        product="rke2",
        op_id_prefix="rke2.about",
        items_path="",
        node=NodeProjectionSpec(
            kind="node",
            name_template="{$target}",
            properties={
                "vendor": "vendor",
                "product": "product",
                "version": "version",
                "node_os": "node_os",
            },
            edges=(EdgeProjectionSpec(kind="belongs-to", to_target_root=True),),
        ),
    ),
    DeclarativeProjectionRule(
        product="rke2",
        op_id_prefix="rke2.node.service.status",
        items_path="units",
        node=NodeProjectionSpec(
            kind="service",
            name_template="{$target}/{unit}",
            exclude_values={"load_state": ("not-found",)},
            properties={
                "unit": "unit",
                "load_state": "load_state",
                "active_state": "active_state",
                "sub_state": "sub_state",
                "restart_count": "restart_count",
            },
            edges=(
                EdgeProjectionSpec(
                    kind="runs-on",
                    to_kind="node",
                    to_name_template="{$target}",
                    emit_stub_peer=True,
                ),
                EdgeProjectionSpec(kind="belongs-to", to_target_root=True),
            ),
        ),
    ),
)


def register_topology_rules() -> int:
    """Register all declarative RKE2 topology projection rules."""
    return register_declarative_rules(TOPOLOGY_RULES)


register_topology_rules()
