// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The "Add target" wizard (templates/connectors/target_wizard.html). Steps 1 and 2
// are one form: this script shows one step at a time, the fields of the chosen
// login, and the names that match in the list of secrets. The server decides
// which step is open when a form comes back with errors, and it checks every
// field again.
//
// htmx swaps parts of the page, so all listeners are on the document.

const all = (selector) => document.querySelectorAll(`#target-wizard ${selector}`);

function goTo(step) {
  for (const part of all("[data-wizard-step]")) {
    part.hidden = part.dataset.wizardStep !== step;
    if (!part.hidden) part.querySelector("input, select")?.focus();
  }
  for (const mark of all("[data-wizard-mark]")) {
    if (mark.dataset.wizardMark === step) mark.setAttribute("aria-current", "step");
    else mark.removeAttribute("aria-current");
  }
}

// The browser shows what is wrong with the first bad field.
function next() {
  const [step] = all('[data-wizard-step="1"]');
  if ([...step.elements].every((field) => field.reportValidity())) goTo("2");
}

document.addEventListener("click", (event) => {
  const step = event.target.closest?.("[data-wizard-go]")?.dataset.wizardGo;
  if (step === "2") next();
  else if (step) goTo(step);
});

// Enter in step 1 goes on. Without this it would send the form.
document.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.isComposing || !event.target.matches("input")) return;
  const inWizard = event.target.closest("#target-wizard form");
  if (!inWizard) return;
  if (event.target.closest('[data-wizard-step="1"]')) {
    event.preventDefault();
    next();
  } else if ("secretFind" in event.target.dataset) {
    event.preventDefault();
  }
});

document.addEventListener("change", ({ target }) => {
  if (!target.closest("#target-wizard form")) return;
  if (target.name === "login") {
    for (const part of all("[data-wizard-login]")) part.hidden = part.dataset.wizardLogin !== target.value;
    for (const text of all("[data-wizard-submit]")) {
      text.hidden = (text.dataset.wizardSubmit === "later") !== (target.value === "later");
    }
  } else if (target.name === "product") {
    for (const part of all("[data-wizard-product]")) part.hidden = part.dataset.wizardProduct !== target.value;
  }
});

document.addEventListener("input", ({ target }) => {
  if (!("secretFind" in target.dataset)) return;
  const wanted = target.value.trim().toLowerCase();
  for (const row of all("[data-secret-name]")) {
    row.hidden = !row.dataset.secretName.toLowerCase().includes(wanted);
  }
});

// htmx does not swap an error answer by default. The refused form is one.
document.addEventListener("htmx:beforeSwap", ({ detail }) => {
  if (detail.target.id !== "target-wizard" || detail.xhr.status !== 422) return;
  if (!(detail.xhr.getResponseHeader("Content-Type") || "").startsWith("text/html")) return;
  detail.shouldSwap = true;
  detail.isError = false;
});

// After an answer the focus goes to the first problem, or to the title of step 3.
document.addEventListener("htmx:afterSettle", ({ detail }) => {
  if (detail.elt.id !== "target-wizard") return;
  const [problem] = all("[data-error-for]");
  const [title] = all("[data-wizard-heading]");
  const field = problem?.closest("label")?.querySelector("input, select, textarea");
  (field ?? problem ?? title)?.focus();
});
