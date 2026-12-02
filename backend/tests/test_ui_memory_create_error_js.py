# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The memory create form's own failure messages, run as written.

``_create_modal.html`` answers a failed submit itself, in a banner beside
the fields, and holds the shared message bar back with
``data-meho-error-bar="off"``. That makes the banner the *only* thing the
operator is told, so what it says has to be right in sequence, not only
one failure at a time.

The hard case is this one: ``POST /ui/memory/create`` saves and **then**
answers, so a lost connection leaves the outcome unknown and the banner
warns the operator to check the list before retrying -- the slug is
optional and auto-generates, so a second Create makes a second entry. The
operator's text is still in the form, so they carry on typing, and the
body textarea posts a preview from inside the form on every keystroke.
Nothing about that preview may clear or replace the standing warning.

These tests run the **real handler**, lifted out of the template, against
a small fake document. A stand-in for its branching would pass whatever
the real code decided, which is the whole thing worth checking here.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser

import pytest

from meho_backplane.ui.paths import templates_dir

_TEMPLATE = templates_dir() / "memory" / "_create_modal.html"

#: Every handler the form has to wire, and the attribute that wires it.
#: These tests call the functions directly, so a function that is right
#: and simply never runs would pass all of them.
_WIRING = {
    "before-request": "memoryCreateBeforeRequest",
    "after-request": "memoryCreateAfterRequest",
    "response-error": "memoryCreateShowError",
    "send-error": "memoryCreateShowError",
    "timeout": "memoryCreateShowError",
}

requires_node = pytest.mark.skipif(
    shutil.which("node") is None and os.environ.get("MEHO_REQUIRE_NODE") != "1",
    reason="node not on PATH (set MEHO_REQUIRE_NODE=1 to force)",
)


class _ScriptBlockExtractor(HTMLParser):
    """Collect raw text from <script> blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_script = False
        self._current: list[str] = []
        self.blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: object) -> None:
        # ``attrs`` is unused: the handler block is found by name below,
        # not by an attribute on the tag.
        del attrs
        if tag.lower() == "script":
            self._in_script = True
            self._current = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            self.blocks.append("".join(self._current))
            self._in_script = False
            self._current = []

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._current.append(data)


def _handler_source() -> str:
    """The template's own script block, verbatim.

    Taken from the template rather than copied into the test, so the test
    cannot drift from the code it is about.
    """
    parser = _ScriptBlockExtractor()
    parser.feed(_TEMPLATE.read_text("utf-8"))
    for block in parser.blocks:
        if "memoryCreateShowError" in block:
            assert not re.search(r"\{\{|\{%|\{#", block), (
                "the handler block gained Jinja; it can no longer be run as written"
            )
            return block
    raise AssertionError("the create form's error handler is gone")


#: A document with just the parts the handler touches: a form carrying the
#: banner and its message span, and the body textarea that posts previews.
#: ``argv[2]`` is a JSON list of steps -- each ``{event, from}`` -- and the
#: driver reports the banner's text and visibility after each one.
_DRIVER = r"""
"use strict";
const vm = require("vm");

const handler = process.argv[1];
const steps = JSON.parse(process.argv[2]);

function makeEl(tag) {
  const classes = new Set();
  return {
    tagName: String(tag).toUpperCase(),
    attrs: {},
    textContent: "",
    children: [],
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    hasAttribute(k) { return k in this.attrs; },
    removeAttribute(k) { delete this.attrs[k]; },
    appendChild(c) { this.children.push(c); return c; },
    querySelector(sel) {
      const want = /^\[([a-z-]+)\]$/.exec(sel);
      if (!want) { return null; }
      const find = (node) => {
        for (const child of node.children) {
          if (child.hasAttribute(want[1])) { return child; }
          const deeper = find(child);
          if (deeper) { return deeper; }
        }
        return null;
      };
      return find(this);
    },
  };
}

const form = makeEl("form");
const banner = makeEl("div");
banner.setAttribute("data-create-error", "");
banner.classList.add("hidden");
const message = makeEl("span");
message.setAttribute("data-create-error-message", "");
banner.appendChild(message);
form.appendChild(banner);
const textarea = makeEl("textarea");
form.appendChild(textarea);

const sandbox = { window: {} };
vm.createContext(sandbox);
vm.runInContext(handler, sandbox);

// htmx's triggerEvent: camelCase first, then the hyphenated name. The
// hx-on:: attributes catch the second, so that is what the form sees.
function hyphenate(name) {
  return name.replace(/([a-z0-9])([A-Z])/g, "$1-$2").toLowerCase();
}

const seen = [];
for (const step of steps) {
  const elt = step.from === "preview" ? textarea : form;
  const event = {
    type: hyphenate(step.event),
    detail: { elt: elt, target: elt, xhr: { status: step.status || 0 } },
  };
  if (step.phase === "before") {
    sandbox.window.memoryCreateBeforeRequest(form, event);
  } else if (step.phase === "after") {
    event.detail.successful = step.ok !== false;
    sandbox.window.memoryCreateAfterRequest(form, event);
  } else {
    sandbox.window.memoryCreateShowError(form, event);
  }
  seen.push({ text: message.textContent, hidden: banner.classList.contains("hidden") });
}

process.stdout.write(JSON.stringify(seen));
"""


def _run(steps: list[dict[str, object]]) -> list[dict[str, object]]:
    node = shutil.which("node")
    assert node, "node is required here"
    done = subprocess.run(
        [node, "-e", _DRIVER, "--", _handler_source(), json.dumps(steps)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return list(json.loads(done.stdout))


_CREATE_LOST = {"event": "htmx:sendError", "from": "form", "status": 0}
_CREATE_500 = {"event": "htmx:responseError", "from": "form", "status": 500}
_PREVIEW_OK = {"event": "htmx:afterRequest", "from": "preview", "phase": "after"}
_PREVIEW_LOST = {"event": "htmx:sendError", "from": "preview", "status": 0}
_PREVIEW_SENT = {"event": "htmx:sendError", "from": "preview", "phase": "before"}


@requires_node
def test_a_lost_create_warns_about_a_save_it_cannot_confirm() -> None:
    """The save runs before the answer, so the memory may well exist."""
    (after,) = _run([_CREATE_LOST])

    assert not after["hidden"]
    assert "may or may not have been created" in str(after["text"])
    assert "Check the memory list" in str(after["text"])


@requires_node
def test_a_later_failed_preview_does_not_talk_over_that_warning() -> None:
    """The sequence that matters: Create fails, the operator keeps typing.

    Their text is still in the form, so they do keep typing, and each
    keystroke posts a preview that fails the same way. The warning about
    the unconfirmed save has to stay in front of them -- it is what stops
    a second Create writing a second entry.
    """
    warned, after_preview = _run([_CREATE_LOST, _PREVIEW_LOST])

    assert "Check the memory list" in str(warned["text"])
    assert after_preview["text"] == warned["text"], (
        "a failed preview replaced the warning about the unconfirmed save"
    )
    assert not after_preview["hidden"]


@requires_node
def test_typing_again_does_not_quietly_clear_the_warning() -> None:
    """Every keystroke sends a preview, and that fires before-request.

    Clearing the banner there would wipe the warning with no failure at
    all -- quieter than the case above and the same loss.
    """
    warned, after_typing = _run([_CREATE_LOST, _PREVIEW_SENT])

    assert "Check the memory list" in str(warned["text"])
    assert not after_typing["hidden"], "typing again hid the unconfirmed-save warning"
    assert after_typing["text"] == warned["text"]


@requires_node
def test_a_failed_preview_on_its_own_describes_only_the_preview() -> None:
    """With no Create behind it, the preview says what it is and no more.

    In particular it claims nothing about saving: before a Create there is
    nothing to report, and after an unconfirmed one it would be a guess.
    """
    (after,) = _run([_PREVIEW_LOST])

    text = str(after["text"])
    assert "preview could not be updated" in text
    assert "Create again" not in text, "a failed preview tells them to retry a submit"
    assert "saved" not in text, "a failed preview makes a claim about saving"


@requires_node
def test_a_new_create_attempt_clears_the_old_warning() -> None:
    """Otherwise the warning outlives the thing it was about."""
    _warned, after_resubmit = _run(
        [_CREATE_LOST, {"event": "htmx:sendError", "from": "form", "phase": "before"}]
    )

    assert after_resubmit["hidden"], "the banner survived a fresh submit"


@requires_node
def test_an_answered_failure_does_not_leave_the_outcome_unknown() -> None:
    """A 422 means the server answered: a later preview may speak again."""
    _validation, after_preview = _run(
        [
            {"event": "htmx:responseError", "from": "form", "status": 422},
            _PREVIEW_LOST,
        ]
    )

    assert "preview could not be updated" in str(after_preview["text"])


@requires_node
def test_a_500_is_not_proof_that_nothing_was_saved() -> None:
    """``remember`` commits and *then* answers, so a 5xx can follow a save.

    The create commits in ``memory/revisions.py``; an audit write failing
    after that still returns 500. Reporting it as "no changes were saved"
    sends the operator to make a second entry. A 4xx is different and
    stays as it was -- the CSRF 403 is refused before the route runs and
    a 422 fails validation before the write.
    """
    (after,) = _run([_CREATE_500])

    text = str(after["text"])
    assert "No changes were saved" not in text
    assert "may or may not have been created" in text
    assert "Check the memory list" in text


@requires_node
def test_the_500_warning_also_survives_a_later_preview() -> None:
    """Same reason as the lost connection: it is what stops a duplicate."""
    warned, after_preview = _run([_CREATE_500, _PREVIEW_LOST])

    assert after_preview["text"] == warned["text"]
    assert not after_preview["hidden"]


@requires_node
def test_a_recovered_preview_takes_its_own_message_down() -> None:
    """The successful answer swaps the preview, which is outside the banner.

    Without this the operator reads a fresh preview beside a message
    saying the preview could not be updated.
    """
    failed, recovered = _run([_PREVIEW_LOST, _PREVIEW_OK])

    assert "preview could not be updated" in str(failed["text"])
    assert recovered["hidden"], "the preview error outlived the preview recovering"


@requires_node
def test_a_recovered_preview_leaves_the_create_warning_standing() -> None:
    """The preview knows nothing about whether the memory was created."""
    _warned, _failed, after = _run([_CREATE_LOST, _PREVIEW_LOST, _PREVIEW_OK])

    assert not after["hidden"], "a recovered preview cleared the unconfirmed-save warning"
    assert "Check the memory list" in str(after["text"])


@requires_node
def test_a_successful_submit_clears_everything() -> None:
    """Nothing is unconfirmed once the submit has actually answered."""
    _warned, after = _run(
        [_CREATE_LOST, {"event": "htmx:afterRequest", "from": "form", "phase": "after"}]
    )

    assert after["hidden"]


@pytest.mark.parametrize(("event", "handler"), sorted(_WIRING.items()))
def test_the_form_actually_wires_each_handler(event: str, handler: str) -> None:
    """No node needed, and nothing else here would notice.

    Every other test in this file calls the handlers directly, so one of
    them could be exactly right and never run. This is the half that says
    it runs.
    """
    markup = _TEMPLATE.read_text("utf-8")
    wiring = f'hx-on::{event}="window.{handler}(this, event)"'
    assert wiring in markup, f"the form no longer wires {event} to {handler}"
