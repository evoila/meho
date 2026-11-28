# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The step's record carries every policy fact of its operation and of its call.

:func:`~meho_backplane.operations.run_step_rules.step_facts` builds the
record the step rule reads. These tests list the facts of an operation's
row (the columns of :class:`EndpointDescriptor`) and of one call (the
attributes that are not columns) and check that the record carries each:

* every column is a fact the record takes from the stored row
  (``ROW_FACTS``), the risk level or the approval flag, or is named here as
  no policy fact (an id, a text, a search vector, a time);
* every attribute that is not a column is a fact of the call the record
  takes from the step (``CALL_FACTS``) or one of the code's own values;
* the record holds the value of each fact.

A new column or attribute fails the first two tests until it is sorted in.
Taking one fact out of the lists makes the record lack it, and the tests
fail.

All names and values are made up.
"""

from __future__ import annotations

from typing import Any

import pytest

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations import run_step_rules
from meho_backplane.operations.run_step_rules import CALL_FACTS, ROW_FACTS, step_facts

#: Columns that are no policy fact: who the row is, its texts, its search
#: vector and its bookkeeping. The record keeps the step's identity.
_NO_POLICY_COLUMNS = frozenset(
    {
        "id",
        "tenant_id",
        "product",
        "version",
        "impl_id",
        "op_id",
        "source_kind",
        "handler_ref",
        "summary",
        "description",
        "group_id",
        "response_schema",
        "llm_instructions",
        "is_enabled",
        "needs_reingest",
        "embedding",
        "custom_description",
        "custom_notes",
        "admin_edited_fields",
        "owner_package",
        "created_at",
        "updated_at",
    }
)
#: Columns the record merges: the higher level, and the flag when either row has it.
_MERGED_COLUMNS = frozenset({"safety_level", "requires_approval"})
#: The code's own values, merged the same way.
_CODE_FACTS = frozenset({"code_safety_level", "code_requires_approval", "code_parameter_schema"})

#: A stored value for each fact of :data:`ROW_FACTS`, none of them the default.
_STORED_VALUES: dict[str, Any] = {
    "parameter_schema": {"type": "object", "properties": {"host": {"type": "string"}}},
    "method": "DELETE",
    "path": "/probe/things/{id}",
    "tags": ["destructive"],
    "op_class": "credential_read",
    "hard_to_undo": "deletes",
    "changes_rights": True,
}
#: A value of the call for each fact of :data:`CALL_FACTS`, none of them the default.
_CALL_VALUES: dict[str, Any] = {
    "policy_always_wait": True,
    "credential_call": True,
    "delete_call_reason": "the call deletes old things",
    "policy_category": "probe-category",
    "policy_install_category": "probe-install-category",
    "policy_labels": {"area": "probe"},
    "policy_rule_ref": "probe-rule",
    "parameter_check_schema": {"type": "object", "properties": {"force": {"type": "boolean"}}},
}


def _columns() -> set[str]:
    return {column.name for column in EndpointDescriptor.__table__.columns}


def _call_attributes() -> set[str]:
    """The attributes of :class:`EndpointDescriptor` that are not columns and not methods."""
    columns = _columns()
    return {
        name
        for name, value in vars(EndpointDescriptor).items()
        if not name.startswith("_") and name not in columns and not callable(value)
    }


def _unsorted(row_facts: tuple[str, ...], call_facts: tuple[str, ...]) -> set[str]:
    """The facts of a row or a call that neither the record nor this test names."""
    columns = _columns() - set(row_facts) - _MERGED_COLUMNS - _NO_POLICY_COLUMNS
    attributes = _call_attributes() - set(call_facts) - _CODE_FACTS
    return columns | attributes


def _row(level: str = "caution", *, approval: bool = False) -> EndpointDescriptor:
    return EndpointDescriptor(
        product="probe",
        version="1.x",
        impl_id="probe",
        op_id="probe.things.purge_old",
        source_kind="composite",
        safety_level=level,
        requires_approval=approval,
        parameter_schema={},
        tags=[],
    )


def _step() -> EndpointDescriptor:
    step = _row()
    for name, value in _CALL_VALUES.items():
        setattr(step, name, value)
    step.code_safety_level = "caution"
    step.code_requires_approval = False
    return step


def _stored() -> EndpointDescriptor:
    stored = _row()
    for name, value in _STORED_VALUES.items():
        setattr(stored, name, value)
    return stored


def test_every_fact_of_a_row_and_of_a_call_is_sorted_in() -> None:
    assert _unsorted(ROW_FACTS, CALL_FACTS) == set()
    assert set(ROW_FACTS).isdisjoint(_NO_POLICY_COLUMNS | _MERGED_COLUMNS)
    assert set(_STORED_VALUES) == set(ROW_FACTS)
    assert set(_CALL_VALUES) == set(CALL_FACTS)


@pytest.mark.parametrize("name", [*ROW_FACTS, *CALL_FACTS])
def test_a_fact_taken_out_of_the_lists_is_found(name: str) -> None:
    row_facts = tuple(fact for fact in ROW_FACTS if fact != name)
    call_facts = tuple(fact for fact in CALL_FACTS if fact != name)
    assert _unsorted(row_facts, call_facts) == {name}


def test_the_record_holds_each_fact_of_the_stored_row_and_of_the_call() -> None:
    record = step_facts(_step(), _stored())
    for name, value in _STORED_VALUES.items():
        assert getattr(record, name) == value, name
    for name, value in _CALL_VALUES.items():
        assert getattr(record, name) == value, name
    assert record.code_parameter_schema == _STORED_VALUES["parameter_schema"]


@pytest.mark.parametrize("name", [*ROW_FACTS, *CALL_FACTS])
def test_the_record_lacks_a_fact_taken_out_of_the_lists(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(run_step_rules, "ROW_FACTS", tuple(f for f in ROW_FACTS if f != name))
    monkeypatch.setattr(run_step_rules, "CALL_FACTS", tuple(f for f in CALL_FACTS if f != name))
    record = run_step_rules.step_facts(_step(), _stored())
    expected = _STORED_VALUES.get(name, _CALL_VALUES.get(name))
    assert getattr(record, name) != expected


@pytest.mark.parametrize(
    ("declared", "stored", "level"),
    [
        ("caution", "destructive", "destructive"),
        ("dangerous", "safe", "dangerous"),
        ("not-a-level", "safe", "destructive"),
    ],
)
def test_the_record_has_the_higher_level_and_an_unknown_level_is_destructive(
    declared: str, stored: str, level: str
) -> None:
    step = _row(declared)
    record = step_facts(step, _row(stored))
    assert record.safety_level == level
    assert record.code_safety_level == level


@pytest.mark.parametrize(("declared", "stored"), [(True, False), (False, True), (False, False)])
def test_the_record_asks_for_approval_when_either_row_does(declared: bool, stored: bool) -> None:
    record = step_facts(_row(approval=declared), _row(approval=stored))
    assert record.requires_approval is (declared or stored)
    assert record.code_requires_approval is (declared or stored)


def test_the_record_keeps_the_code_flag_of_the_step_apart_from_its_raised_flag() -> None:
    """An override made the step wait; the code's own flag stays off on the record."""
    step = _row(approval=True)
    step.code_requires_approval = False
    record = step_facts(step, _row())
    assert record.requires_approval is True
    assert record.code_requires_approval is False
