// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Keeps the Run button of the operations Run dialog disabled while its
// run goes on (#5111), so one click is one run.
//
// The result region ``#operations-run-result-region`` holds the view of
// the run. While the run goes on, the view has an element with
// ``data-run-lock`` (``operations/_run_state.html``). Three listeners on
// <body> do the work:
//
// - ``htmx:load``: when new content reaches the region, the Run button is
//   disabled when such an element is there, and enabled when it is not
//   (the run ended, or the form had an error). The change is made one
//   tick later: htmx enables the button again when its own request ends,
//   right after the swap.
// - ``htmx:beforeRequest``: a request that the Run form sends while the
//   region still holds a run that goes on is stopped. The asking of the
//   view itself (it sits inside the region) is never stopped.
// - ``htmx:beforeSwap``: a form error is an HTML answer with status 400.
//   htmx 2.0.9 does not swap an error answer (``responseHandling``
//   classifies ``[45]..`` as ``{swap: false, error: true}``), so without
//   this the error never shows, the view keeps asking and Run stays
//   disabled. For a 400 HTML answer swapped into the region (by the Run
//   form or by the asking view), the swap is turned on. The error view has
//   no ``hx-get``, so the asking stops.
//   For a 403 JSON answer to the Run form (the person has the Reader role),
//   the region shows the server's sentence as plain text. Nothing ran.
// Plain JS, loaded with ``defer`` from ``base.html``.

(() => {
  const REGION_ID = "operations-run-result-region";

  // The 403 of a role check that sends no sentence of its own.
  const READER_LINE =
    "You have the Reader role. A Reader cannot run operations here. " +
    "Ask an admin for a role that may run this operation.";

  const resultRegion = (el) =>
    el && typeof el.closest === "function" ? el.closest(`#${REGION_ID}`) : null;

  const runGoesOn = (region) => region.querySelector("[data-run-lock]") !== null;

  const runButton = (region) => {
    const dialog = region.closest("dialog");
    return dialog ? dialog.querySelector("button[data-action='run']") : null;
  };

  const isHtmlResponse = (xhr) => {
    const contentType = (xhr && xhr.getResponseHeader && xhr.getResponseHeader("content-type")) || "";
    return contentType.toLowerCase().startsWith("text/html");
  };

  // The sentence for a role refusal, or null for any other 403 (a CSRF
  // refusal has its own banner, ``session-expiry.js``).
  const refusalSentence = (xhr) => {
    let body = null;
    try {
      body = JSON.parse(xhr.responseText);
    } catch {
      return null;
    }
    if (!body || typeof body !== "object") {
      return null;
    }
    if (typeof body.message === "string" && body.message.trim() !== "") {
      return body.message;
    }
    return body.detail === "operator_required" ? READER_LINE : null;
  };

  // ``textContent`` only: the answer is never read as HTML.
  const showRefusal = (region, sentence) => {
    const alert = document.createElement("div");
    alert.setAttribute("role", "alert");
    alert.setAttribute("data-run-refused", "");
    alert.className = "alert alert-error text-sm";
    alert.textContent = sentence;
    region.replaceChildren(alert);
  };

  const onLoad = (event) => {
    const region = resultRegion(event.detail && event.detail.elt);
    if (!region) {
      return;
    }
    window.setTimeout(() => {
      const button = runButton(region);
      if (button) {
        button.disabled = runGoesOn(region);
      }
    }, 0);
  };

  // Returns true when it stopped the request, so a test can check it.
  const onBeforeRequest = (event) => {
    const detail = event.detail;
    if (!detail || resultRegion(detail.elt)) {
      return false;
    }
    const region = resultRegion(detail.target);
    if (!region || !runGoesOn(region)) {
      return false;
    }
    event.preventDefault();
    return true;
  };

  // Returns true when it showed the answer, so a test can check it.
  const onBeforeSwap = (event) => {
    const detail = event.detail;
    // The Run form swaps the region itself; the asking view sits inside it.
    if (detail && detail.xhr && detail.xhr.status === 403 && detail.target?.id === REGION_ID) {
      const sentence = refusalSentence(detail.xhr);
      if (sentence === null) {
        return false;
      }
      showRefusal(detail.target, sentence);
      detail.isError = false;
      return true;
    }
    if (!detail || !detail.xhr || detail.shouldSwap || detail.xhr.status !== 400) {
      return false;
    }
    if (!resultRegion(detail.target) || !isHtmlResponse(detail.xhr)) {
      return false;
    }
    detail.shouldSwap = true;
    detail.isError = false;
    return true;
  };

  document.body.addEventListener("htmx:load", onLoad);
  document.body.addEventListener("htmx:beforeRequest", onBeforeRequest);
  document.body.addEventListener("htmx:beforeSwap", onBeforeSwap);
})();
