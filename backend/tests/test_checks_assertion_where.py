# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the ``where`` row filter of a check's rule.

A rule can count only the rows whose field has (or has not) a given value,
for example the hosts whose ``connection_state`` is not ``CONNECTED``. The
result then names the matching rows in its ``sample``. Rules without
``where`` keep their old results; ``test_checks_assertions.py`` covers them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from meho_backplane.checks import AssertionOutcome, AssertionSpec, evaluate_assertion
from meho_backplane.checks.dashboard_file import _file_sensor
from meho_backplane.checks.evaluate import _EVIDENCE_SAMPLE_LIMIT
from meho_backplane.checks.sensor_edit import SensorUpdate, _apply, _changed_fields, _merge
from meho_backplane.db.models import Sensor

NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)

#: "Every host is connected": count the hosts that are not connected.
_NOT_CONNECTED: dict[str, Any] = {
    "path": "$[*]",
    "aggregate": "count",
    "where": {"field": "connection_state", "op": "ne", "value": "CONNECTED"},
}
_ANY_IS_CRITICAL: dict[str, Any] = {"type": "threshold", "op": "gt", "critical": 0}


def _host(name: str, state: str) -> dict[str, Any]:
    return {"host": f"host-{name}", "name": name, "connection_state": state}


def _eval(select: dict[str, Any], compare: dict[str, Any], payload: object) -> AssertionOutcome:
    spec = AssertionSpec.model_validate({"select": select, "compare": compare})
    return evaluate_assertion(spec, payload, now=NOW)


def test_one_host_not_connected_counts_one_and_is_critical() -> None:
    hosts = [_host("esx-a", "CONNECTED"), _host("esx-b", "NOT_RESPONDING")]
    out = _eval(_NOT_CONNECTED, _ANY_IS_CRITICAL, hosts)
    assert out.state == "critical"
    assert out.value == 1
    assert out.evidence["observed"] == 1
    assert out.evidence["rows_checked"] == 2
    assert out.evidence["where"] == _NOT_CONNECTED["where"]


def test_all_hosts_connected_counts_zero_and_is_ok() -> None:
    hosts = [_host("esx-a", "CONNECTED"), _host("esx-b", "CONNECTED")]
    out = _eval(_NOT_CONNECTED, _ANY_IS_CRITICAL, hosts)
    assert out.state == "ok"
    assert out.value == 0
    assert "sample" not in out.evidence


def test_degraded_band_applies_to_the_filtered_count() -> None:
    compare = {"type": "threshold", "op": "gt", "degraded": 0, "critical": 1}
    hosts = [_host("a", "CONNECTED"), _host("b", "DISCONNECTED")]
    assert _eval(_NOT_CONNECTED, compare, hosts).state == "degraded"
    hosts.append(_host("c", "NOT_RESPONDING"))
    assert _eval(_NOT_CONNECTED, compare, hosts).state == "critical"


def test_result_names_only_the_matching_rows() -> None:
    bad = _host("esx-b", "NOT_RESPONDING")
    hosts = [_host("esx-a", "CONNECTED"), bad, _host("esx-c", "CONNECTED")]
    out = _eval(_NOT_CONNECTED, _ANY_IS_CRITICAL, hosts)
    assert out.evidence["sample"] == [bad]
    assert "sample_truncated" not in out.evidence


def test_matching_rows_in_the_result_are_bounded() -> None:
    hosts = [_host(f"esx-{i}", "NOT_RESPONDING") for i in range(_EVIDENCE_SAMPLE_LIMIT + 1)]
    out = _eval(_NOT_CONNECTED, _ANY_IS_CRITICAL, hosts)
    assert out.value == _EVIDENCE_SAMPLE_LIMIT + 1
    assert out.evidence["sample"] == hosts[:_EVIDENCE_SAMPLE_LIMIT]
    assert out.evidence["sample_truncated"] is True


def test_eq_keeps_the_rows_with_the_value() -> None:
    select = {
        "path": "$.hosts",
        "aggregate": "count",
        "where": {"field": "connection_state", "op": "eq", "value": "CONNECTED"},
    }
    compare = {"type": "threshold", "op": "lt", "critical": 2}
    hosts = [_host("a", "CONNECTED"), _host("b", "NOT_RESPONDING")]
    out = _eval(select, compare, {"hosts": hosts})
    assert out.value == 1
    assert out.state == "critical"


def test_a_row_without_the_field_counts_as_null() -> None:
    hosts = [_host("a", "CONNECTED"), {"host": "host-b", "name": "b"}]
    out = _eval(_NOT_CONNECTED, _ANY_IS_CRITICAL, hosts)
    assert out.value == 1
    assert out.evidence["sample"] == [{"host": "host-b", "name": "b"}]


def test_value_match_keeps_bool_and_int_apart() -> None:
    select = {
        "path": "$.xs",
        "aggregate": "count",
        "where": {"field": "up", "op": "eq", "value": True},
    }
    out = _eval(select, _ANY_IS_CRITICAL, {"xs": [{"up": 1}, {"up": True}]})
    assert out.value == 1


@pytest.mark.parametrize("payload", [["CONNECTED"], [None], [[1]]])
def test_a_row_that_is_not_an_object_is_unknown(payload: list[Any]) -> None:
    out = _eval(_NOT_CONNECTED, _ANY_IS_CRITICAL, payload)
    assert out.state == "unknown"
    assert "'where' row 0: expected object" in out.evidence["reason"]
    assert out.evidence["where"] == _NOT_CONNECTED["where"]


def test_a_selection_that_is_not_a_list_is_unknown() -> None:
    out = _eval({**_NOT_CONNECTED, "path": "$.hosts"}, _ANY_IS_CRITICAL, {"hosts": {}})
    assert out.state == "unknown"
    assert "requires an array" in out.evidence["reason"]


def test_an_empty_list_counts_zero() -> None:
    out = _eval(_NOT_CONNECTED, _ANY_IS_CRITICAL, [])
    assert out.state == "ok"
    assert out.value == 0
    assert out.evidence["rows_checked"] == 0


@pytest.mark.parametrize("aggregate", [None, "sum", "max", "min", "any", "all"])
def test_where_needs_count(aggregate: str | None) -> None:
    with pytest.raises(ValidationError, match="only with aggregate 'count'"):
        AssertionSpec.model_validate(
            {
                "select": {**_NOT_CONNECTED, "aggregate": aggregate},
                "compare": _ANY_IS_CRITICAL,
            }
        )


@pytest.mark.parametrize(
    "where",
    [
        {"field": "connection_state", "op": "gt", "value": "CONNECTED"},
        {"field": "a.b", "op": "eq", "value": 1},
        {"field": "", "op": "eq", "value": 1},
        {"field": "x", "op": "eq", "value": 1, "extra": 2},
        {"field": "x", "op": "eq"},
    ],
)
def test_bad_where_is_refused(where: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AssertionSpec.model_validate(
            {"select": {**_NOT_CONNECTED, "where": where}, "compare": _ANY_IS_CRITICAL}
        )


def test_a_rule_without_where_keeps_its_old_result() -> None:
    hosts = [_host("a", "CONNECTED"), _host("b", "NOT_RESPONDING")]
    out = _eval({"path": "$[*]", "aggregate": "count"}, _ANY_IS_CRITICAL, hosts)
    assert out.value == 2
    assert "where" not in out.evidence
    assert "rows_checked" not in out.evidence
    assert out.evidence["sample"] == hosts


def test_a_stored_rule_without_where_still_parses() -> None:
    stored = {
        "select": {"path": "$.total", "aggregate": None},
        "compare": {"type": "threshold", "op": "gt", "critical": 0},
    }
    spec = AssertionSpec.model_validate(stored)
    assert spec.select.where is None
    assert evaluate_assertion(spec, {"total": 3}, now=NOW).state == "critical"


_NO_FILTER: dict[str, Any] = {
    "select": {"path": "$.total"},
    "compare": {"type": "threshold", "op": "gt", "critical": 0},
}


def _sensor_row(assertion: dict[str, Any]) -> Sensor:
    return Sensor(
        name="hosts",
        connector_id="vmware-rest-9.0",
        op_id="vmware.host.list",
        target=None,
        params={},
        assertion=assertion,
        cadence_kind="interval",
        interval_seconds=60,
        cron_expr=None,
        timezone="UTC",
        severity="critical",
        for_seconds=0,
        retry_times=0,
        retry_backoff_seconds=15,
        identity_sub="__sensor__",
    )


def test_a_rule_without_where_dumps_without_the_key() -> None:
    dumped = AssertionSpec.model_validate(_NO_FILTER).model_dump(mode="json")
    assert dumped["select"] == {"path": "$.total", "aggregate": None}


def test_a_rule_with_where_dumps_the_filter() -> None:
    spec = AssertionSpec.model_validate({"select": _NOT_CONNECTED, "compare": _ANY_IS_CRITICAL})
    assert spec.model_dump(mode="json")["select"]["where"] == _NOT_CONNECTED["where"]


def test_export_of_a_rule_without_where_has_no_where_key() -> None:
    exported = _file_sensor(_sensor_row(_NO_FILTER)).model_dump(mode="json")
    assert "where" not in exported["assertion"]["select"]


def test_an_edit_keeps_a_where_value_of_null() -> None:
    row = _sensor_row(_NO_FILTER)
    where = {"field": "state", "op": "eq", "value": None}
    patch = SensorUpdate.model_validate(
        {"assertion": {"select": {**_NOT_CONNECTED, "where": where}, "compare": _ANY_IS_CRITICAL}}
    )
    merged = _merge(row, patch)
    assert merged.assertion.select.where is not None
    assert merged.assertion.select.where.value is None
    assert merged.assertion.model_dump(mode="json")["select"]["where"] == where


def _up_filter(value: object) -> dict[str, Any]:
    select = {
        "path": "$[*]",
        "aggregate": "count",
        "where": {"field": "up", "op": "eq", "value": value},
    }
    return {"select": select, "compare": _ANY_IS_CRITICAL}


def _edit(row: Sensor, assertion: dict[str, Any]) -> dict[str, Any]:
    """Run the edit steps on *row*; return the fields it changes."""
    merged = _merge(row, SensorUpdate.model_validate({"assertion": assertion}))
    _, after = _changed_fields(row, merged)
    if after:
        _apply(row, merged, NOW)
    return after


@pytest.mark.parametrize(("old", "new", "state"), [(1, True, "critical"), (True, 1, "ok")])
def test_an_edit_that_changes_only_the_type_of_the_value_writes(
    old: object, new: object, state: str
) -> None:
    row = _sensor_row(_up_filter(old))
    after = _edit(row, _up_filter(new))
    assert "assertion" in after
    saved = row.assertion["select"]["where"]["value"]
    assert saved == new
    assert type(saved) is type(new)
    spec = AssertionSpec.model_validate(row.assertion)
    assert evaluate_assertion(spec, [{"up": True}], now=NOW).state == state


@pytest.mark.parametrize("value", [1, True, 1.5, "1", None])
def test_an_edit_with_the_same_value_and_type_writes_nothing(value: object) -> None:
    row = _sensor_row(_up_filter(value))
    stored = row.assertion
    assert _edit(row, _up_filter(value)) == {}
    assert row.assertion is stored
