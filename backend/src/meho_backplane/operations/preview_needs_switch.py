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

#: The ops that got ``requires_approval`` in their code when their level
#: moved up to the rule table (issue #7301); before the move their code had
#: no approval mark. Each entry is one operation of one connector:
#: ``(connector id, operation id)``, the same key as the lists of
#: ``operations/level_exceptions.py``. Another connector, or another version
#: of the same connector, that registers the same operation id is not
#: matched. While the switch is off, their agent preview is the
#: answer of the same rule for a copy of the op with the code's mark from
#: before the move, and every other input as it is (the overrides, the
#: policy): ``EndpointDescriptor.preview_row_before_move``. The call still
#: waits for a person.
LEVEL_MOVE_OPS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("bind9-ssh-9.x", "bind9.config.reload"),
        ("gh-rest-3", "gh.composite.sub_issue_move"),
        ("hyperv-ssh-2022.x", "hyperv.power.stop"),
        ("linux-ssh-1.x", "linux.service.control"),
        ("msad-ssh-2022.x", "msad.computer.unjoin"),
        ("msad-ssh-2022.x", "msad.user.disable"),
        ("mssql-tds-2022.x", "mssql.backup.database"),
        ("pfsense-ssh-2.7", "pfsense.route.static.add"),
        ("topology-graph-1.x", "topology.annotate"),
        ("topology-graph-1.x", "topology.bulk_import"),
        ("topology-graph-1.x", "topology.create_node"),
        ("topology-graph-1.x", "topology.delete_node"),
        ("topology-graph-1.x", "topology.unannotate"),
        ("winsrv-ssh-2022.x", "winsrv.localuser.set"),
        ("winsrv-ssh-2022.x", "winsrv.service.stop"),
        ("winsrv-ssh-2022.x", "winsrv.storage.disk.format"),
    }
)


def register_preview_needs_switch(op_id: str) -> None:
    """Open the agent preview of *op_id* only while ``PREVIEW_TYPED_WRITES`` is on."""
    _OPS.add(op_id)


def preview_needs_switch(op_id: str) -> bool:
    """True when the agent preview of *op_id* needs ``PREVIEW_TYPED_WRITES`` on."""
    return op_id in _OPS
