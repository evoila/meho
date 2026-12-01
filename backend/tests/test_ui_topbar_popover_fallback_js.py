# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The top bar's menus work in browsers without native popovers.

The shared top bar opens its user menu with ``<button popovertarget>`` and
a ``[popover]`` panel. Chrome 114 and Safari 17 were the first browsers to
support that; the console supports Chrome 111 and Safari 16.4. There, the
closed panel is never hidden and the button does nothing.
``static/src/app/topbar-popover-fallback.js`` fills the gap, and
``styles.css`` hides the closed panels.

No JS test runner ships in this repo. When ``node`` is on the PATH, these
tests run the real script with a fake ``document``: once as a browser
without popovers (open, close, Escape, a click outside), and once as a
browser with them (the script must do nothing).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import pytest

from meho_backplane.ui.paths import static_src_dir, templates_dir

_SCRIPT = static_src_dir() / "app" / "topbar-popover-fallback.js"

requires_node = pytest.mark.skipif(
    shutil.which("node") is None and os.environ.get("MEHO_REQUIRE_NODE") != "1",
    reason="node not on PATH (set MEHO_REQUIRE_NODE=1 to force)",
)

# A fake page with one bar: the user button, its panel, a link in the panel
# and the page body. ``argv[2]`` says whether the browser has popovers.
# Each step clicks an element or presses a key; after each step the driver
# records [panel open, aria-expanded, click default prevented, focused id].
_DRIVER = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const hasPopover = process.argv[2] === "yes";
const steps = JSON.parse(process.argv[3]);

class ClassList {
  constructor() { this.set = new Set(); }
  add(c) { this.set.add(c); }
  remove(c) { this.set.delete(c); }
  contains(c) { return this.set.has(c); }
}
let focused = null;
class El {
  constructor(id, parent, attrs) {
    this.id = id; this.parent = parent; this.attrs = Object.assign({}, attrs || {});
    this.classList = new ClassList();
  }
  getAttribute(n) { return n in this.attrs ? this.attrs[n] : null; }
  setAttribute(n, v) { this.attrs[n] = String(v); }
  closest(sel) {
    const want = sel === "[popovertarget]" ? "popovertarget" : null;
    for (let el = this; el; el = el.parent) {
      if (want && el.getAttribute(want) !== null) return el;
    }
    return null;
  }
  contains(other) {
    for (let el = other; el; el = el.parent) { if (el === this) return true; }
    return false;
  }
  focus() { focused = this.id; }
}
const html = new El("html", null);
const body = new El("body", html);
const button = new El("user-button", body, { popovertarget: "meho-topbar-user" });
const label = new El("user-name", button);
const panel = new El("meho-topbar-user", body, { popover: "" });
const link = new El("sign-out", panel);
const byId = { "meho-topbar-user": panel };
const listeners = {};
const document = {
  documentElement: html,
  getElementById: (id) => byId[id] || null,
  querySelectorAll: (sel) => (sel === "[popovertarget]" ? [button] : []),
  addEventListener: (name, fn) => { (listeners[name] = listeners[name] || []).push(fn); },
};
function HTMLElement() {}
if (hasPopover) HTMLElement.prototype.popover = null;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), { document, HTMLElement });
const initialExpanded = button.getAttribute("aria-expanded");

const els = { button, label, panel, link, body };
const out = steps.map((step) => {
  const event = { defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
  if (step.click) {
    event.target = els[step.click];
    (listeners.click || []).forEach((fn) => fn(event));
  } else {
    event.key = step.key;
    (listeners.keydown || []).forEach((fn) => fn(event));
  }
  return [panel.classList.contains("meho-popover-open"), button.getAttribute("aria-expanded"),
          event.defaultPrevented, focused];
});
process.stdout.write(JSON.stringify({
  marked: html.classList.contains("meho-no-popover"),
  listeners: Object.keys(listeners).sort(),
  initialExpanded,
  steps: out,
}));
"""


def _run(has_popover: bool, steps: list[dict[str, str]]) -> dict[str, object]:
    result = subprocess.run(
        [
            "node",
            "-e",
            _DRIVER,
            str(_SCRIPT),
            "yes" if has_popover else "no",
            json.dumps(steps),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(result.stdout)


@requires_node
def test_without_popovers_the_name_opens_and_closes_the_menu() -> None:
    run = _run(
        False,
        [
            {"click": "label"},  # a click on the name inside the button
            {"click": "button"},  # a second click
            {"click": "button"},
            {"click": "link"},  # a click inside the open panel keeps it open
        ],
    )
    assert run["marked"] is True
    assert run["initialExpanded"] == "false"
    assert run["steps"] == [
        [True, "true", True, None],
        [False, "false", True, None],
        [True, "true", True, None],
        [True, "true", False, None],
    ]


@requires_node
def test_without_popovers_escape_closes_and_returns_focus() -> None:
    run = _run(False, [{"click": "button"}, {"key": "Escape"}, {"key": "Escape"}])
    assert run["steps"] == [
        [True, "true", True, None],
        [False, "false", False, "user-button"],
        [False, "false", False, "user-button"],
    ]


@requires_node
def test_without_popovers_a_click_outside_closes_the_menu() -> None:
    run = _run(False, [{"click": "button"}, {"click": "body"}])
    assert run["steps"] == [
        [True, "true", True, None],
        [False, "false", False, None],
    ]


@requires_node
def test_with_popovers_the_script_does_nothing() -> None:
    """Native popovers already work: the script must not take the clicks."""
    run = _run(True, [{"click": "button"}, {"key": "Escape"}])
    assert run["marked"] is False
    assert run["listeners"] == []
    assert run["initialExpanded"] is None
    assert run["steps"] == [[False, None, False, None], [False, None, False, None]]


def test_base_template_loads_the_fallback_on_every_console_page() -> None:
    base = (templates_dir() / "base.html").read_text(encoding="utf-8")
    assert '<script src="/ui/static/src/app/topbar-popover-fallback.js" defer></script>' in base


def test_styles_hide_closed_panels_without_popovers() -> None:
    """Closed panels stay hidden in a browser that cannot hide them itself.

    The ``@supports`` rule covers the moments before the script runs; the
    ``html.meho-no-popover`` rules are what the script drives.
    """
    css = (static_src_dir() / "styles.css").read_text(encoding="utf-8")
    supports = re.search(
        r"@supports not selector\(:popover-open\)\s*\{\s*"
        r"\.meho-topbar__panel:not\(\.meho-popover-open\)\s*\{\s*display: none;",
        css,
    )
    assert supports is not None
    assert re.search(
        r"html\.meho-no-popover \.meho-topbar__panel:not\(\.meho-popover-open\)\s*"
        r"\{\s*display: none;",
        css,
    )
    assert re.search(
        r"html\.meho-no-popover \.meho-topbar__panel\.meho-popover-open\s*\{\s*display: block;",
        css,
    )
