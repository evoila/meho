# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What each topology graph write does, in plain words, for its approval request.

The handlers are in :mod:`meho_backplane.connectors.topology.ops`. Each
text says what the call changes in MEHO's topology graph and what MEHO
checks first (:mod:`meho_backplane.operations.effect_sentence`).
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

_IN_MEHO: Final = "It sends nothing to any target. MEHO cannot undo this change."


def _link(params: Mapping[str, Any]) -> str:
    return f"{params.get('from_name')} {params.get('kind')} {params.get('to_name')}"


def _annotate(params: Mapping[str, Any]) -> str:
    return (
        f"Adds the link '{_link(params)}' to MEHO's topology graph. MEHO refuses the call "
        "when one of the two nodes is not there. When the link is there, MEHO replaces its "
        "note and its evidence link with the ones of this call, and a link that MEHO found "
        f"by itself becomes one that a person owns. {_IN_MEHO}"
    )


def _bulk_import(params: Mapping[str, Any]) -> str:
    rows = params.get("rows")
    count = len(rows) if isinstance(rows, list) else 0
    return (
        f"Sends {count} rows to MEHO's topology graph in one step. Each row adds a link, or "
        "changes the link that is there, as topology.annotate does. When one row is wrong, "
        f"MEHO changes nothing. {_IN_MEHO}"
    )


def _create_node(params: Mapping[str, Any]) -> str:
    return (
        f"Adds the node '{params.get('name')}' of kind {params.get('kind')} to MEHO's "
        "topology graph. When that node is there, MEHO writes the note and the evidence "
        "link of this call onto it, and a node that MEHO found by itself becomes one that "
        f"a person owns. {_IN_MEHO}"
    )


def _delete_node(params: Mapping[str, Any]) -> str:
    return (
        f"Deletes the node {params.get('node_id')} from MEHO's topology graph. MEHO refuses "
        "the delete when MEHO found the node by itself, when the node belongs to a target, "
        "or when a live link still uses it. The stale links of the node and their notes are "
        f"deleted with it. {_IN_MEHO}"
    )


def _unannotate(params: Mapping[str, Any]) -> str:
    edge_id = params.get("edge_id")
    which = f"the link {edge_id}" if edge_id else f"the link '{_link(params)}'"
    return (
        f"Deletes {which} from MEHO's topology graph. MEHO refuses a link that MEHO found "
        "by itself. A link that MEHO found by itself and that this link had replaced is "
        f"shown again. {_IN_MEHO}"
    )


def register_topology_effect_sentences() -> None:
    """Register the sentence of each topology graph write."""
    register_effect_sentence(TOPOLOGY_ANNOTATE_OP_ID, _annotate)
    register_effect_sentence(TOPOLOGY_BULK_IMPORT_OP_ID, _bulk_import)
    register_effect_sentence(TOPOLOGY_CREATE_NODE_OP_ID, _create_node)
    register_effect_sentence(TOPOLOGY_DELETE_NODE_OP_ID, _delete_node)
    register_effect_sentence(TOPOLOGY_UNANNOTATE_OP_ID, _unannotate)
