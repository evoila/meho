// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Keeps the "not confirmed" table of the connector review drawer up to date.
//
// The table (``connectors/_review_bulk_confirm.html``) is a form with
// ``data-bulk-confirm``. Each group has a tick box ``name="group"`` with the
// number of its operations in ``data-ops``. The header has a "select all"
// box (``data-bulk-select-all``), and the form has one button
// (``data-bulk-confirm-button``).
//
// On every change of a box, this module:
// - ticks or clears every group box when "select all" changed,
// - names the totals on the button: groups and operations,
// - switches the button off while no group is ticked,
// - ticks "select all" only when every group is ticked.
//
// The drawer loads the table after it opens and loads it again after a
// confirmation, so the module listens on <body>. Loaded with ``defer`` from
// the connector registry page. Plain first-party JS, no inline script, so the
// console's CSP posture holds.

(function () {
  "use strict";

  var FORM = "[data-bulk-confirm]";
  var ALL = "[data-bulk-select-all]";
  var BOX = 'input[name="group"]';
  var BUTTON = "[data-bulk-confirm-button]";

  function plural(count, word) {
    return count + " " + word + (count === 1 ? "" : "s");
  }

  // The text of the button for *groups* ticked groups with *ops* operations.
  function label(groups, ops) {
    return "Confirm " + plural(groups, "group") + " (" + plural(ops, "operation") + ") as suggested";
  }

  // Bring the button and "select all" in line with the ticked boxes.
  function update(form) {
    var boxes = form.querySelectorAll(BOX);
    var groups = 0;
    var ops = 0;
    for (var i = 0; i < boxes.length; i++) {
      if (boxes[i].checked) {
        groups += 1;
        ops += parseInt(boxes[i].getAttribute("data-ops"), 10) || 0;
      }
    }
    var button = form.querySelector(BUTTON);
    if (button) {
      button.textContent = label(groups, ops);
      button.disabled = groups === 0;
    }
    var all = form.querySelector(ALL);
    if (all) {
      all.checked = boxes.length > 0 && groups === boxes.length;
    }
    return [groups, ops];
  }

  // Handle a change of a box in the table. Returns the totals, or null for
  // a change outside the table, so a test can check the decision.
  function onChange(event) {
    var target = event && event.target;
    if (!target || typeof target.closest !== "function") {
      return null;
    }
    var form = target.closest(FORM);
    if (!form) {
      return null;
    }
    if (typeof target.matches === "function" && target.matches(ALL)) {
      var boxes = form.querySelectorAll(BOX);
      for (var i = 0; i < boxes.length; i++) {
        boxes[i].checked = target.checked;
      }
    }
    return update(form);
  }

  document.body.addEventListener("change", onChange);

  // Exposed so a test can drive the handler with a synthetic event.
  window.mehoReviewBulkConfirm = { onChange: onChange, label: label };
})();
