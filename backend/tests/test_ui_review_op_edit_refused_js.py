# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``static/src/app/review-op-edit-refused.js``.

A refused edit in the connector review drawer answers with the "Edit
rejected" panel, status 400 or 403 and the ``Meho-Review-Edit-Refused``
header. htmx 2.0.9 does not swap an error answer, so the script turns the
swap on for exactly that answer, to a request sent by an edit form, and puts
the panel into the row's error slot.

No JS test runner ships in this repo. When ``node`` is on the PATH, these
tests run the real script with a fake ``document.body`` and call its
``htmx:beforeSwap`` listener with synthetic events.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from meho_backplane.ui.paths import static_src_dir
from meho_backplane.ui.routes.connectors.review_drawer import REVIEW_EDIT_REFUSED_HEADER

_SCRIPT = static_src_dir() / "app" / "review-op-edit-refused.js"

requires_node = pytest.mark.skipif(
    shutil.which("node") is None and os.environ.get("MEHO_REQUIRE_NODE") != "1",
    reason="node not on PATH (set MEHO_REQUIRE_NODE=1 to force)",
)

# Loads the script, then calls the listener once per case. A case is
# [status, headers, fromEditForm]; the answer is
# [returned, shouldSwap, isError, targetIsSlot, swapOverride, shownLevel,
# resets]. The row's edit form holds a risk-level <select> drawn with
# "destructive" that shows "caution", the level the admin picked; its
# ``reset()`` puts the select back to the drawn option, as a browser does.
_DRIVER = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const cases = JSON.parse(process.argv[2]);
let listener = null;
const window = {};
const body = { addEventListener: (name, fn) => { if (name === "htmx:beforeSwap") listener = fn; } };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), { document: { body }, window });
const out = cases.map(([status, headers, fromEditForm]) => {
  const lower = {};
  for (const [k, v] of Object.entries(headers)) lower[k.toLowerCase()] = v;
  const xhr = { status, getResponseHeader: (name) => lower[name.toLowerCase()] ?? null };
  const slot = { slot: true };
  const select = { drawn: "destructive", value: "caution" };
  let resets = 0;
  const form = { reset: () => { resets += 1; select.value = select.drawn; },
                 closest: (sel) => (fromEditForm && sel === "[data-review-op-edit]" ? form
                                    : sel === "[data-review-op-row]" ? row : null) };
  const row = { querySelector: (sel) => (sel === "[data-review-op-error]" ? slot : null),
                querySelectorAll: (sel) => (sel === "[data-review-op-edit]" ? [form] : []) };
  const oldTarget = { old: true };
  const detail = { xhr, requestConfig: { elt: form }, target: oldTarget,
                   shouldSwap: false, isError: true, swapOverride: null };
  const returned = listener({ detail });
  return [returned, detail.shouldSwap, detail.isError, detail.target === slot, detail.swapOverride,
          select.value, resets];
});
process.stdout.write(JSON.stringify(out));
"""

_HTML = {"content-type": "text/html; charset=utf-8"}
_REFUSED = {**_HTML, REVIEW_EDIT_REFUSED_HEADER: "1"}


def _run(cases: list[tuple[int, dict[str, str], bool]]) -> list[list[object]]:
    result = subprocess.run(
        ["node", "-e", _DRIVER, str(_SCRIPT), json.dumps(cases)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    answer: list[list[object]] = json.loads(result.stdout)
    return answer


@requires_node
@pytest.mark.parametrize("status", [400, 403])
def test_a_refused_edit_is_swapped_into_the_row_slot(status: int) -> None:
    (answer,) = _run([(status, _REFUSED, True)])

    assert answer[:5] == [True, True, False, True, "innerHTML"]


@requires_node
@pytest.mark.parametrize("status", [400, 403])
def test_a_refused_edit_shows_the_stored_level_again(status: int) -> None:
    """The refused edit did not land, so the select shows the drawn level."""
    (answer,) = _run([(status, _REFUSED, True)])

    _returned, _swap, _error, target_is_slot, _override, shown_level, resets = answer
    assert target_is_slot is True
    assert shown_level == "destructive"
    assert resets == 1


@requires_node
@pytest.mark.parametrize(
    "case",
    [
        (403, _HTML, True),
        (403, {"content-type": "application/json", REVIEW_EDIT_REFUSED_HEADER: "1"}, True),
        (404, _REFUSED, True),
        (500, _HTML, True),
        (403, _REFUSED, False),
    ],
    ids=["no-header", "json", "other-status", "server-error", "not-an-edit-form"],
)
def test_every_other_error_answer_is_left_alone(case: tuple[int, dict[str, str], bool]) -> None:
    (answer,) = _run([case])

    assert answer == [False, False, True, False, None, "caution", 0]
