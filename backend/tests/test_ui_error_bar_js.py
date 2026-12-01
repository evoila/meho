# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One failed request, one message -- proved against the real script.

A form that answers a failed submit itself must keep the shared message
bar out of the way, or the operator reads two things about one failure.
The markup tests next door check that the form carries
``data-meho-error-bar="off"``; this one checks that the attribute does
what it is there for, by running the shared bar's own script.

**Why this is not obvious.** htmx dispatches an error *twice*. Its
``triggerEvent`` sends the camelCase ``htmx:responseError`` first, and
then, only if that one was not cancelled, a **separate** event object
named ``htmx:response-error``:

    let o = e.dispatchEvent(r);            // camelCase, first
    const i = Bt(t);                       // the hyphenated name
    if (o && i !== t) {
      const s = Xt(i, r.detail);           // a new event object
      o = o && e.dispatchEvent(s);
    }

An ``hx-on::`` attribute can only name the hyphenated one -- HTML
lowercases attribute names, so the camelCase spelling cannot be written
as an attribute at all. So a form cancelling its ``hx-on::response-error``
cancels the *second* event, long after the bar has acted on the first.
That is a real failure this repo shipped for one commit, and no markup
test can see it. The attribute is read off the requesting element and
needs no event, which is why it is the opt-out that works here.

No JS test runner ships in this repo. When ``node`` is on the PATH these
tests run the real ``meho-error-bar.js`` against a small fake document
and the same two dispatches htmx makes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest
from meho_ui.shell import error_bar_script_path

requires_node = pytest.mark.skipif(
    shutil.which("node") is None and os.environ.get("MEHO_REQUIRE_NODE") != "1",
    reason="node not on PATH (set MEHO_REQUIRE_NODE=1 to force)",
)

#: A fake document with just enough of the DOM for the bar: a body, one
#: form standing in for the memory create form, and event dispatch that
#: bubbles to the document. ``argv[2]`` says whether the form carries the
#: opt-out (the args after ``--``; ``node -e`` puts no script path in
#: ``argv``). The driver fires the two events htmx fires, in htmx's order
#: and with htmx's rule that the second is skipped when the first is
#: cancelled, then reports how many messages the page ended up with.
_DRIVER = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");

// ``node -e`` puts no script path in argv, so the args after ``--``
// start at index 1, not 2.
const scriptPath = process.argv[1];
const optedOut = process.argv[2] === "true";
// The camelCase name htmx dispatches first, e.g. "htmx:sendError".
const eventName = process.argv[3] || "htmx:responseError";
const status = Number(process.argv[4] || "422");
// "form" = the submit; "preview" = the body textarea, which posts a
// preview from inside the form on every keystroke.
const from = process.argv[5] || "form";

let nextId = 0;
function makeEl(tag) {
  return {
    tagName: String(tag).toUpperCase(),
    _id: nextId++,
    children: [],
    parent: null,
    attrs: {},
    listeners: {},
    className: "",
    textContent: "",
    type: "",
    isConnected: false,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    hasAttribute(k) { return k in this.attrs; },
    appendChild(c) { c.parent = this; c.isConnected = true; this.children.push(c); return c; },
    replaceChildren() {
      this.children.forEach((c) => { c.parent = null; c.isConnected = false; });
      this.children = [];
      for (const c of arguments) { this.appendChild(c); }
    },
    addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); },
    removeEventListener() {},
    matches(sel) { return selectorMatches(this, sel); },
    closest(sel) {
      let node = this;
      while (node) {
        if (selectorMatches(node, sel)) { return node; }
        node = node.parent;
      }
      return null;
    },
    querySelectorAll() { return []; },
    contains(other) {
      let node = other;
      while (node) { if (node === this) { return true; } node = node.parent; }
      return false;
    },
  };
}

// Only the selector shapes the bar actually uses.
function selectorMatches(el, sel) {
  const attr = /^\[([a-z-]+)='([^']*)'\]$/.exec(sel);
  if (attr) { return el.getAttribute(attr[1]) === attr[2]; }
  return false;
}

const body = makeEl("body");
body.isConnected = true;

const document = {
  body: body,
  readyState: "complete",
  activeElement: null,
  listeners: {},
  createElement: makeEl,
  addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); },
  removeEventListener() {},
  querySelectorAll() { return []; },
};

// htmx builds every event with bubbles/cancelable/composed; the bar only
// ever sees them at the document, so bubbling is "run the target's own
// listeners, then the document's".
function dispatch(target, name, detail) {
  const event = {
    type: name,
    detail: detail,
    defaultPrevented: false,
    target: target,
    preventDefault() { this.defaultPrevented = true; },
  };
  for (const fn of target.listeners[name] || []) { fn.call(target, event); }
  for (const fn of document.listeners[name] || []) { fn.call(document, event); }
  return !event.defaultPrevented;
}

const sandbox = { document: document, window: { addEventListener() {} } };
sandbox.window.document = document;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(scriptPath, "utf8"), sandbox);

// The form that answers for itself.
const form = makeEl("form");
if (optedOut) { form.setAttribute("data-meho-error-bar", "off"); }
body.appendChild(form);

// What the form's own hx-on::response-error handler does: show its banner
// and cancel -- on the hyphenated event, which is all an attribute can name.
// The body textarea, inside the form: its preview failures bubble here.
const textarea = makeEl("textarea");
form.appendChild(textarea);
const sender = from === "preview" ? textarea : form;

// What the form's own hx-on:: attributes do: it answers all three kinds
// now, because the attribute silences the bar for all of them.
let formMessages = 0;
let lastMessage = "";
for (const name of ["htmx:response-error", "htmx:send-error", "htmx:timeout"]) {
  form.addEventListener(name, function (event) {
    formMessages += 1;
    // Stand-in for memoryCreateShowError's branching: what it keys on.
    const elt = event.detail ? event.detail.elt : null;
    lastMessage = elt === form ? "submit" : "preview";
  });
}

// htmx's triggerEvent, as vendored: camelCase first, hyphenated second,
// and the second only when the first was not cancelled.
// htmx's triggerEvent: camelCase first, hyphenated second, the second
// only when the first was not cancelled.
function hyphenate(name) {
  return name.replace(/([a-z0-9])([A-Z])/g, "$1-$2").toLowerCase();
}
const detail = { elt: sender, target: sender, xhr: { status: status } };
const notCancelled = dispatch(sender, eventName, detail);
const second = hyphenate(eventName);
if (notCancelled && second !== eventName) { dispatch(form, second, detail); }

function countBars(node, found) {
  if (String(node.className).indexOf("meho-error-bar__message") !== -1) { found.push(node); }
  for (const child of node.children) { countBars(child, found); }
  return found;
}

process.stdout.write(
  JSON.stringify({
    bar: countBars(body, []).length,
    form: formMessages,
    said: lastMessage,
  })
);
"""


def _run(
    opted_out: bool,
    event: str = "htmx:responseError",
    status: int = 422,
    sent_by: str = "form",
) -> dict[str, object]:
    node = shutil.which("node")
    assert node, "node is required here"
    done = subprocess.run(
        [
            node,
            "-e",
            _DRIVER,
            "--",
            str(error_bar_script_path()),
            str(opted_out).lower(),
            event,
            str(status),
            sent_by,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return dict(json.loads(done.stdout))


@requires_node
def test_an_opted_out_form_shows_only_its_own_message() -> None:
    """The memory create form's case: one failure, one message."""
    counts = _run(opted_out=True)

    assert counts["form"] == 1, "the form stopped showing its own message"
    assert counts["bar"] == 0, "the shared bar spoke over the form's own message"


@requires_node
def test_without_the_attribute_the_operator_is_told_twice() -> None:
    """The failure the attribute prevents, and why cancelling cannot.

    The form cancels the hyphenated event, exactly as its ``hx-on::``
    attribute does. It makes no difference: the bar has already acted on
    the camelCase event dispatched before it.
    """
    counts = _run(opted_out=False)

    assert counts["form"] == 1
    assert counts["bar"] == 1, (
        "this is meant to reproduce the two-message failure; if the bar is "
        "silent here, the opt-out is no longer what keeps it quiet"
    )


@requires_node
def test_an_offline_submit_still_says_something() -> None:
    """The failure an unconditional opt-out can quietly reintroduce.

    A dropped connection raises ``htmx:sendError``, not
    ``htmx:responseError``. The attribute silences the bar for both, so a
    form that answered only the second left the operator clicking Create
    into nothing -- the dead control this whole change exists to end.
    """
    counts = _run(opted_out=True, event="htmx:sendError", status=0)

    assert counts["form"] == 1, "an offline submit says nothing at all"
    assert counts["bar"] == 0, "the shared bar spoke over the form's own message"


@requires_node
def test_a_timeout_still_says_something() -> None:
    """Same for a server that was reached and did not answer."""
    counts = _run(opted_out=True, event="htmx:timeout", status=0)

    assert counts["form"] == 1
    assert counts["bar"] == 0


@requires_node
def test_a_failed_preview_is_not_reported_as_a_failed_save() -> None:
    """The body textarea posts a preview from inside the form, every keystroke.

    Its failures bubble to the form's handlers. Telling someone to try
    Create again, before they have clicked it, is both wrong and
    alarming -- and it implies a save that was never attempted.
    """
    counts = _run(opted_out=True, event="htmx:sendError", status=0, sent_by="preview")

    assert counts["form"] == 1, "a failed preview says nothing at all"
    assert counts["bar"] == 0
    assert counts["said"] == "preview", "a failed preview is being reported as a failed save"


@requires_node
def test_a_failed_submit_is_still_reported_as_one() -> None:
    """The discrimination must not swallow the case it was added for."""
    counts = _run(opted_out=True, event="htmx:sendError", status=0, sent_by="form")

    assert counts["form"] == 1
    assert counts["said"] == "submit"
