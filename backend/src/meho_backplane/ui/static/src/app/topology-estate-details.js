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

function toDrawer(element) {
  document.getElementById("node-drawer").replaceWith(element);
}

// Shows a text instead of details, never the details of the node before.
export function sayInDetails(title, text, again) {
  newest += 1;
  window.htmx.trigger(source, "htmx:abort");
  const drawer = template.content.firstElementChild.cloneNode(true);
  drawer.querySelector("h2").textContent = title;
  drawer.querySelector("p").textContent = text;
  const button = drawer.querySelector(".estate-try-again");
  if (again) button.addEventListener("click", again);
  else button.remove();
  toDrawer(drawer);
}

export function closeDetails() {
  newest += 1;
  window.htmx.trigger(source, "htmx:abort");
  window.mehoTopology.closeDrawer();
}

// Gives false when something else was asked for in the meantime.
export async function loadDetails(path) {
  const mine = ++newest;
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
  return true;
}
