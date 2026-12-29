// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The selected node of the topology table (topology/table.html).
//
// A click on a row, or on its "View" button, selects a node: its id goes into
// the address as ``?selected=``, so a reload, a shared link and the estate map
// keep it. When the page opens with a selected node, its row
// (``data-selected="true"``, set by the server) scrolls into view and its
// details open. No row: the node is gone or belongs to another tenant, and the
// table says that it was not found.
//
// An external deferred script, so the page needs no inline JavaScript.

(function () {
  "use strict";

  const SELECTED = "bg-base-300/40";

  function selectedInAddress() {
    return new URL(window.location.href).searchParams.get("selected");
  }

  // Marks the row, and lets the filter form send the selection too.
  function select(nodeId) {
    const url = new URL(window.location.href);
    url.searchParams.set("selected", nodeId);
    // The state belongs to htmx: it restores the table on Back.
    window.history.replaceState(window.history.state, "", url);
    for (const row of document.querySelectorAll("tr[data-node-id]")) {
      const on = row.dataset.nodeId === nodeId;
      row.classList.toggle(SELECTED, on);
      if (on) row.dataset.selected = "true";
      else delete row.dataset.selected;
    }
    const field = document.querySelector('form[role="search"] input[name="selected"]');
    if (field) {
      field.value = nodeId;
      field.disabled = false;
    }
    window.mehoTopology.syncViewLinks();
  }

  document.body.addEventListener("click", (event) => {
    const button = event.target.closest("tr [data-select-node]");
    if (button) {
      select(button.dataset.selectNode);
      return;
    }
    // Anywhere else in a row does the same as its button. Not on a link, and
    // not at the end of marking text to copy it.
    const row = event.target.closest("tr[data-node-id]");
    if (!row || event.target.closest("a, button")) return;
    if (window.getSelection().type === "Range") return;
    row.querySelector("[data-select-node]").click();
  });

  // Bring all of the details into view: the panel is never higher than the
  // window (styles.css). On a narrow screen they are below the table.
  document.body.addEventListener("htmx:afterSettle", (event) => {
    if (event.detail.target?.id !== "node-drawer") return;
    const wide = window.matchMedia("(min-width: 64rem)").matches;
    const block = wide ? "nearest" : "start";
    document.getElementById("node-drawer").scrollIntoView({ block });
  });

  // The filter form was made before the person clicked a sort link.
  document.body.addEventListener("htmx:configRequest", (event) => {
    const { elt, parameters } = event.detail;
    if (!elt.matches('form[role="search"]')) return;
    const here = new URL(window.location.href).searchParams;
    for (const name of ["sort", "direction"]) {
      if (here.get(name)) parameters[name] = here.get(name);
    }
  });

  // A sort link was made before the person selected a node.
  document.body.addEventListener("htmx:configRequest", (event) => {
    const { detail } = event;
    const selected = selectedInAddress();
    if (!selected || !detail.elt.closest("#topology-table-head")) return;
    const url = new URL(detail.path, window.location.origin);
    url.searchParams.set("selected", selected);
    detail.path = url.pathname + url.search;
  });

  const row = document.querySelector('tr[data-selected="true"]');
  if (row) {
    row.scrollIntoView({ block: "center" });
    // A short outline, so that the eye finds the row.
    const outline = ["ring", "ring-primary", "ring-offset-2"];
    row.classList.add(...outline);
    window.setTimeout(() => row.classList.remove(...outline), 2000);
    window.htmx.ajax("GET", "/ui/topology/node/" + encodeURIComponent(row.dataset.nodeId), {
      target: "#node-drawer",
      swap: "outerHTML",
    });
  }
})();
