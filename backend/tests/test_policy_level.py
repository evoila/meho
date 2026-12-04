# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The level in force of one operation (``policy/level.py``): pure, no database."""

from __future__ import annotations

import inspect
import json
import uuid
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.policy.level import LevelInForce, Step, level_in_force
from meho_backplane.policy.meho_itself import MEHO_OWN_CONNECTORS

_TABLE = Path(__file__).parent / "snapshots" / "approval_table.json"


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
    assert level_in_force(_row("caution"), high_risk=False) == LevelInForce(
        "caution", ("code_level",)
    )


def test_an_install_and_a_tenant_raise_the_higher_wins() -> None:
    answer = level_in_force(
        _row("safe"),
        high_risk=False,
        overrides=[_Override(_TENANT, "dangerous"), _Override(_INSTALL, "caution")],
    )
    assert answer.level == "dangerous"
    assert answer.reasons == ("code_level", "raised_by_tenant")

    answer = level_in_force(
        _row("safe"),
        high_risk=False,
        overrides=[_Override(_INSTALL, "dangerous"), _Override(_TENANT, "caution")],
    )
    assert answer == LevelInForce("dangerous", ("code_level", "raised_by_install"))


def test_a_raise_below_the_code_level_changes_nothing() -> None:
    answer = level_in_force(
        _row("dangerous"),
        high_risk=False,
        overrides=[_Override(_INSTALL, "safe"), _Override(_TENANT, "caution")],
    )
    assert answer == LevelInForce("dangerous", ("code_level",))


def test_an_approval_off_override_changes_nothing() -> None:
    off = _Override(_INSTALL, None, requires_approval=False)
    assert level_in_force(_row("dangerous"), high_risk=False, overrides=[off]) == LevelInForce(
        "dangerous", ("code_level",)
    )


def test_a_multi_step_operation_takes_its_highest_step() -> None:
    answer = level_in_force(
        _row("caution", "lvl.flow.run"),
        high_risk=False,
        steps={
            "lvl.widget.delete": Step(_row("dangerous", "lvl.widget.delete")),
            "lvl.widget.get": Step(_row("safe")),
        },
    )
    assert answer == LevelInForce("dangerous", ("code_level", "highest_step:lvl.widget.delete"))


def test_a_step_is_worked_out_with_its_own_overrides() -> None:
    step = Step(_row("caution", "lvl.widget.set"), overrides=[_Override(_TENANT, "dangerous")])
    answer = level_in_force(
        _row("caution", "lvl.flow.run"), high_risk=False, steps={"lvl.widget.set": step}
    )
    assert answer.level == "dangerous"


def test_a_step_of_a_step_counts() -> None:
    disk_list = Step(
        _row("safe", "lvl.disk.list"),
        steps={"lvl.disk.wipe": Step(_row("destructive", "lvl.disk.wipe"))},
    )
    answer = level_in_force(
        _row("safe", "lvl.flow.run"), high_risk=False, steps={"lvl.disk.list": disk_list}
    )
    assert answer == LevelInForce("destructive", ("code_level", "highest_step:lvl.disk.list"))


def test_a_declared_step_with_no_row_is_destructive() -> None:
    answer = level_in_force(
        _row("caution", "lvl.flow.run"), high_risk=False, steps={"lvl.widget.gone": None}
    )
    assert answer == LevelInForce(
        "destructive",
        ("code_level", "highest_step:lvl.widget.gone", "unknown_is_destructive"),
    )


def test_an_unknown_stored_level_is_destructive() -> None:
    assert level_in_force(_row("weird"), high_risk=False) == LevelInForce(
        "destructive", ("unknown_is_destructive",)
    )
    raised = level_in_force(_row("safe"), high_risk=False, overrides=[_Override(_INSTALL, "weird")])
    assert raised == LevelInForce("destructive", ("code_level", "unknown_is_destructive"))


def test_an_imported_row_with_no_facts_is_destructive() -> None:
    row = _row("safe", source_kind="ingested", changes_rights=None)
    assert level_in_force(row, high_risk=False) == LevelInForce(
        "destructive", ("imported_by_table",)
    )


def test_an_imported_row_with_an_empty_changes_rights_is_destructive() -> None:
    row = _row("caution", source_kind="ingested", **{**_ALL_NO, "changes_rights": None})
    assert level_in_force(row, high_risk=False) == LevelInForce(
        "destructive", ("imported_by_table",)
    )


def test_an_imported_post_that_declares_a_read_is_safe() -> None:
    row = _row("caution", "lvl.search.post", source_kind="ingested", **_ALL_NO)
    assert level_in_force(row, high_risk=False) == LevelInForce("safe", ("imported_by_table",))


def test_an_imported_row_never_reads_its_stored_level() -> None:
    change = {**_ALL_NO, "effect": "change"}
    for stored in ("safe", "destructive"):
        row = _row(stored, source_kind="ingested", **change)
        assert level_in_force(row, high_risk=False).level == "caution"


@cache
def _table() -> tuple[dict[str, Any], ...]:
    return tuple(json.loads(_TABLE.read_text(encoding="utf-8")))


def _built_in(table_row: dict[str, Any]) -> EndpointDescriptor:
    """A row with the declared facts of one built-in operation of the approval table."""
    impl_id, version = table_row["connector_id"].rsplit("-", 1)
    return _row(
        table_row["risk_level"],
        table_row["op_id"],
        product=impl_id.split("-")[0],
        version=version,
        impl_id=impl_id,
        op_class=table_row["class"],
        changes_rights=table_row["changes_rights"],
    )


def _op(op_id: str) -> EndpointDescriptor:
    (table_row,) = [r for r in _table() if r["op_id"] == op_id]
    return _built_in(table_row)


def test_high_risk_has_no_default_and_is_keyword_only() -> None:
    parameter = inspect.signature(level_in_force).parameters["high_risk"]
    assert parameter.default is inspect.Parameter.empty
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


def test_a_change_of_rights_on_a_high_risk_target_is_destructive() -> None:
    row = _op("keycloak.group.member.add")
    assert level_in_force(row, high_risk=True) == LevelInForce(
        "destructive", ("code_level", "high_risk_target")
    )
    assert level_in_force(row, high_risk=False) == LevelInForce("dangerous", ("code_level",))


def test_a_credential_write_on_a_high_risk_target_is_destructive() -> None:
    put = _op("vault.kv.put")
    assert level_in_force(put, high_risk=True) == LevelInForce(
        "destructive", ("code_level", "high_risk_target")
    )
    assert level_in_force(put, high_risk=False).level == "dangerous"


def test_a_credential_mint_on_a_high_risk_target_is_destructive() -> None:
    generate = _op("vault.kv.generate")
    assert generate.changes_rights is False
    assert level_in_force(generate, high_risk=True).level == "destructive"


def test_a_read_and_a_credential_read_or_use_keep_their_level_on_a_high_risk_target() -> None:
    assert level_in_force(_op("vault.kv.list"), high_risk=True) == LevelInForce(
        "safe", ("code_level",)
    )
    read = _row("dangerous", "vault.kv.read", op_class="credential_read", changes_rights=False)
    assert level_in_force(read, high_risk=True) == LevelInForce("dangerous", ("code_level",))
    use = _row("caution", "lvl.token.use", op_class="credential_use", changes_rights=False)
    assert level_in_force(use, high_risk=True) == LevelInForce("caution", ("code_level",))


def test_a_power_off_keeps_its_level_on_a_high_risk_target() -> None:
    power_off = _row("dangerous", "lvl.vm.power_off", changes_rights=False, interrupts_service=True)
    assert level_in_force(power_off, high_risk=True) == LevelInForce("dangerous", ("code_level",))


def test_changes_rights_not_declared_counts_as_yes_on_a_high_risk_target() -> None:
    row = _row("caution", "lvl.widget.set", changes_rights=None)
    assert level_in_force(row, high_risk=True) == LevelInForce(
        "destructive", ("code_level", "high_risk_target")
    )
    assert level_in_force(row, high_risk=False).level == "caution"


def test_a_change_of_rights_inside_meho_is_destructive_without_a_target() -> None:
    assert level_in_force(_op("policy.apply"), high_risk=False) == LevelInForce(
        "destructive", ("code_level", "inside_meho")
    )
    assert level_in_force(_op("policy.apply"), high_risk=True) == LevelInForce(
        "destructive", ("code_level", "inside_meho")
    )
    assert level_in_force(_op("topology.annotate"), high_risk=False) == LevelInForce(
        "dangerous", ("code_level",)
    )


def test_the_raise_never_lowers_and_names_no_rule_when_it_changes_nothing() -> None:
    row = _row("destructive", "lvl.realm.delete", changes_rights=True)
    assert level_in_force(row, high_risk=True) == LevelInForce("destructive", ("code_level",))


def test_a_step_is_worked_out_with_the_same_high_risk() -> None:
    flow = _row("caution", "lvl.flow.run", changes_rights=False)
    steps = {"keycloak.user.reset_password": Step(_op("keycloak.user.reset_password"))}
    assert level_in_force(flow, high_risk=True, steps=steps) == LevelInForce(
        "destructive", ("code_level", "highest_step:keycloak.user.reset_password")
    )
    assert level_in_force(flow, high_risk=False, steps=steps).level == "dangerous"


def test_a_step_on_a_meho_connector_counts_as_inside_meho() -> None:
    flow = _row("caution", "lvl.flow.run", changes_rights=False)
    steps = {"secret.move": Step(_op("secret.move"))}
    assert level_in_force(flow, high_risk=False, steps=steps) == LevelInForce(
        "destructive", ("code_level", "highest_step:secret.move")
    )


def _raised(table_row: dict[str, Any]) -> bool:
    return table_row["changes_rights"] is True or table_row["credential"] in ("write", "mint")


@pytest.mark.parametrize("high_risk", [False, True])
def test_on_the_built_in_operations_only_rights_and_credential_writes_move(
    high_risk: bool,
) -> None:
    moved = set()
    for table_row in _table():
        answer = level_in_force(_built_in(table_row), high_risk=high_risk)
        reaches = high_risk or table_row["connector_id"] in MEHO_OWN_CONNECTORS
        if reaches and _raised(table_row):
            assert answer.level == "destructive", table_row["op_id"]
        else:
            assert answer == LevelInForce(table_row["risk_level"], ("code_level",)), table_row
        if answer.level != table_row["risk_level"]:
            moved.add(table_row["op_id"])
    if not high_risk:
        assert moved == {
            "policy.apply",
            "policy.classify",
            "secret.handoff.export",
            "secret.handoff.import",
            "secret.move",
            "targets.remove",
            "targets.update",
            "tools.sign_out",
        }
