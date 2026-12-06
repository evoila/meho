# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``static/src/app/review-bulk-confirm.js``.

The "not confirmed" table of the connector review drawer has a tick box per
group, a "select all" box and one button. The script names the totals of the
ticked groups on the button, switches the button off while nothing is ticked,
and ticks or clears every group from "select all".

No JS test runner ships in this repo. These tests run the real script with
``node``, a fake ``document.body`` and synthetic ``change`` events. They
always run: without ``node`` on the PATH each test fails with one sentence
that says so. In CI the Python unit shards install node.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from meho_backplane.ui.paths import static_src_dir

_SCRIPT = static_src_dir() / "app" / "review-bulk-confirm.js"

_NO_NODE = "node is not on the PATH: install Node.js to run the console script tests."

# Loads the script, builds a form with one box per entry of ``ops`` (ticked
# per ``ticked``), then sends one change event from ``source``: "all" (the
# "select all" box, set to ``all``), a box index, "line" (the box of the
# operations in no group), or "outside". ``line`` is null (no such line) or
# [operations, ticked]. The answer is [returned, button text, button
# disabled, select-all checked, ticked, line ticked].
_DRIVER = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const [ops, ticked, source, allValue, lineSpec] = JSON.parse(process.argv[2]);
let listener = null;
const window = {};
const body = { addEventListener: (name, fn) => { if (name === "change") listener = fn; } };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), { document: { body }, window });
const button = { textContent: "", disabled: true };
let form = null;
const box = (count, checked) => ({
  checked, getAttribute: (name) => (name === "data-ops" ? String(count) : null),
  matches: () => false, closest: (sel) => (sel === "[data-bulk-confirm]" ? form : null),
});
const boxes = ops.map((count, i) => box(count, ticked[i]));
const line = lineSpec === null ? null : box(lineSpec[0], lineSpec[1]);
const all = { checked: allValue, matches: (sel) => sel === "[data-bulk-select-all]",
              closest: (sel) => (sel === "[data-bulk-confirm]" ? form : null) };
form = { querySelectorAll: (sel) => (sel === 'input[name="group"]' ? boxes : []),
         querySelector: (sel) => (sel === "[data-bulk-confirm-button]" ? button
                                  : sel === "[data-bulk-select-all]" ? all
                                  : sel === 'input[name="ungrouped"]' ? line : null) };
const outside = { matches: () => false, closest: () => null };
const target = source === "all" ? all : source === "outside" ? outside
  : source === "line" ? line : boxes[source];
const returned = listener({ target });
process.stdout.write(JSON.stringify([returned, button.textContent, button.disabled, all.checked,
                                     boxes.map((b) => b.checked), line && line.checked]));
"""


def _run(
    ops: list[int],
    ticked: list[bool],
    source: object,
    all_value: bool = False,
    line: tuple[int, bool] | None = None,
) -> list[object]:
    node = shutil.which("node")
    if node is None:
        pytest.fail(_NO_NODE, pytrace=False)
    result = subprocess.run(
        [node, "-e", _DRIVER, str(_SCRIPT), json.dumps([ops, ticked, source, all_value, line])],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    answer: list[object] = json.loads(result.stdout)
    return answer


def test_the_button_names_the_totals_of_the_ticked_groups() -> None:
    answer = _run([3, 5, 1], [True, False, True], 0)

    assert answer == [
        [2, 4],
        "Confirm 2 groups (4 operations) as suggested",
        False,
        False,
        [True, False, True],
        None,
    ]


def test_select_all_ticks_every_group_and_names_the_totals() -> None:
    answer = _run([3, 5, 1], [False, True, False], "all", True)

    assert answer[1:] == [
        "Confirm 3 groups (9 operations) as suggested",
        False,
        True,
        [True, True, True],
        None,
    ]


def test_clearing_select_all_clears_every_group_and_switches_the_button_off() -> None:
    answer = _run([3, 5], [True, True], "all", False)

    assert answer[1:] == [
        "Confirm 0 groups (0 operations) as suggested",
        True,
        False,
        [False, False],
        None,
    ]


def test_one_group_with_one_operation_is_named_in_the_singular() -> None:
    answer = _run([1, 4], [True, False], 0)

    assert answer[1] == "Confirm 1 group (1 operation) as suggested"


def test_ticking_the_last_group_ticks_select_all() -> None:
    answer = _run([2, 2], [True, True], 1)

    assert answer[3] is True


def test_a_change_outside_the_table_is_left_alone() -> None:
    answer = _run([2], [True], "outside")

    assert answer == [None, "", True, False, [True], None]


def test_the_line_in_no_group_alone_names_its_operations() -> None:
    answer = _run([3], [False], "line", line=(5, True))

    assert answer[1:] == [
        "Confirm the operations in no group (5 operations) as suggested",
        False,
        False,
        [False],
        True,
    ]


def test_a_group_and_the_line_in_no_group_are_named_together() -> None:
    answer = _run([3, 2], [True, True], "line", line=(1, True))

    assert answer[1:] == [
        "Confirm 2 groups and the operations in no group (6 operations) as suggested",
        False,
        True,
        [True, True],
        True,
    ]


def test_select_all_also_ticks_the_line_in_no_group() -> None:
    answer = _run([3], [False], "all", True, line=(4, False))

    assert answer[1] == "Confirm 1 group and the operations in no group (7 operations) as suggested"
    assert answer[5] is True
