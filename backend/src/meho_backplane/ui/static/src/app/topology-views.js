// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// What the two topology views (estate, table) have in common:
//
//   * the links from one view to another keep the filters and the selected
//     node of the address. A link to another page of the same view keeps only
//     the time of the changes: the selected node would lead back;
//   * [data-drawer-close] puts the page's own empty #node-drawer back;
//   * "node not found" is shown in the drawer. By itself htmx throws the
//     answer of a 404 away, and the drawer would still show the node before;
//   * a refresh that failed is shown under the Refresh button, for the same
//     reason.
//
// A plain script, loaded before the script of the view.

(function () {
  "use strict";

  // What a view hands on, with its longest value. The server checks them all.
  const CARRIED = { kind: 64, q: 256, drift: 64, selected: 64 };
  const NODE_ID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

  function syncViewLinks() {
    const here = new URL(window.location.href).searchParams;
    for (const link of document.querySelectorAll("a[data-topology-view]")) {
      const url = new URL(link.href);
      for (const [name, longest] of Object.entries(CARRIED)) {
        const value = here.get(name);
        // Only the estate can select the group of the nodes without a target.
        const fits =
          name !== "selected" || link.dataset.topologyView === "estate" || NODE_ID.test(value);
        if (value && value.length <= longest && fits) url.searchParams.set(name, value);
        else url.searchParams.delete(name);
      }
      link.href = url.pathname + url.search;
    }
    const drift = here.get("drift");
    for (const link of document.querySelectorAll("a[data-topology-page]")) {
      const url = new URL(link.href);
      if (drift && drift.length <= CARRIED.drift) url.searchParams.set("drift", drift);
      else url.searchParams.delete("drift");
      link.href = url.pathname + url.search;
    }
  }

  const first = document.getElementById("node-drawer");
  const empty = first && first.cloneNode(true);

  function closeDrawer() {
    const drawer = document.getElementById("node-drawer");
    if (drawer && empty) drawer.replaceWith(empty.cloneNode(true));
  }

  document.body.addEventListener("click", (event) => {
    if (!event.target.closest("[data-drawer-close]")) return;
    closeDrawer();
    document.dispatchEvent(new CustomEvent("meho:topology-drawer-closed"));
  });

  document.body.addEventListener("htmx:beforeSwap", (event) => {
    const { target, xhr } = event.detail;
    if (!target) return;
    const nodeGone = target.id === "node-drawer" && xhr.status === 404;
    // Only the route's own fragment has this header. The error page of a proxy
    // in front of MEHO, or of a session that ended, does not belong there.
    const refreshFailed =
      target.id === "topology-refresh-result" &&
      xhr.getResponseHeader("X-MEHO-Fragment") === "refresh-error";
    if (!nodeGone && !refreshFailed) return;
    if (!(xhr.getResponseHeader("Content-Type") || "").startsWith("text/html")) return;
    event.detail.shouldSwap = true;
    event.detail.isError = false;
  });

  for (const name of ["htmx:pushedIntoHistory", "htmx:replacedInHistory", "htmx:historyRestore"]) {
    document.body.addEventListener(name, syncViewLinks);
  }
  window.addEventListener("popstate", syncViewLinks);
  syncViewLinks();

  window.mehoTopology = { NODE_ID, closeDrawer, syncViewLinks };
})();
