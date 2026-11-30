# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The level in force of one operation (``policy/level.py``): pure, no database."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.policy.level import LevelInForce, Step, level_in_force


@dataclass(frozen=True)
class _Override:
    tenant_id: uuid.UUID | None
    safety_level: str | None
    requires_approval: bool | None = None


_INSTALL = None
_TENANT = uuid.uuid4()

#: Every fact declared, and every yes-or-no fact declared as no.
_ALL_NO: dict[str, Any] = {
    "effect": "read",
    "changes_rights": False,
    "cannot_be_undone": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
    "deletes": False,
}


def _row(
    level: str = "caution", op_id: str = "lvl.widget.get", **columns: Any
) -> EndpointDescriptor:
    values: dict[str, Any] = {
        "product": "lvl",
        "version": "1.x",
        "impl_id": "lvl",
        "op_id": op_id,
        "source_kind": "typed",
        "safety_level": level,
        "requires_approval": False,
        "parameter_schema": {"type": "object", "properties": {}},
        "tags": [],
    }
    values.update(columns)
    return EndpointDescriptor(**values)


def test_no_override_gives_the_code_level() -> None:
    assert level_in_force(_row("caution")) == LevelInForce("caution", ("code_level",))


def test_an_install_and_a_tenant_raise_the_higher_wins() -> None:
    answer = level_in_force(
        _row("safe"),
        overrides=[_Override(_TENANT, "dangerous"), _Override(_INSTALL, "caution")],
    )
    assert answer.level == "dangerous"
    assert answer.reasons == ("code_level", "raised_by_tenant")

    answer = level_in_force(
        _row("safe"),
        overrides=[_Override(_INSTALL, "dangerous"), _Override(_TENANT, "caution")],
    )
    assert answer == LevelInForce("dangerous", ("code_level", "raised_by_install"))


def test_a_raise_below_the_code_level_changes_nothing() -> None:
    answer = level_in_force(
        _row("dangerous"), overrides=[_Override(_INSTALL, "safe"), _Override(_TENANT, "caution")]
    )
    assert answer == LevelInForce("dangerous", ("code_level",))


def test_an_approval_off_override_changes_nothing() -> None:
    off = _Override(_INSTALL, None, requires_approval=False)
    assert level_in_force(_row("dangerous"), overrides=[off]) == LevelInForce(
        "dangerous", ("code_level",)
    )


def test_a_multi_step_operation_takes_its_highest_step() -> None:
    answer = level_in_force(
        _row("caution", "lvl.flow.run"),
        steps={
            "lvl.widget.delete": Step(_row("dangerous", "lvl.widget.delete")),
            "lvl.widget.get": Step(_row("safe")),
        },
    )
    assert answer == LevelInForce("dangerous", ("code_level", "highest_step:lvl.widget.delete"))


def test_a_step_is_worked_out_with_its_own_overrides() -> None:
    step = Step(_row("caution", "lvl.widget.set"), overrides=[_Override(_TENANT, "dangerous")])
    answer = level_in_force(_row("caution", "lvl.flow.run"), steps={"lvl.widget.set": step})
    assert answer.level == "dangerous"


def test_a_step_of_a_step_counts() -> None:
    disk_list = Step(
        _row("safe", "lvl.disk.list"),
        steps={"lvl.disk.wipe": Step(_row("destructive", "lvl.disk.wipe"))},
    )
    answer = level_in_force(_row("safe", "lvl.flow.run"), steps={"lvl.disk.list": disk_list})
    assert answer == LevelInForce("destructive", ("code_level", "highest_step:lvl.disk.list"))


def test_a_declared_step_with_no_row_is_destructive() -> None:
    answer = level_in_force(_row("caution", "lvl.flow.run"), steps={"lvl.widget.gone": None})
    assert answer == LevelInForce(
        "destructive",
        ("code_level", "highest_step:lvl.widget.gone", "unknown_is_destructive"),
    )


def test_an_unknown_stored_level_is_destructive() -> None:
    assert level_in_force(_row("weird")) == LevelInForce("destructive", ("unknown_is_destructive",))
    raised = level_in_force(_row("safe"), overrides=[_Override(_INSTALL, "weird")])
    assert raised == LevelInForce("destructive", ("code_level", "unknown_is_destructive"))


def test_an_imported_row_with_no_facts_is_destructive() -> None:
    row = _row("safe", source_kind="ingested", changes_rights=None)
    assert level_in_force(row) == LevelInForce("destructive", ("imported_by_table",))


def test_an_imported_row_with_an_empty_changes_rights_is_destructive() -> None:
    row = _row("caution", source_kind="ingested", **{**_ALL_NO, "changes_rights": None})
    assert level_in_force(row) == LevelInForce("destructive", ("imported_by_table",))


def test_an_imported_post_that_declares_a_read_is_safe() -> None:
    row = _row("caution", "lvl.search.post", source_kind="ingested", **_ALL_NO)
    assert level_in_force(row) == LevelInForce("safe", ("imported_by_table",))


def test_an_imported_row_never_reads_its_stored_level() -> None:
    change = {**_ALL_NO, "effect": "change"}
    for stored in ("safe", "destructive"):
        row = _row(stored, source_kind="ingested", **change)
        assert level_in_force(row).level == "caution"
