// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Shows why an agent grant was refused.
//
// The create and elevate forms answer a wrong value with the same form, the
// error at the field and status 422. htmx does not swap an error answer, so
// without this file the form would show no change at all. Only an HTML answer
// for the grant dialogs is swapped in: a JSON 422 is not a form, and the open
// form with the typed text stays.

(function () {
  "use strict";

  document.body.addEventListener("htmx:beforeSwap", function (event) {
    var detail = event.detail;
    if (detail.xhr.status !== 422 || !detail.target.matches("#grants-modal-container")) {
      return;
    }
    var type = detail.xhr.getResponseHeader("content-type") || "";
    if (type.toLowerCase().startsWith("text/html")) {
      detail.shouldSwap = true;
      detail.isError = false;
    }
  });
})();
