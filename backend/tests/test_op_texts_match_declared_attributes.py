# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The text of an operation says the same as its declared attributes.

An agent and an approver read the summary, the description, the
guidance and the parameter texts of an operation, and the "when to use"
text of its group. Each operation below declares ``cannot_be_undone``
(and ``vault.kv.patch`` also declares ``deletes``). So its text must not
call it "recoverable" or "reversible", and ``vault.kv.patch`` must not
say it "never deletes".
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

import pytest

from meho_backplane.connectors.linux.ops import LINUX_WHEN_TO_USE_BY_GROUP
from meho_backplane.connectors.linux.ops_write import WRITE_OPS as LINUX_WRITE_OPS
from meho_backplane.connectors.msad.ops import MSAD_WHEN_TO_USE_BY_GROUP
from meho_backplane.connectors.msad.ops_computers import COMPUTER_OPS
from meho_backplane.connectors.msad.ops_groups import GROUP_OPS
from meho_backplane.connectors.msad.ops_users import USER_OPS
from meho_backplane.connectors.mssql.ops import MSSQL_WHEN_TO_USE_BY_GROUP
from meho_backplane.connectors.mssql.ops_backup import BACKUP_OPS
from meho_backplane.connectors.pfsense.ops_user_write import USER_WRITE_OPS
from meho_backplane.connectors.pfsense.ops_write import WRITE_OPS as PFSENSE_WRITE_OPS
from meho_backplane.connectors.topology.ops import _GROUP_WHEN_TO_USE as TOPOLOGY_GROUP_TEXT
from meho_backplane.connectors.topology.ops import _OPERATION_SPECS as TOPOLOGY_SPECS
from meho_backplane.connectors.vault.ops import _KV_OP_SPECS
from meho_backplane.connectors.winsrv.ops import WINSRV_WHEN_TO_USE_BY_GROUP
from meho_backplane.connectors.winsrv.ops_features import FEATURE_OPS
from meho_backplane.connectors.winsrv.ops_services import SERVICE_OPS

_UNDO_WORDS = re.compile(r"\b(?:recoverable|reversible|can be undone)\b", re.IGNORECASE)
_NO_DELETE_WORDS = re.compile(r"\bnever deletes\b", re.IGNORECASE)

_GROUP_TEXTS: dict[str, Mapping[str, str]] = {
    "linux": LINUX_WHEN_TO_USE_BY_GROUP,
    "msad": MSAD_WHEN_TO_USE_BY_GROUP,
    "mssql": MSSQL_WHEN_TO_USE_BY_GROUP,
    "winsrv": WINSRV_WHEN_TO_USE_BY_GROUP,
}


def _field(op: Any, name: str) -> Any:
    return op[name] if isinstance(op, dict) else getattr(op, name)


_OPS: dict[str, Any] = {
    _field(op, "op_id"): op
    for op in (
        *SERVICE_OPS,
        *FEATURE_OPS,
        *LINUX_WRITE_OPS,
        *COMPUTER_OPS,
        *USER_OPS,
        *GROUP_OPS,
        *BACKUP_OPS,
        *USER_WRITE_OPS,
        *PFSENSE_WRITE_OPS,
        *TOPOLOGY_SPECS,
        *_KV_OP_SPECS,
    )
}

_CANNOT_BE_UNDONE = (
    "winsrv.service.stop",
    "winsrv.feature.remove",
    "linux.service.control",
    "msad.computer.unjoin",
    "msad.user.disable",
    "msad.group.remove-member",
    "mssql.backup.database",
    "pfsense.user.disable",
    "pfsense.route.static.add",
    "topology.create_node",
    "topology.annotate",
    "topology.unannotate",
    "topology.bulk_import",
    "topology.delete_node",
    "vault.kv.patch",
)


def _agent_text(op_id: str) -> str:
    """Every text of the operation an agent or an approver reads."""
    op = _OPS[op_id]
    parts = [
        _field(op, "summary"),
        _field(op, "description"),
        json.dumps(_field(op, "llm_instructions"), ensure_ascii=False),
        json.dumps(_field(op, "parameter_schema"), ensure_ascii=False),
    ]
    family = op_id.split(".", 1)[0]
    if family == "topology":
        parts.append(TOPOLOGY_GROUP_TEXT)
    elif family in _GROUP_TEXTS:
        parts.append(_GROUP_TEXTS[family][_field(op, "group_key")])
    return "\n".join(parts)


@pytest.mark.parametrize("op_id", _CANNOT_BE_UNDONE)
def test_a_text_never_calls_an_op_that_cannot_be_undone_recoverable(op_id: str) -> None:
    assert _field(_OPS[op_id], "cannot_be_undone") is True
    found = _UNDO_WORDS.findall(_agent_text(op_id))
    assert not found, f"{op_id} declares cannot_be_undone, but its text says {found}"


def test_vault_kv_patch_text_never_says_it_never_deletes() -> None:
    assert _field(_OPS["vault.kv.patch"], "deletes") is True
    found = _NO_DELETE_WORDS.findall(_agent_text("vault.kv.patch"))
    assert not found, f"vault.kv.patch declares deletes, but its text says {found}"


@pytest.mark.parametrize("op_id", ["winsrv.service.start", "winsrv.service.restart"])
def test_start_and_restart_stay_recoverable(op_id: str) -> None:
    """Only ``stop`` can cut MEHO's way into the host; the other two can be undone."""
    assert _field(_OPS[op_id], "cannot_be_undone") is False
    assert _UNDO_WORDS.search(_agent_text(op_id))
