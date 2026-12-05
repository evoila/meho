# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What each topology graph write does, in plain words, for its approval request.

The handlers are in :mod:`meho_backplane.connectors.topology.ops`. Each
sentence says what the call changes in MEHO's topology graph and whether it
can be undone (:mod:`meho_backplane.operations.effect_sentence`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from meho_backplane.connectors.topology.ops import (
    TOPOLOGY_ANNOTATE_OP_ID,
    TOPOLOGY_BULK_IMPORT_OP_ID,
    TOPOLOGY_CREATE_NODE_OP_ID,
    TOPOLOGY_DELETE_NODE_OP_ID,
    TOPOLOGY_UNANNOTATE_OP_ID,
)
from meho_backplane.operations.effect_sentence import register_effect_sentence

__all__ = ["register_topology_effect_sentences"]

_NO_TARGET: Final = "It changes nothing on any target."
_NO_UNDO: Final = "MEHO cannot always undo this change."


def _link(params: Mapping[str, Any]) -> str:
    return f"{params.get('from_name')} {params.get('kind')} {params.get('to_name')}"


def _annotate(params: Mapping[str, Any]) -> str:
    return (
        f"Adds the link '{_link(params)}' to MEHO's topology graph. Both nodes must "
        f"exist already; if the link exists, nothing changes. {_NO_TARGET} {_NO_UNDO}"
    )


def _bulk_import(params: Mapping[str, Any]) -> str:
    rows = params.get("rows")
    count = len(rows) if isinstance(rows, list) else 0
    return (
        f"Adds {count} links to MEHO's topology graph in one step: all of them, or none "
        f"when one row is wrong. {_NO_TARGET} {_NO_UNDO}"
    )


def _create_node(params: Mapping[str, Any]) -> str:
    return (
        f"Adds the node '{params.get('name')}' of kind {params.get('kind')} to MEHO's "
        "topology graph. If MEHO found that node by itself, the node becomes one that a "
        f"person owns. {_NO_TARGET} {_NO_UNDO}"
    )


def _delete_node(params: Mapping[str, Any]) -> str:
    return (
        f"Deletes the node {params.get('node_id')} from MEHO's topology graph for good. "
        "Only a node that a person added and that has no links can be deleted; a node "
        f"made again later gets a new id. {_NO_TARGET} MEHO cannot undo this change."
    )


def _unannotate(params: Mapping[str, Any]) -> str:
    edge_id = params.get("edge_id")
    which = f"the link {edge_id}" if edge_id else f"the link '{_link(params)}'"
    return (
        f"Deletes {which} from MEHO's topology graph for good. A link that MEHO found by "
        "itself and that this link had replaced counts again. "
        f"{_NO_TARGET} MEHO cannot undo this change."
    )


def register_topology_effect_sentences() -> None:
    """Register the sentence of each topology graph write."""
    register_effect_sentence(TOPOLOGY_ANNOTATE_OP_ID, _annotate)
    register_effect_sentence(TOPOLOGY_BULK_IMPORT_OP_ID, _bulk_import)
    register_effect_sentence(TOPOLOGY_CREATE_NODE_OP_ID, _create_node)
    register_effect_sentence(TOPOLOGY_DELETE_NODE_OP_ID, _delete_node)
    register_effect_sentence(TOPOLOGY_UNANNOTATE_OP_ID, _unannotate)
