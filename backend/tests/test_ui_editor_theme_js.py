# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The CodeMirror editors follow the console's theme.

The knowledge editor and the runbook step editor are CodeMirror 6 views.
CodeMirror uses its light colours for the caret, gutter, selection, search
panel and Markdown syntax unless it is told that the page is dark. On the
dark console that left a black caret, a light gutter, a light selection
behind light text, and Markdown marks and URLs at 1.2-1.7:1.
``static/src/app/editor-theme.js`` gives each editor the console's colours,
tells CodeMirror whether the page is dark, and keeps that answer current
when the theme switch or the computer's setting changes.

No JS test runner ships in this repo. When ``node`` is on the PATH, the
behaviour tests run the real script with a fake ``CM`` and a fake page.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.ui.paths import static_src_dir, templates_dir

_SCRIPT = static_src_dir() / "app" / "editor-theme.js"
_BUNDLE = "/ui/static/src/vendor/codemirror-bundle.min.js"
_HELPER = "/ui/static/src/app/editor-theme.js"

requires_node = pytest.mark.skipif(
    shutil.which("node") is None and os.environ.get("MEHO_REQUIRE_NODE") != "1",
    reason="node not on PATH (set MEHO_REQUIRE_NODE=1 to force)",
)

# A fake CodeMirror that records what the script asks for, and a fake page
# whose color-scheme the driver sets. Steps (argv[3]):
#   ["scheme", "dark"|"light"]  set the page's color-scheme
#   ["make"]                    mehoEditorTheme(CM), new view, follow(view)
#   ["switch"]                  the theme switch changed data-theme
#   ["computer"]                the computer's setting changed
#   ["detach", i]               view i's element left the page
# The fake page lists its ``.cm-editor`` elements, and ``findFromDOM`` gives
# the view of one, as CodeMirror's does. The driver prints the extensions of
# each made editor and every dispatch.
_DRIVER = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const steps = JSON.parse(process.argv[3]);

let scheme = "light";
let observer = null;
let mediaListener = null;
const dispatched = [];
const made = [];
const page = [];  // the .cm-editor elements on the page

const CM = {
  EditorView: {
    theme: (spec) => ({ theme: Object.keys(spec) }),
    darkTheme: { of: (v) => ({ darkTheme: v }) },
    findFromDOM: (el) => el.view || null,
  },
  Compartment: class {
    constructor() { this.id = Math.random(); }
    of(ext) { return { slot: ext }; }
    reconfigure(ext) { return { reconfigure: ext }; }
  },
};
const documentElement = { tag: "html" };
const window = {
  getComputedStyle: (el) => ({ colorScheme: el === documentElement ? scheme : "normal" }),
  MutationObserver: class {
    constructor(cb) { this.cb = cb; observer = this; }
    observe(target, opts) { this.target = target; this.opts = opts; }
  },
  matchMedia: (q) => ({
    media: q,
    addEventListener: (ev, fn) => { mediaListener = { ev, fn, q }; },
  }),
};
const document = {
  documentElement,
  querySelectorAll: (sel) => (sel === ".cm-editor" ? page.slice() : []),
};
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, Object, Math });

for (const step of steps) {
  if (step[0] === "scheme") scheme = step[1];
  if (step[0] === "make") {
    const look = window.mehoEditorTheme(CM);
    const i = made.length;
    const view = { dispatch: (tr) => dispatched.push({ view: i, tr }) };
    view.dom = { view };
    page.push(view.dom);
    look.follow(view);
    made.push({ extensions: look.extensions, view });
  }
  if (step[0] === "switch") observer.cb([]);
  if (step[0] === "computer") mediaListener.fn({});
  if (step[0] === "detach") page.splice(page.indexOf(made[step[1]].view.dom), 1);
}
process.stdout.write(JSON.stringify({
  made: made.map((m) => m.extensions),
  dispatched,
  observed: observer && { target: observer.target === documentElement, opts: observer.opts },
  media: mediaListener && { ev: mediaListener.ev, q: mediaListener.q },
}));
"""


def _run(steps: list[list[Any]], tmp_path: Path) -> dict[str, Any]:
    driver = tmp_path / "editor-theme-driver.js"
    driver.write_text(_DRIVER, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(driver), str(_SCRIPT), json.dumps(steps)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert isinstance(result, dict)
    return result


def _slot(extensions: list[Any]) -> list[Any]:
    slots = [e["slot"] for e in extensions if isinstance(e, dict) and "slot" in e]
    assert len(slots) == 1, extensions
    return list(slots[0])


@requires_node
def test_an_editor_on_a_light_page_keeps_codemirror_light(tmp_path: Path) -> None:
    result = _run([["scheme", "light"], ["make"]], tmp_path)
    slot = _slot(result["made"][0])
    assert slot == [{"darkTheme": False}]


@requires_node
def test_an_editor_on_a_dark_page_is_dark_with_readable_syntax(tmp_path: Path) -> None:
    """Dark tells CodeMirror (caret, panels, tooltips) and adds the rule that
    gives the Markdown highlight spans the editor's text colour."""
    result = _run([["scheme", "dark"], ["make"]], tmp_path)
    slot = _slot(result["made"][0])
    assert slot[0] == {"darkTheme": True}
    assert slot[1] == {"theme": ['.cm-line span:not([class*="cm-"])']}


@requires_node
def test_every_editor_gets_the_console_colours(tmp_path: Path) -> None:
    result = _run([["make"]], tmp_path)
    themes = [e["theme"] for e in result["made"][0] if isinstance(e, dict) and "theme" in e]
    assert len(themes) == 1
    for selector in (
        ".cm-gutters",
        ".cm-activeLine",
        ".cm-activeLineGutter",
        ".cm-cursor",
        ".cm-selectionBackground",
        "&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground",
    ):
        assert selector in themes[0], selector


@requires_node
@pytest.mark.parametrize("trigger", ["switch", "computer"])
def test_an_open_editor_follows_a_theme_change(trigger: str, tmp_path: Path) -> None:
    """The switch changes data-theme; the computer's setting changes the
    media query. Either way an open editor is reconfigured once, and again
    when the theme goes back."""
    result = _run(
        [
            ["scheme", "light"],
            ["make"],
            ["scheme", "dark"],
            [trigger],
            [trigger],
            ["scheme", "light"],
            [trigger],
        ],
        tmp_path,
    )
    effects = [d["tr"]["effects"]["reconfigure"] for d in result["dispatched"]]
    assert len(effects) == 2, "one dispatch per real change, none for a repeat"
    assert effects[0][0] == {"darkTheme": True} and len(effects[0]) == 2
    assert effects[1] == [{"darkTheme": False}]


@requires_node
def test_the_script_listens_to_the_switch_and_the_computer(tmp_path: Path) -> None:
    result = _run([], tmp_path)
    assert result["observed"] == {
        "target": True,
        "opts": {"attributes": True, "attributeFilter": ["data-theme"]},
    }
    assert result["media"] == {"ev": "change", "q": "(prefers-color-scheme: dark)"}


@requires_node
def test_an_editor_that_left_the_page_is_not_touched(tmp_path: Path) -> None:
    """The runbook editor removes a step's editor with the step."""
    result = _run(
        [["scheme", "light"], ["make"], ["make"], ["detach", 0], ["scheme", "dark"], ["switch"]],
        tmp_path,
    )
    assert [d["view"] for d in result["dispatched"]] == [1]


# The case from the review: a runbook with one editor open while 50 steps
# are added and removed, and no theme change in between. The script must
# not keep the removed editors alive. The driver keeps a WeakRef to each
# removed view, drops every other reference, runs node's garbage collector
# and counts the views still alive.
_GC_DRIVER = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const page = [];
const CM = {
  EditorView: {
    theme: (spec) => ({ theme: Object.keys(spec) }),
    darkTheme: { of: (v) => ({ darkTheme: v }) },
    findFromDOM: (el) => el.view || null,
  },
  Compartment: class {
    of(e) { return { slot: e }; }
    reconfigure(e) { return { reconfigure: e }; }
  },
};
const documentElement = {};
const window = {
  getComputedStyle: () => ({ colorScheme: "light" }),
  MutationObserver: class { constructor() {} observe() {} },
  matchMedia: () => ({ addEventListener: () => {} }),
};
const document = {
  documentElement,
  querySelectorAll: (sel) => (sel === ".cm-editor" ? page.slice() : []),
};
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, Object, Math });

function editor() {
  const look = window.mehoEditorTheme(CM);
  const view = { dispatch: () => {}, doc: new Array(10000).fill("x") };
  view.dom = { view };
  page.push(view.dom);
  look.follow(view);
  return view;
}

const active = editor();
const removed = [];
for (let i = 0; i < 50; i++) {
  const view = editor();
  removed.push(new WeakRef(view));
  page.splice(page.indexOf(view.dom), 1);  // the step is removed
}

(async () => {
  for (let i = 0; i < 3; i++) {
    await new Promise((r) => setTimeout(r, 0));
    global.gc();
  }
  const alive = removed.filter((w) => w.deref() !== undefined).length;
  process.stdout.write(JSON.stringify({ alive, active: !!active }));
})();
"""


@requires_node
def test_removed_editors_are_released_while_the_theme_stays_the_same(tmp_path: Path) -> None:
    """The script keeps no list of editors: what it knows about each one is
    in a WeakMap, and it finds the editors on the page when the theme
    changes. So 50 removed runbook steps are freed although the theme never
    changed, while the open editor stays."""
    driver = tmp_path / "editor-theme-gc.js"
    driver.write_text(_GC_DRIVER, encoding="utf-8")
    proc = subprocess.run(
        ["node", "--expose-gc", str(driver), str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result == {"alive": 0, "active": True}


def _editor_templates() -> list[Path]:
    return [
        p
        for p in templates_dir().rglob("*.html")
        if f'src="{_BUNDLE}"' in p.read_text(encoding="utf-8")
    ]


def test_both_editors_are_found() -> None:
    names = sorted(p.relative_to(templates_dir()).as_posix() for p in _editor_templates())
    assert names == ["kb/index.html", "runbooks/editor.html"]


@pytest.mark.parametrize(
    "template", _editor_templates(), ids=lambda p: p.relative_to(templates_dir()).as_posix()
)
def test_every_page_with_an_editor_loads_the_theme_after_the_bundle(template: Path) -> None:
    """A page that loads CodeMirror and not the helper has light editors on
    a dark page; one that loads the helper before the bundle is fine too
    (the helper reads ``CM`` only when an editor is made), but in order is
    the rule the two pages follow."""
    text = template.read_text(encoding="utf-8")
    helper = re.search(rf'<script src="{re.escape(_HELPER)}" defer></script>', text)
    assert helper, f"{template.name} does not load editor-theme.js"
    assert text.index(f'src="{_BUNDLE}"') < helper.start()


@pytest.mark.parametrize(
    "template", _editor_templates(), ids=lambda p: p.relative_to(templates_dir()).as_posix()
)
def test_every_editor_takes_the_theme(template: Path) -> None:
    """Each ``new CM.EditorView`` passes the helper's extensions and follows."""
    text = template.read_text(encoding="utf-8")
    views = text.count("new CM.EditorView(")
    assert views >= 1
    assert text.count("window.mehoEditorTheme(CM)") == views
    assert text.count("look ? look.extensions : []") == views
    assert text.count("look.follow(") == views
