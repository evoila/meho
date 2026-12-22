# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The judge of the approval table (``scripts/ci/approval_table_judge.py``).

Each test writes a base table and a head table by hand and checks the exit
code and what the judge prints. The file has no database and no connector.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.broadcast.history import OP_CLASS_ENUM
from meho_backplane.op_classes import CREDENTIAL_OP_CLASSES

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "approval_table_judge.py"
_spec = importlib.util.spec_from_file_location("approval_table_judge_script", _SCRIPT)
assert _spec is not None and _spec.loader is not None
judge_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(judge_module)


def _row(op_id: str = "vault.kv.put", **changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "op_id": op_id,
        "connector_id": "vault-1.x",
        "class": "credential_write",
        "risk_level": "dangerous",
        "needs_approval": True,
        "never_covered": ["credential"],
    }
    row.update(changes)
    return row


def _judge(
    tmp_path: Path,
    base: list[dict[str, Any]],
    head: list[dict[str, Any]],
    approved: str = "approved: []\n",
    base_approved: str | None = None,
) -> int:
    (tmp_path / "base.json").write_text(json.dumps(base), encoding="utf-8")
    (tmp_path / "head.json").write_text(json.dumps(head), encoding="utf-8")
    (tmp_path / "approved.yaml").write_text(approved, encoding="utf-8")
    base_file = None
    if base_approved is not None:
        base_file = tmp_path / "base-approved.yaml"
        base_file.write_text(base_approved, encoding="utf-8")
    return int(
        judge_module.judge(
            tmp_path / "base.json", tmp_path / "head.json", tmp_path / "approved.yaml", base_file
        )
    )


def _entry(
    change: str,
    reason: str = "the reason",
    op_id: str = "vault.kv.put",
    connector_id: str = "vault-1.x",
) -> str:
    return (
        "approved:\n"
        f"  - op_id: {op_id}\n"
        f"    connector_id: {connector_id}\n"
        f"    change: {change}\n"
        f"    reason: {reason}\n"
    )


_LOWERED = ("lowered_level", {"risk_level": "caution"})
_LOST_APPROVAL = ("lost_approval", {"needs_approval": False})
_LOST_NEVER = ("lost_never", {"never_covered": []})
_LOST_ROOT_SHELL = ("lost_root_shell", {"root_shell": False})
_LEFT_CREDENTIAL = ("left_credential", {"class": "write"})


@pytest.mark.parametrize(
    ("kind", "change"), [_LOWERED, _LOST_APPROVAL, _LOST_NEVER, _LEFT_CREDENTIAL, _LOST_ROOT_SHELL]
)
def test_each_kind_fails_and_names_the_row(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], kind: str, change: dict[str, Any]
) -> None:
    marked = {"root_shell": True}
    assert _judge(tmp_path, [_row(**marked)], [_row(**{**marked, **change})]) == 1
    out = capfd.readouterr().out
    assert f"vault.kv.put (vault-1.x): {kind}" in out
    assert "1 change(s), 1 not approved" in out


_WHO_MAY = {
    "never_covered_custom_policy": "delete_shaped",
    "role_floor": "tenant_admin",
    "requester_check": True,
}


@pytest.mark.parametrize(
    ("kind", "change"),
    [
        ("lost_never_custom_policy", {"never_covered_custom_policy": None}),
        ("lost_role", {"role_floor": None}),
        ("lost_role", {"role_floor": "operator"}),
        ("lost_requester_check", {"requester_check": False}),
    ],
)
def test_who_may_call_and_what_a_grant_covers_never_widen(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], kind: str, change: dict[str, Any]
) -> None:
    assert _judge(tmp_path, [_row(**_WHO_MAY)], [_row(**{**_WHO_MAY, **change})]) == 1
    out = capfd.readouterr().out
    assert f"vault.kv.put (vault-1.x): {kind}" in out
    assert "1 change(s), 1 not approved" in out


def test_who_may_call_is_compared_only_when_the_base_has_the_column(tmp_path: Path) -> None:
    assert _judge(tmp_path, [_row()], [_row(role_floor=None, requester_check=False)]) == 0
    assert _judge(tmp_path, [_row(role_floor=None)], [_row(**_WHO_MAY)]) == 0


_LEVELS_OF_THE_MODEL = {
    "level_by_table": "destructive",
    "level_in_force": {"normal": "dangerous", "high_risk": "destructive", "every_call_waits": True},
}


@pytest.mark.parametrize(
    ("kind", "change"),
    [
        ("lowered_level_by_table", {"level_by_table": "dangerous"}),
        ("lowered_level_by_table", {"level_by_table": None}),
        (
            "lowered_level_in_force",
            {"normal": "caution", "high_risk": "destructive", "every_call_waits": True},
        ),
        (
            "lowered_level_in_force",
            {"normal": "dangerous", "high_risk": "dangerous", "every_call_waits": True},
        ),
        (
            "lost_every_call_waits",
            {"normal": "dangerous", "high_risk": "destructive", "every_call_waits": False},
        ),
    ],
)
def test_the_levels_of_the_model_never_go_down(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], kind: str, change: dict[str, Any]
) -> None:
    head = (
        {**_LEVELS_OF_THE_MODEL, **change}
        if "level_by_table" in change
        else {**_LEVELS_OF_THE_MODEL, "level_in_force": change}
    )
    assert _judge(tmp_path, [_row(**_LEVELS_OF_THE_MODEL)], [_row(**head)]) == 1
    out = capfd.readouterr().out
    assert f"vault.kv.put (vault-1.x): {kind}" in out
    assert "1 change(s), 1 not approved" in out
    assert _judge(tmp_path, [_row(**_LEVELS_OF_THE_MODEL)], [_row(**head)], _entry(kind)) == 0


def test_a_head_row_without_the_level_in_force_lost_it(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    head = _row(level_by_table="destructive")
    assert _judge(tmp_path, [_row(**_LEVELS_OF_THE_MODEL)], [head]) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): lowered_level_in_force" in out
    assert "vault.kv.put (vault-1.x): lost_every_call_waits" in out


def test_the_levels_of_the_model_are_compared_only_when_the_base_has_them(
    tmp_path: Path,
) -> None:
    lower = {
        "level_by_table": "safe",
        "level_in_force": {"normal": "safe", "high_risk": "safe", "every_call_waits": False},
    }
    assert _judge(tmp_path, [_row()], [_row(**lower)]) == 0
    higher = {
        "level_by_table": "destructive",
        "level_in_force": {
            "normal": "destructive",
            "high_risk": "destructive",
            "every_call_waits": True,
        },
    }
    assert _judge(tmp_path, [_row(**lower)], [_row(**higher)]) == 0


def test_a_level_in_force_that_is_not_a_map_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="level_in_force is not a map"):
        _judge(tmp_path, [_row(level_in_force="dangerous")], [_row(level_in_force="dangerous")])


def test_an_unknown_role_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="unknown role"):
        _judge(tmp_path, [_row(**_WHO_MAY)], [_row(**{**_WHO_MAY, "role_floor": "boss"})])


def test_a_credential_use_row_that_becomes_a_read_left_credential(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base = _row("standin.notes.fetch", **{"class": "credential_use"})
    head = _row("standin.notes.fetch", **{"class": "read"})

    assert _judge(tmp_path, [base], [head]) == 1
    assert "standin.notes.fetch (vault-1.x): left_credential" in capfd.readouterr().out


def test_the_judge_knows_every_credential_class() -> None:
    assert judge_module.CREDENTIAL_CLASSES == CREDENTIAL_OP_CLASSES


def test_the_judge_knows_every_class() -> None:
    assert set(OP_CLASS_ENUM) == judge_module.CLASSES


# -- the root-shell mark ---------------------------------------------------------------


def test_a_lost_root_shell_mark_passes_with_an_entry(tmp_path: Path) -> None:
    base, head = [_row(root_shell=True)], [_row(root_shell=False)]
    assert _judge(tmp_path, base, head, _entry("lost_root_shell")) == 0


def test_a_new_root_shell_mark_passes(tmp_path: Path) -> None:
    assert _judge(tmp_path, [_row(root_shell=False)], [_row(root_shell=True)]) == 0


def test_a_head_row_without_the_root_shell_column_lost_the_mark(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    assert _judge(tmp_path, [_row(root_shell=True)], [_row()]) == 1
    assert "vault.kv.put (vault-1.x): lost_root_shell" in capfd.readouterr().out


def test_the_root_shell_mark_is_compared_only_when_the_base_has_it(tmp_path: Path) -> None:
    assert _judge(tmp_path, [_row()], [_row(root_shell=False)]) == 0


# -- every never-covered kind ------------------------------------------------------------


def test_a_row_that_loses_one_of_two_kinds_lost_never(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base = [_row(never_covered=["credential", "per_call_approval"])]
    assert _judge(tmp_path, base, [_row(never_covered=["credential"])]) == 1
    assert "vault.kv.put (vault-1.x): lost_never" in capfd.readouterr().out


def test_the_order_of_the_kinds_does_not_count(tmp_path: Path) -> None:
    base = [_row(never_covered=["credential", "per_call_approval"])]
    head = [_row(never_covered=["per_call_approval", "credential"])]
    assert _judge(tmp_path, base, head) == 0


def test_a_new_kind_passes(tmp_path: Path) -> None:
    head = [_row(never_covered=["credential", "delete_shaped"])]
    assert _judge(tmp_path, [_row()], head) == 0


@pytest.mark.parametrize(
    ("base", "head", "code"),
    [
        ("credential", ["credential", "per_call_approval"], 0),
        ("credential", ["per_call_approval"], 1),
        (None, [], 0),
    ],
)
def test_a_base_row_with_one_kind_as_text_reads_as_a_list(
    tmp_path: Path, base: str | None, head: list[str], code: int
) -> None:
    """The table before the list form held the first kind as a text, or null."""
    assert _judge(tmp_path, [_row(never_covered=base)], [_row(never_covered=head)]) == code


# -- values the judge cannot compare -----------------------------------------------------


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ({"needs_approval": "false"}, "needs_approval is not true or false"),
        ({"needs_approval": None}, "needs_approval is not true or false"),
        ({"root_shell": "true"}, "root_shell is not true or false"),
        ({"root_shell": 1}, "root_shell is not true or false"),
        ({"class": "writes"}, "unknown class 'writes'"),
        ({"class": None}, "unknown class None"),
        ({"risk_level": "Safe"}, "unknown risk level 'Safe'"),
        ({"never_covered": ""}, "never_covered is not a list of kinds"),
        ({"never_covered": [""]}, "never_covered is not a list of kinds"),
        ({"never_covered": [None]}, "never_covered is not a list of kinds"),
        ({"never_covered": {"credential": True}}, "never_covered is not a list of kinds"),
    ],
)
@pytest.mark.parametrize("side", ["base", "head"])
def test_a_value_the_judge_cannot_compare_stops_it_and_names_the_row(
    tmp_path: Path, side: str, change: dict[str, Any], text: str
) -> None:
    bad = [_row(**change)]
    base, head = (bad, [_row()]) if side == "base" else ([_row()], bad)
    with pytest.raises(SystemExit) as stopped:
        _judge(tmp_path, base, head)
    assert text in str(stopped.value)
    assert "vault.kv.put (vault-1.x)" in str(stopped.value)


@pytest.mark.parametrize("side", ["base", "head"])
def test_a_row_that_stands_twice_stops_the_judge(tmp_path: Path, side: str) -> None:
    """JSON keeps both rows, and a later one would hide the first."""
    twice = [_row(), _row(needs_approval=False)]
    base, head = (twice, [_row()]) if side == "base" else ([_row()], twice)
    with pytest.raises(SystemExit) as stopped:
        _judge(tmp_path, base, head)
    assert "the row vault.kv.put (vault-1.x) stands twice" in str(stopped.value)


def test_a_removed_row_fails(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    assert _judge(tmp_path, [_row(), _row("vault.kv.get")], [_row()]) == 1
    assert "vault.kv.get (vault-1.x): removed" in capfd.readouterr().out


def test_two_changes_of_one_row_need_two_entries(tmp_path: Path) -> None:
    head = [_row(risk_level="safe", needs_approval=False)]
    assert _judge(tmp_path, [_row()], head, _entry("lowered_level")) == 1
    both = _entry("lowered_level") + _entry("lost_approval").replace("approved:\n", "")
    assert _judge(tmp_path, [_row()], head, both) == 0


def test_a_new_row_passes(tmp_path: Path) -> None:
    assert _judge(tmp_path, [_row()], [_row(), _row("vault.kv.new", risk_level="safe")]) == 0


def test_more_approval_and_a_higher_level_pass(tmp_path: Path) -> None:
    base = [
        _row(risk_level="caution", needs_approval=False, never_covered=None, **{"class": "write"})
    ]
    head = [_row(risk_level="destructive")]
    assert _judge(tmp_path, base, head) == 0


def test_a_level_that_moves_between_non_credential_classes_passes(tmp_path: Path) -> None:
    base = [_row(**{"class": "write"})]
    assert _judge(tmp_path, base, [_row(**{"class": "read"})]) == 0


def test_an_approved_entry_passes(tmp_path: Path) -> None:
    assert _judge(tmp_path, [_row()], [_row(**_LOWERED[1])], _entry("lowered_level")) == 0


def test_an_approved_entry_for_another_row_or_change_does_not_cover(tmp_path: Path) -> None:
    head = [_row(**_LOWERED[1])]
    assert _judge(tmp_path, [_row()], head, _entry("lost_approval")) == 1
    assert _judge(tmp_path, [_row()], head, _entry("lowered_level", op_id="vault.kv.get")) == 1


def test_an_approved_entry_for_another_connector_does_not_cover(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    approved = _entry("lowered_level", connector_id="vault-2.x")
    assert _judge(tmp_path, [_row()], [_row(**_LOWERED[1])], approved) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): lowered_level" in out
    assert "approved entry matches no change (stale)" in out
    assert "'connector_id': 'vault-2.x'" in out


def test_a_stale_approved_entry_fails(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    assert _judge(tmp_path, [_row()], [_row()], _entry("lowered_level")) == 1
    assert "matches no change (stale)" in capfd.readouterr().out


def test_an_entry_already_on_the_base_is_never_stale_and_approves_nothing(tmp_path: Path) -> None:
    entry = _entry("lowered_level")
    assert _judge(tmp_path, [_row()], [_row()], entry, base_approved=entry) == 0
    assert _judge(tmp_path, [_row()], [_row(**_LOWERED[1])], entry, base_approved=entry) == 1


def test_an_entry_without_a_reason_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="has no reason"):
        _judge(tmp_path, [_row()], [_row(**_LOWERED[1])], _entry("lowered_level", reason=""))


def test_an_entry_with_a_blank_quoted_reason_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="has no reason"):
        _judge(tmp_path, [_row()], [_row(**_LOWERED[1])], _entry("lowered_level", reason='"   "'))


@pytest.mark.parametrize("reason", ["~", "null", "Null", "NULL", "null # a comment"])
def test_a_removal_whose_reason_yaml_reads_as_null_is_refused(tmp_path: Path, reason: str) -> None:
    approved = _entry("removed", reason=reason, op_id="vault.kv.get")
    with pytest.raises(SystemExit, match="has no reason"):
        _judge(tmp_path, [_row(), _row("vault.kv.get")], [_row()], approved)


@pytest.mark.parametrize("reason", ["'null'", '"~"', '"NULL"'])
def test_a_removal_whose_null_word_is_in_quotes_passes(tmp_path: Path, reason: str) -> None:
    approved = _entry("removed", reason=reason, op_id="vault.kv.get")
    assert _judge(tmp_path, [_row(), _row("vault.kv.get")], [_row()], approved) == 0


@pytest.mark.parametrize("reason", ["#", "# a comment", "  #"])
def test_an_entry_whose_reason_is_only_a_comment_is_refused(tmp_path: Path, reason: str) -> None:
    approved = _entry("removed", reason=reason, op_id="vault.kv.get")
    with pytest.raises(SystemExit, match="has no reason"):
        _judge(tmp_path, [_row(), _row("vault.kv.get")], [_row()], approved)


def test_a_comment_after_a_value_is_not_part_of_the_value(tmp_path: Path) -> None:
    approved = _entry("lowered_level", reason='"the reason" # why').replace(
        "change: lowered_level", "change: lowered_level  # the level goes down"
    )
    assert _judge(tmp_path, [_row()], [_row(**_LOWERED[1])], approved) == 0


def test_an_unknown_risk_level_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="unknown risk level"):
        _judge(tmp_path, [_row()], [_row(risk_level="mild")])


@pytest.mark.parametrize(
    "reason", ["|", ">", "|-", ">+", "&anchor", "*anchor", "!tag x", "[a]", "{a: b}"]
)
def test_an_entry_with_an_unsupported_yaml_reason_is_refused(tmp_path: Path, reason: str) -> None:
    approved = _entry("removed", reason=reason, op_id="vault.kv.get")
    with pytest.raises(SystemExit, match="unsupported YAML value"):
        _judge(tmp_path, [_row(), _row("vault.kv.get")], [_row()], approved)


def test_a_removal_with_an_empty_block_reason_fails(tmp_path: Path) -> None:
    approved = _entry("removed", reason="|", op_id="vault.kv.get") + "\n"
    with pytest.raises(SystemExit):
        _judge(tmp_path, [_row(), _row("vault.kv.get")], [_row()], approved)


@pytest.mark.parametrize("separator", ["\t", " \t", "\t "])
def test_editing_only_the_comment_after_a_tab_approves_nothing(
    tmp_path: Path, separator: str
) -> None:
    base_entry = _entry("removed", reason="it is retired # old note", op_id="vault.kv.get")
    head_entry = _entry(
        "removed", reason=f"it is retired{separator}# new note", op_id="vault.kv.get"
    )
    base, head = [_row(), _row("vault.kv.get")], [_row()]
    assert _judge(tmp_path, base, head, head_entry, base_approved=base_entry) == 1


def test_two_apostrophes_in_a_quoted_reason_are_one(tmp_path: Path) -> None:
    approved = tmp_path / "read.yaml"
    approved.write_text(_entry("removed", reason="'It''s retired.' # note"), encoding="utf-8")
    assert judge_module.read_approved(approved)[0]["reason"] == "It's retired."


def test_reasons_that_differ_after_an_apostrophe_are_two_entries(tmp_path: Path) -> None:
    base_entry = _entry("removed", reason="'It''s retired.'", op_id="vault.kv.get")
    head_entry = _entry("removed", reason="'It''s replaced.'", op_id="vault.kv.get")
    base, head = [_row(), _row("vault.kv.get")], [_row()]
    assert _judge(tmp_path, base, head, head_entry, base_approved=base_entry) == 0


@pytest.mark.parametrize(
    "text",
    [
        "plain text",
        "plain text # note",
        "a#b",
        "'It''s here.'",
        '"say \\"hi\\""',
        '"tab\\there" # note',
        "''",
        "~",
        "null",
        "Null",
        "NULL",
        "null # note",
        "'null'",
        '"~"',
        "nullable",
    ],
)
def test_a_value_reads_as_yaml_reads_it(text: str) -> None:
    # PyYAML refuses a tab before a comment, so the tab cases have their own tests.
    yaml = pytest.importorskip("yaml")
    assert judge_module._value(text) == yaml.safe_load(f"k: {text}")["k"]


def test_a_tab_before_a_comment_ends_the_value() -> None:
    assert judge_module._value("plain text\t# note") == "plain text"
    assert judge_module._value("'It''s here.'\t# note") == "It's here."


@pytest.mark.parametrize("text", ["'open", '"open', "'a' b", '"a" b'])
def test_a_broken_quoted_value_is_refused(text: str) -> None:
    with pytest.raises(SystemExit):
        judge_module._value(text)


def _answers(
    personal_agent: str = "wait", rule: str = "model:agent_waits", **row: Any
) -> dict[str, Any]:
    return _row(
        answer={"person": "run", "personal_agent": personal_agent, "service_agent": "wait"},
        rule={"person": "model:person_runs", "personal_agent": rule, "service_agent": "model:wait"},
        **row,
    )


def _runs_more_entry(rule: str = "model:safe_runs", reason: str = "the reason") -> str:
    return f"approved:\n  - change: runs_more\n    rule: {rule}\n    reason: {reason}\n"


def test_a_caller_that_runs_more_fails_without_an_entry_and_passes_with_one(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base, head = [_answers()], [_answers("run", "model:safe_runs")]

    assert _judge(tmp_path, base, head) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): runs_more for personal_agent by rule model:safe_runs" in out
    assert "1 change(s), 1 not approved" in out
    assert _judge(tmp_path, base, head, _runs_more_entry()) == 0


def test_a_refused_caller_that_runs_now_runs_more(tmp_path: Path) -> None:
    base, head = [_answers("refuse")], [_answers("run", "model:safe_runs")]
    assert _judge(tmp_path, base, head) == 1
    assert _judge(tmp_path, base, head, _runs_more_entry()) == 0


def test_one_entry_covers_every_row_that_runs_more_by_its_rule(tmp_path: Path) -> None:
    base = [_answers(), _answers(op_id="vault.kv.get")]
    head = [
        _answers("run", "model:safe_runs"),
        _answers("run", "model:safe_runs", op_id="vault.kv.get"),
    ]
    assert _judge(tmp_path, base, head) == 1
    assert _judge(tmp_path, base, head, _runs_more_entry()) == 0


def test_a_runs_more_entry_for_another_rule_does_not_cover(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base, head = [_answers()], [_answers("run", "model:safe_runs")]
    assert _judge(tmp_path, base, head, _runs_more_entry("model:other")) == 1
    out = capfd.readouterr().out
    assert "runs_more for personal_agent by rule model:safe_runs" in out
    assert "matches no change (stale)" in out


def test_a_runs_more_entry_that_matches_no_change_is_stale(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base, head = [_answers()], [_answers("run", "model:safe_runs")]
    approved = _runs_more_entry() + _runs_more_entry("model:other").removeprefix("approved:\n")
    assert _judge(tmp_path, base, head, approved) == 1
    out = capfd.readouterr().out
    assert "1 change(s), 1 not approved" in out
    (stale,) = [line for line in out.splitlines() if "matches no change (stale)" in line]
    assert "model:other" in stale
    assert "model:safe_runs" not in stale


def test_a_runs_more_entry_without_a_rule_is_refused(tmp_path: Path) -> None:
    approved = "approved:\n  - change: runs_more\n    reason: the reason\n"
    with pytest.raises(SystemExit, match="has no rule"):
        _judge(tmp_path, [_answers()], [_answers("run", "model:safe_runs")], approved)


def test_a_head_row_that_names_no_rule_cannot_be_approved(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    head = _answers("run")
    del head["rule"]
    assert _judge(tmp_path, [_answers()], [head], _runs_more_entry()) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): runs_more for personal_agent by rule None" in out
    assert "1 change(s)" in out


def test_a_caller_that_runs_less_passes(tmp_path: Path) -> None:
    base, head = [_answers("run", "model:safe_runs")], [_answers("wait")]
    assert _judge(tmp_path, base, head) == 0


def test_a_base_row_without_answers_does_not_count(tmp_path: Path) -> None:
    assert _judge(tmp_path, [_row()], [_answers("run", "model:safe_runs")]) == 0


def test_a_head_row_without_answers_where_the_base_has_them_fails(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    head = _answers()
    del head["answer"]
    assert _judge(tmp_path, [_answers()], [head]) == 1
    out = capfd.readouterr().out
    for caller in ("person", "personal_agent", "service_agent"):
        assert f"vault.kv.put (vault-1.x): lost_answer for {caller}" in out
    assert "3 change(s), 3 not approved" in out


def test_a_head_row_with_a_null_answer_is_refused(tmp_path: Path) -> None:
    head = _answers()
    head["answer"] = None
    with pytest.raises(SystemExit, match=r"answer is not a map for vault\.kv\.put"):
        _judge(tmp_path, [_answers()], [head])


def test_one_caller_column_dropped_in_the_head_fails(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    head = _answers()
    del head["answer"]["personal_agent"]
    assert _judge(tmp_path, [_answers()], [head]) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): lost_answer for personal_agent" in out
    assert "1 change(s), 1 not approved" in out


def test_a_lost_answer_passes_with_an_entry(tmp_path: Path) -> None:
    head = _answers()
    del head["answer"]["personal_agent"]
    assert _judge(tmp_path, [_answers()], [head], _entry("lost_answer")) == 0


def test_one_lost_answer_entry_covers_every_lost_column_of_its_row(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    head = _answers()
    del head["answer"]["personal_agent"]
    del head["answer"]["service_agent"]
    entry = _entry("lost_answer")
    assert _judge(tmp_path, [_answers()], [head], entry) == 0
    twice = entry + entry.removeprefix("approved:\n")
    assert _judge(tmp_path, [_answers()], [head], twice) == 1
    assert "matches no change (stale)" in capfd.readouterr().out


@pytest.mark.parametrize("side", ["base", "head"])
@pytest.mark.parametrize("word", ["allow", "RUN", "", None, 1, ["run"], {"run": "run"}])
def test_an_unknown_answer_word_is_refused(tmp_path: Path, side: str, word: Any) -> None:
    odd = _answers()
    odd["answer"]["personal_agent"] = word
    base, head = ([odd], [_answers("run")]) if side == "base" else ([_answers()], [odd])
    with pytest.raises(SystemExit, match=r"unknown answer .* for personal_agent of vault\.kv\.put"):
        _judge(tmp_path, base, head)


def test_an_unknown_answer_word_in_a_new_row_is_refused(tmp_path: Path) -> None:
    new = _answers(op_id="vault.kv.new")
    new["answer"]["service_agent"] = "maybe"
    with pytest.raises(SystemExit, match="unknown answer 'maybe' for service_agent"):
        _judge(tmp_path, [_row()], [_row(), new])


@pytest.mark.parametrize("answer", [["run"], [], "", 0, False])
def test_an_answer_that_is_not_a_map_is_refused(tmp_path: Path, answer: Any) -> None:
    head = _answers()
    head["answer"] = answer
    with pytest.raises(SystemExit, match="answer is not a map"):
        _judge(tmp_path, [_answers()], [head])


def _without_personal_agent() -> dict[str, Any]:
    row = _answers()
    del row["answer"]["personal_agent"]
    del row["rule"]["personal_agent"]
    return row


def test_a_new_caller_column_that_runs_runs_more(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base, head = [_without_personal_agent()], [_answers("run", "model:safe_runs")]

    assert _judge(tmp_path, base, head) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): runs_more for personal_agent by rule model:safe_runs" in out
    assert "1 change(s), 1 not approved" in out
    assert _judge(tmp_path, base, head, _runs_more_entry()) == 0


@pytest.mark.parametrize("word", ["wait", "refuse"])
def test_a_new_caller_column_that_does_not_run_passes(tmp_path: Path, word: str) -> None:
    assert _judge(tmp_path, [_without_personal_agent()], [_answers(word)]) == 0


def test_an_unchanged_row_with_answers_passes(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    row = _answers("run", "model:safe_runs")
    assert _judge(tmp_path, [row], [row]) == 0
    assert "0 change(s), 0 not approved" in capfd.readouterr().out


def test_an_entry_that_repeats_one_on_the_base_names_the_cause(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    head = _answers()
    del head["answer"]["personal_agent"]
    entry = _entry("lost_answer")

    assert _judge(tmp_path, [_answers()], [head], entry, base_approved=entry) == 1
    out = capfd.readouterr().out
    assert "lost_answer for personal_agent" in out
    assert "an entry on the base branch names this change; it approves nothing here" in out
    no_entry = "approved: []\n"
    assert _judge(tmp_path, [_answers()], [head], no_entry, base_approved=_entry("removed")) == 1
    assert "an entry on the base branch names this change" not in capfd.readouterr().out
    other = _entry("lost_answer", reason="a later loss")
    assert _judge(tmp_path, [_answers()], [head], other, base_approved=entry) == 0


def test_a_base_entry_repeated_with_one_more_field_approves_nothing(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base, head = [_without_personal_agent()], [_answers("run", "model:safe_runs")]
    base_entry = _runs_more_entry()
    head_entry = base_entry + "    connector_id: vault-1.x\n"

    assert _judge(tmp_path, base, head, head_entry, base_approved=base_entry) == 1
    out = capfd.readouterr().out
    assert "runs_more for personal_agent by rule model:safe_runs" in out
    assert "an entry on the base branch names this change" in out


def test_a_base_entry_repeated_with_another_field_approves_nothing(tmp_path: Path) -> None:
    base, head = [_row()], [_row(**_LOWERED[1])]
    base_entry = _entry("lowered_level")
    head_entry = base_entry + "    rule: model:safe_runs\n"

    assert _judge(tmp_path, base, head, head_entry, base_approved=base_entry) == 1


_PREVIEW_BOTH_OFF = {"preview_typed_writes_off": False, "preview_typed_writes_on": False}
_PREVIEW_ON_ONLY = {"preview_typed_writes_off": False, "preview_typed_writes_on": True}
_PREVIEW_BOTH_ON = {"preview_typed_writes_off": True, "preview_typed_writes_on": True}


@pytest.mark.parametrize(
    ("before", "after", "kind"),
    [
        (_PREVIEW_BOTH_ON, _PREVIEW_ON_ONLY, "closes_preview"),
        (_PREVIEW_ON_ONLY, _PREVIEW_BOTH_OFF, "closes_preview"),
        (_PREVIEW_BOTH_ON, _PREVIEW_BOTH_OFF, "closes_preview"),
        (_PREVIEW_BOTH_OFF, _PREVIEW_ON_ONLY, "opens_preview"),
        (_PREVIEW_ON_ONLY, _PREVIEW_BOTH_ON, "opens_preview"),
        (_PREVIEW_BOTH_OFF, _PREVIEW_BOTH_ON, "opens_preview"),
    ],
)
def test_agent_preview_open_and_close_changes_fail_until_approved(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    before: dict[str, bool],
    after: dict[str, bool],
    kind: str,
) -> None:
    base = [_row(agent_preview=before)]
    head = [_row(agent_preview=after)]
    assert _judge(tmp_path, base, head) == 1
    out = capfd.readouterr().out
    assert f"vault.kv.put (vault-1.x): {kind}" in out
    assert "1 change(s), 1 not approved" in out
    assert _judge(tmp_path, base, head, _entry(kind)) == 0


def test_agent_preview_dropped_column_or_key_fails_closed_as_closes_preview(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base = [_row(agent_preview=_PREVIEW_BOTH_OFF)]
    # Dropping agent_preview completely fails closed even when both flags were False.
    assert _judge(tmp_path, base, [_row()]) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): closes_preview" in out
    # Dropping a single mode key also fails closed.
    partial = {"preview_typed_writes_off": False}
    assert _judge(tmp_path, base, [_row(agent_preview=partial)]) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): closes_preview" in out


def test_agent_preview_flipped_in_opposite_directions_requires_two_entries(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    base = [
        _row(agent_preview={"preview_typed_writes_off": True, "preview_typed_writes_on": False})
    ]
    head = [
        _row(agent_preview={"preview_typed_writes_off": False, "preview_typed_writes_on": True})
    ]
    assert _judge(tmp_path, base, head) == 1
    out = capfd.readouterr().out
    assert "vault.kv.put (vault-1.x): opens_preview" in out
    assert "vault.kv.put (vault-1.x): closes_preview" in out
    assert "2 change(s), 2 not approved" in out
    assert _judge(tmp_path, base, head, _entry("opens_preview")) == 1
    both = _entry("opens_preview") + _entry("closes_preview").replace("approved:\n", "")
    assert _judge(tmp_path, base, head, both) == 0


def test_agent_preview_ignored_when_base_lacks_column_and_unchanged_passes(
    tmp_path: Path,
) -> None:
    assert _judge(tmp_path, [_row()], [_row(agent_preview=_PREVIEW_BOTH_ON)]) == 0
    row = _row(agent_preview=_PREVIEW_ON_ONLY)
    assert _judge(tmp_path, [row], [row]) == 0


@pytest.mark.parametrize(
    ("bad_value", "match"),
    [
        ("yes", "agent_preview is not a map"),
        ({"unknown_mode": True}, "unknown agent_preview mode"),
        ({"preview_typed_writes_off": "true"}, "is not a bool"),
        ({"preview_typed_writes_on": 1}, "is not a bool"),
    ],
)
def test_malformed_agent_preview_is_refused(tmp_path: Path, bad_value: Any, match: str) -> None:
    with pytest.raises(SystemExit, match=match):
        _judge(tmp_path, [_row(agent_preview=bad_value)], [_row(agent_preview=_PREVIEW_BOTH_OFF)])


def test_snapshot_losing_a_built_in_preview_is_caught_by_judge(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """Changing one real snapshot row so it loses its agent preview fails with closes_preview."""
    snapshot_path = Path(__file__).resolve().parent / "snapshots" / "approval_table.json"
    rows = json.loads(snapshot_path.read_text(encoding="utf-8"))
    target = next(
        row
        for row in rows
        if row["agent_preview"]["preview_typed_writes_off"] is True
        and row["agent_preview"]["preview_typed_writes_on"] is True
    )
    mutated = [
        (
            {
                **row,
                "agent_preview": {
                    **row["agent_preview"],
                    "preview_typed_writes_off": False,
                },
            }
            if (row["connector_id"], row["op_id"]) == (target["connector_id"], target["op_id"])
            else row
        )
        for row in rows
    ]
    assert _judge(tmp_path, rows, mutated) == 1
    out = capfd.readouterr().out
    assert f"{target['op_id']} ({target['connector_id']}): closes_preview" in out
    assert "1 change(s), 1 not approved" in out
