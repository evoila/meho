// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The "once" part of the create form of the scheduler (scheduler/_create_modal.html).
//
// The browser gives a date field in the person's own time, without a time zone. MEHO
// stores UTC. So the form sends that text as `fire_at_local`, only to show it again
// after a mistake, and this script adds `fire_at`: the same moment in UTC (#2339).
// Without this script `fire_at` is missing and the server refuses the form. It never
// takes a local time for UTC.
//
// htmx puts the form into the page later, so the listeners are on the document.

(function () {
  "use strict";

  const FORM = "#scheduler-create-form";
  const NAIVE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/;

  // The browser's Date knows summer time, so this holds all year.
  function toUtc(value) {
    if (!value || !NAIVE.test(value)) return null;
    const at = new Date(value);
    return Number.isNaN(at.getTime()) ? null : at.toISOString();
  }

  function showUtc(form) {
    const hint = form?.querySelector("[data-fire-at-hint]");
    if (!hint) return;
    const utc = toUtc(form.elements.namedItem("fire_at_local")?.value);
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    hint.textContent = utc
      ? `Runs at ${utc.slice(0, 10)} ${utc.slice(11, 16)} UTC. Your time zone is ${zone}.`
      : `Enter the time in your own time zone (${zone}).`;
  }

  document.addEventListener("input", (event) => {
    if (event.target.name === "fire_at_local") showUtc(event.target.closest(FORM));
  });
  document.addEventListener("htmx:afterSwap", () => showUtc(document.querySelector(FORM)));
  document.addEventListener("htmx:configRequest", (event) => {
    const { elt, parameters } = event.detail;
    if (!elt.matches?.(FORM)) return;
    const utc = toUtc(parameters.fire_at_local);
    if (utc) parameters.fire_at = utc;
  });
})();
