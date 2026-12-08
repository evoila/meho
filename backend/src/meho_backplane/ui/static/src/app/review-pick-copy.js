// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Shows the choice of copy of the connector review drawer.
//
// When a connector id is stored in more than one copy (the tenant's own
// import, an install-wide import, a copy under a former product name) and
// the request names no copy, the review drawer answers with the dialog
// "Pick a copy" (``connectors/_review_pick_copy.html``), status 409 and the
// header ``Meho-Review-Pick-Copy``. htmx 2.0.9 does not swap an error
// answer (``responseHandling`` classifies ``[45]..`` as
// ``{swap: false, error: true}``), so without this module the person sees
// no change at all.
//
// This module listens for ``htmx:beforeSwap`` on <body> and turns the swap
// on for a 409 HTML answer with that header. The answer goes to the target
// of the request (the modal container), and ``modal-dialogs.js`` opens the
// dialog. Every other answer is left as it is.
//
// Loaded with ``defer`` from ``_head_assets.html`` on every console page.
// Plain first-party JS, no inline script, so the console's CSP posture holds.

(function () {
  "use strict";

  var HEADER = "Meho-Review-Pick-Copy";

  // True when the answer is the dialog that lists the copies.
  function isPickCopy(xhr) {
    if (!xhr || typeof xhr.getResponseHeader !== "function" || xhr.status !== 409) {
      return false;
    }
    var contentType = xhr.getResponseHeader("content-type") || "";
    return (
      xhr.getResponseHeader(HEADER) === "1" &&
      contentType.toLowerCase().indexOf("text/html") === 0
    );
  }

  // Turn the swap on for the dialog. Returns true when it did, so a test can
  // check the decision.
  function onBeforeSwap(event) {
    var detail = event && event.detail;
    if (!detail || detail.shouldSwap || !isPickCopy(detail.xhr)) {
      return false;
    }
    detail.shouldSwap = true;
    detail.isError = false;
    return true;
  }

  document.body.addEventListener("htmx:beforeSwap", onBeforeSwap);

  // Exposed so a test can drive the handler with a synthetic event.
  window.mehoReviewPickCopy = { onBeforeSwap: onBeforeSwap, HEADER: HEADER };
})();
