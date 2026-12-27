// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Fills the details panel (#node-drawer) of the estate map with htmx, as the
// table and the graph do: the drawer has parts that need htmx, and htmx sends
// the tenant of the page with each request (page-tenant.js).

const source = document.getElementById("estate-details-source");
const template = document.getElementById("estate-message-template");

let newest = 0;
let answer = null;
source?.addEventListener("htmx:afterRequest", (event) => {
  answer = event.detail;
});

const drawer = () => document.getElementById("node-drawer");

// False while the panel only says that nothing is picked.
export const detailsOpen = () => drawer().querySelector("[data-drawer-close]") !== null;

export function focusDetails() {
  drawer().tabIndex = -1;
  drawer().focus();
}

// The panel is replaced as a whole. `keepFocus()` before that gives what to call
// afterwards, so that a person who was in the panel stays in it.
function keepFocus() {
  const hadFocus = drawer().contains(document.activeElement);
  return () => {
    if (hadFocus && document.activeElement === document.body) focusDetails();
  };
}

// Shows a text instead of details, never the details of the node before.
export function sayInDetails(title, text, again) {
  newest += 1;
  window.htmx.trigger(source, "htmx:abort");
  const panel = template.content.firstElementChild.cloneNode(true);
  panel.querySelector("h2").textContent = title;
  panel.querySelector("p").textContent = text;
  const button = panel.querySelector(".estate-try-again");
  if (again) button.addEventListener("click", again);
  else button.remove();
  const goBack = keepFocus();
  drawer().replaceWith(panel);
  goBack();
}

export function closeDetails() {
  newest += 1;
  window.htmx.trigger(source, "htmx:abort");
  window.mehoTopology.closeDrawer();
}

// Gives false when something else was asked for in the meantime.
export async function loadDetails(path) {
  const mine = ++newest;
  const goBack = keepFocus();
  answer = null;
  try {
    // A new request from the same source stops the one before (hx-sync).
    await window.htmx.ajax("GET", path, { source, target: "#node-drawer", swap: "outerHTML" });
  } catch {
    // No answer, or stopped. Both are handled below.
  }
  if (mine !== newest) return false;
  // Signs in again: the browser is on its way to another page.
  if (answer?.xhr.getResponseHeader("HX-Redirect")) return false;
  if (!answer?.successful) {
    sayInDetails("Details not known", "The details cannot be read now. Try again.", () =>
      loadDetails(path),
    );
  }
  goBack();
  return true;
}
