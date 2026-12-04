# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Seven bind9 and mssql operations declare the facts their handlers show.

A call that can make a DNS name stop answering interrupts a service. A call
that replaces a whole stored item (a backup file, a database) deletes. The
risk level and the approval need of the seven operations stay as they were.
"""

from __future__ import annotations

import pytest

from meho_backplane.connectors.bind9.ops_config import CONFIG_OPS
from meho_backplane.connectors.bind9.ops_record import RECORD_OPS
from meho_backplane.connectors.mssql.ops_backup import BACKUP_OPS

_OPS = {op.op_id: op for op in (*CONFIG_OPS, *RECORD_OPS, *BACKUP_OPS)}


@pytest.mark.parametrize(
    ("op_id", "fact"),
    [
        ("bind9.config.apply_file", "interrupts_service"),
        ("bind9.config.apply_views", "interrupts_service"),
        ("bind9.config.reload", "interrupts_service"),
        ("bind9.record.delete", "interrupts_service"),
        ("bind9.record.remove", "interrupts_service"),
        ("mssql.backup.database", "deletes"),
        ("mssql.backup.restore", "deletes"),
        ("mssql.backup.restore", "interrupts_service"),
    ],
)
def test_the_operation_declares_the_fact_as_yes(op_id: str, fact: str) -> None:
    assert getattr(_OPS[op_id], fact) is True


@pytest.mark.parametrize(
    ("op_id", "level", "needs_approval"),
    [
        ("bind9.config.apply_file", "dangerous", True),
        ("bind9.config.apply_views", "dangerous", True),
        ("bind9.config.reload", "dangerous", True),
        ("bind9.record.delete", "destructive", True),
        ("bind9.record.remove", "destructive", True),
        ("mssql.backup.database", "dangerous", True),
        ("mssql.backup.restore", "dangerous", True),
    ],
)
def test_the_risk_level_and_approval_mark(op_id: str, level: str, needs_approval: bool) -> None:
    op = _OPS[op_id]
    assert op.safety_level == level
    assert op.requires_approval is needs_approval


def test_bind9_record_add_still_does_not_interrupt_a_service() -> None:
    assert _OPS["bind9.record.add"].interrupts_service is False
