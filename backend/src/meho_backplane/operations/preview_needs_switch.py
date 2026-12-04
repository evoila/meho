# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Ops whose agent preview opens only while ``PREVIEW_TYPED_WRITES`` is on.

A typed op that carries ``requires_approval`` gets the agent's synthetic
preview (``preview_operation``) also while the switch is off
(:func:`~meho_backplane.operations._request_preview._is_previewable`). An op
listed here gets it only while the switch is on, the same as a typed write
that needs no approval. The approval itself does not change: the call still
waits for a person.
"""

from __future__ import annotations

from typing import Final

__all__ = ["LEVEL_MOVE_OPS", "preview_needs_switch", "register_preview_needs_switch"]

_OPS: set[str] = set()

#: The ops that got ``requires_approval`` when their level moved up to the
#: rule table (issue #7301). While the switch is off, their agent preview
#: stays ``unavailable``, as it was before the move. The call still waits
#: for a person.
LEVEL_MOVE_OPS: Final[frozenset[str]] = frozenset(
    {
        "bind9.config.reload",
        "bind9.record.add",
        "gh.composite.sub_issue_move",
        "hyperv.power.stop",
        "linux.service.control",
        "msad.computer.unjoin",
        "msad.user.disable",
        "mssql.backup.database",
        "pfsense.route.static.add",
        "proxmox.api.get",
        "topology.annotate",
        "topology.bulk_import",
        "topology.create_node",
        "topology.delete_node",
        "topology.unannotate",
        "winsrv.localuser.set",
        "winsrv.service.stop",
        "winsrv.storage.disk.format",
    }
)


def register_preview_needs_switch(op_id: str) -> None:
    """Open the agent preview of *op_id* only while ``PREVIEW_TYPED_WRITES`` is on."""
    _OPS.add(op_id)


def preview_needs_switch(op_id: str) -> bool:
    """True when the agent preview of *op_id* needs ``PREVIEW_TYPED_WRITES`` on."""
    return op_id in _OPS or op_id in LEVEL_MOVE_OPS
