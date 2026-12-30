// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The parameter form of an operation (``operations/_params.html``), in the
// run window and in the detail window. The server builds the fields and reads
// the answers; this script only keeps the page honest about them:
//
// - A change inside ``data-clears-preview`` drops the preview of that form.
//   The request in flight is stopped first: a late answer would show a
//   preview, and send its hash, for values the person has changed (#5015).
// - A form error of a preview is an HTML answer with status 400. htmx does
//   not swap an error answer, so without this the person sees nothing.
//   (``operation-run-lock.js`` does the same for the result of a run.)
// - The fields that an answer names (``data-param-problem``) are marked, and
//   the first one gets the focus. A change of a field takes its mark away.
//
// Plain JS, loaded with ``defer`` from ``base.html``.

(() => {
  "use strict";

  const PREVIEWS = ["operations-run-preview-region", "operations-preview-region"];
  const REGIONS = [...PREVIEWS, "operations-run-result-region"];

  const mark = (field, wrong) => {
    if (wrong) {
      field.setAttribute("aria-invalid", "true");
    } else {
      field.removeAttribute("aria-invalid");
    }
    const kind = { TEXTAREA: "textarea-error", SELECT: "select-error" }[field.tagName];
    field.classList.toggle(kind || "input-error", wrong);
  };

  const onInput = (event) => {
    const field = event.target;
    if (!field.closest?.("[data-clears-preview]") || field.matches("[data-show-secret]")) {
      return;
    }
    if (field.getAttribute("aria-invalid") === "true") {
      mark(field, false);
    }
    const dialog = field.closest("dialog");
    if (field.name === "params_mode") {
      // The errors of the other view say nothing about this one.
      dialog?.querySelector("[data-run-status='form_error']")?.remove();
    }
    const button = dialog?.querySelector(
      "button[data-action='run-preview'], button[data-action='preview']",
    );
    if (button) {
      // The element that sent the request: the button, or its form.
      const sender = button.dataset.action === "preview" ? button.form : button;
      window.htmx.trigger(sender, "htmx:abort");
    }
    for (const id of PREVIEWS) {
      dialog?.querySelector(`#${id}`)?.replaceChildren();
    }
  };

  const onBeforeSwap = (event) => {
    const { xhr, target, shouldSwap } = event.detail;
    const type = xhr?.getResponseHeader("content-type") || "";
    if (shouldSwap || xhr?.status !== 400 || !PREVIEWS.includes(target?.id)) {
      return;
    }
    if (type.toLowerCase().startsWith("text/html")) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  };

  const onAfterSwap = (event) => {
    const region = event.target.closest?.(REGIONS.map((id) => `#${id}`).join(", "));
    const dialog = region?.closest("dialog");
    if (!dialog) {
      return;
    }
    dialog.querySelectorAll("[data-param-fields] [aria-invalid]").forEach((f) => mark(f, false));
    const names = [...region.querySelectorAll("[data-param-problem]")].map(
      (item) => item.dataset.paramProblem,
    );
    const wrong = [...dialog.querySelectorAll("[data-param-fields] [name]")].filter((field) =>
      names.includes(field.name),
    );
    for (const field of wrong) {
      mark(field, true);
      const folded = field.closest("details");
      if (folded) {
        folded.open = true;
      }
    }
    // Not while the JSON view is open: the fields are not in view then.
    if (wrong[0]?.checkVisibility()) {
      wrong[0].focus({ preventScroll: true });
    }
  };

  document.body.addEventListener("input", onInput);
  document.body.addEventListener("htmx:beforeSwap", onBeforeSwap);
  document.body.addEventListener("htmx:afterSwap", onAfterSwap);
})();
