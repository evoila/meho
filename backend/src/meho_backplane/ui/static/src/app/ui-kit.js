// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Runs the copy buttons of ``_ui_kit.html`` (the ``copy_id`` macro).
//
// One listener on the document serves every button with ``data-meho-copy``,
// also one that htmx puts into the page later. No inline handler and no
// Alpine expression, so it works under a strict Content Security Policy.
//
// "Copied" shows only after the browser has said the copy worked. When it did
// not work (no permission, or a page without https, where browsers give no
// clipboard), the whole value is shown and selected, so the person can copy
// it by hand.
//
// The button, the shown id and the message sit in one ``data-meho-copy-root``.
// Without that element the button still copies; only the message is missing.

(function () {
  "use strict";

  var SHOWN_MS = 2000;
  var timers = new WeakMap();

  function part(button, selector) {
    var root = button.closest("[data-meho-copy-root]");
    return root && root.querySelector(selector);
  }

  function show(button, state, message) {
    var status = part(button, "[data-meho-copy-status]");
    window.clearTimeout(timers.get(button));
    button.dataset.copyState = state;
    if (status) {
      status.textContent = message;
      status.className = state === "failed" ? "text-xs text-error" : "sr-only";
    }
  }

  function copied(button) {
    show(button, "copied", "Copied");
    timers.set(button, window.setTimeout(function () { show(button, "", ""); }, SHOWN_MS));
  }

  function failed(button) {
    var text = part(button, "[data-meho-copy-text]");
    var selection = window.getSelection();
    var selects = Boolean(text && selection);
    show(button, "failed", selects ? "Not copied. The value is selected: copy it by hand." : "Not copied.");
    if (text) {
      text.textContent = button.dataset.mehoCopy;
      text.classList.replace("truncate", "break-all");
    }
    if (selects) {
      selection.selectAllChildren(text);
    }
  }

  // Resolves when the answer is on the page, so a test can wait for it.
  function copy(button) {
    return Promise.resolve()
      .then(function () { return navigator.clipboard.writeText(button.dataset.mehoCopy); })
      .then(function () { copied(button); }, function () { failed(button); });
  }

  // In the capture phase, and stopped there: the button may sit in a table row
  // or a link that opens something on a click.
  document.addEventListener("click", function (event) {
    var button = event.target instanceof Element && event.target.closest("[data-meho-copy]");
    if (!button) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    copy(button);
  }, true);
})();
