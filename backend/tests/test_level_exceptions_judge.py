# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The judge of the level exception lists (``scripts/ci/level_exceptions_judge.py``).

Each test writes a base file and a head file by hand and checks the exit
code and what the judge prints. The file has no database and no connector.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "level_exceptions_judge.py"
_spec = importlib.util.spec_from_file_location("level_exceptions_judge_script", _SCRIPT)
assert _spec is not None and _spec.loader is not None
judge_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(judge_module)

_PROBE = {"connector_id": "targets-registry-1.x", "op_id": "targets.probe", "list": "AS_ON_MAIN"}
_MOVE = {**_PROBE, "list": "MOVES_WITH_SWITCH"}
_RELOAD = {"connector_id": "bind9-ssh-9.x", "op_id": "bind9.config.reload", "list": "AS_ON_MAIN"}


def _judge(tmp_path: Path, base: list[dict[str, str]], head: list[dict[str, str]]) -> int:
    (tmp_path / "base.json").write_text(json.dumps(base), encoding="utf-8")
    (tmp_path / "head.json").write_text(json.dumps(head), encoding="utf-8")
    return int(
        judge_module.main(["--judge", str(tmp_path / "base.json"), str(tmp_path / "head.json")])
    )


def test_the_same_members_pass(tmp_path: Path) -> None:
    assert _judge(tmp_path, [_PROBE, _MOVE], [_PROBE, _MOVE]) == 0


def test_a_removal_passes(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    assert _judge(tmp_path, [_PROBE, _MOVE], [_PROBE]) == 0
    assert "0 member(s) added, 1 removed" in capfd.readouterr().out


def test_a_swap_fails_and_names_the_added_member(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    assert _judge(tmp_path, [_PROBE, _MOVE], [_PROBE, _RELOAD | {"list": "MOVES_WITH_SWITCH"}]) == 1
    out = capfd.readouterr().out
    assert "bind9.config.reload (bind9-ssh-9.x): added to MOVES_WITH_SWITCH" in out
    assert "1 member(s) added, 1 removed" in out


@pytest.mark.parametrize(
    "added",
    [
        _RELOAD,
        {**_PROBE, "connector_id": "targets-registry-2.x"},
        {**_PROBE, "list": "NO_BLAST_RADIUS_PREVIEW_YET"},
    ],
    ids=["new-operation", "same-op-other-version", "same-op-other-list"],
)
def test_any_added_member_fails(tmp_path: Path, added: dict[str, str]) -> None:
    assert _judge(tmp_path, [_PROBE], [_PROBE, added]) == 1


def test_the_member_file_of_the_repo_reads(tmp_path: Path) -> None:
    members = Path(__file__).parent / "snapshots" / "level_exceptions.json"
    assert judge_module.judge(members, members) == 0
