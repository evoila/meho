// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Shows why MEHO refused an edit in the connector review drawer.
//
// The edit forms of an operation row in the review drawer carry
// ``data-review-op-edit``. When MEHO refuses such an edit (a risk level
// below the classification, a missing reason, or a tenant admin turning
// approval off), it answers with the "Edit rejected" panel
// (``connectors/_registry_error.html``), the error status (400 or 403) and
// the header ``Meho-Review-Edit-Refused``. htmx 2.0.9 does not swap an
// error answer (``responseHandling`` classifies ``[45]..`` as
// ``{swap: false, error: true}``), so without this module the admin sees
// the old row and no reason.
//
// This module listens for ``htmx:beforeSwap`` on <body>. For an answer with
// that header, to a request sent by an edit form, it turns the swap on and
// puts the panel into the row's ``data-review-op-error`` slot (innerHTML).
// The row itself stays, because the edit did not land, and its edit forms
// are reset, so each control shows the stored value again. Every other answer
// is left as it is, so no other error answer of the console is swapped.
//
// Loaded with ``defer`` from the connector registry page. Plain first-party
// JS, no inline script, so the console's CSP posture holds.

(function () {
  "use strict";

  var HEADER = "Meho-Review-Edit-Refused";
  var EDIT_ATTR = "data-review-op-edit";
  var ROW_ATTR = "data-review-op-row";
  var SLOT_ATTR = "data-review-op-error";

  // True when the answer is the "Edit rejected" panel of a refused edit.
  function isRefusal(xhr) {
    if (!xhr || typeof xhr.getResponseHeader !== "function") {
      return false;
    }
    if (xhr.status !== 400 && xhr.status !== 403) {
      return false;
    }
    var contentType = xhr.getResponseHeader("content-type") || "";
    return (
      xhr.getResponseHeader(HEADER) === "1" &&
      contentType.toLowerCase().indexOf("text/html") === 0
    );
  }

  // The row whose edit form sent the request, or ``null``.
  function editRow(detail) {
    var config = detail && detail.requestConfig;
    var elt = config && config.elt;
    if (!elt || typeof elt.closest !== "function" || !elt.closest("[" + EDIT_ATTR + "]")) {
      return null;
    }
    return elt.closest("[" + ROW_ATTR + "]");
  }

  // The error slot of the row whose edit form sent the request, or ``null``.
  function errorSlot(detail) {
    var row = editRow(detail);
    return row ? row.querySelector("[" + SLOT_ATTR + "]") : null;
  }

  // Put every edit control of the row back to the value it was drawn with,
  // which is the stored value, because the refused edit did not land.
  // ``reset()`` sends no ``change`` event, so no new request starts.
  function resetEditForms(row) {
    var forms = row.querySelectorAll("[" + EDIT_ATTR + "]");
    for (var i = 0; i < forms.length; i++) {
      if (typeof forms[i].reset === "function") {
        forms[i].reset();
      }
    }
  }

  // Swap a refused edit into its row. Returns true when it did, so a test
  // can check the decision.
  function onBeforeSwap(event) {
    var detail = event && event.detail;
    if (!detail || detail.shouldSwap || !isRefusal(detail.xhr)) {
      return false;
    }
    var row = editRow(detail);
    var slot = row ? row.querySelector("[" + SLOT_ATTR + "]") : null;
    if (!slot) {
      return false;
    }
    resetEditForms(row);
    detail.shouldSwap = true;
    detail.isError = false;
    detail.target = slot;
    detail.swapOverride = "innerHTML";
    return true;
  }

  document.body.addEventListener("htmx:beforeSwap", onBeforeSwap);

  // Exposed so a test can drive the handler with a synthetic event.
  window.mehoReviewOpEditRefused = {
    onBeforeSwap: onBeforeSwap,
    isRefusal: isRefusal,
    errorSlot: errorSlot,
    HEADER: HEADER,
  };
})();
