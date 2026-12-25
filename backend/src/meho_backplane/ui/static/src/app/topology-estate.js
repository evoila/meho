// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The estate overview (templates/topology/estate.html). The page already
// holds every card and every link. This script
//
//   * asks the elkjs worker for a place for each card and link label, and
//     draws the lines as SVG paths. When that fails, the page stays what it
//     was: a grid of cards and a list of links;
//   * opens a card: it lists what is inside, a page at a time;
//   * zooms. Moving around is the browser's own scrolling, so the keyboard
//     and touch work without code here.
//
// It only reads. Names come from outside systems, so they go into the page
// as text (textContent), never as HTML.

(function () {
  "use strict";

  const WORKER = "/ui/static/src/vendor/elk-worker.min.js";
  const LAYOUT_LIMIT_MS = 20000;
  const PAGE_SIZE = 20;
  const ZOOM = { min: 0.25, max: 2, step: 1.25, firstMin: 0.8 };
  const SVG = "http://www.w3.org/2000/svg";

  const canvas = document.getElementById("estate-canvas");
  if (!canvas) return; // no targets, or the server could not answer
  const view = document.getElementById("estate-view");
  const lines = document.getElementById("estate-lines");
  const message = document.getElementById("estate-message");
  const zoomButtons = document.getElementById("estate-zoom");
  const cards = [...canvas.querySelectorAll(".estate-card")];
  const links = [...canvas.querySelectorAll(".estate-link")];

  // ---- layout ----------------------------------------------------------

  let worker = null;
  let lastRequest = 0;
  const waiting = new Map();

  function stopWorker(error) {
    if (worker) worker.terminate();
    worker = null;
    for (const { reject } of waiting.values()) reject(error);
    waiting.clear();
  }

  function startWorker() {
    worker = new Worker(WORKER);
    worker.onerror = () => stopWorker(new Error("the layout worker stopped"));
    worker.onmessage = ({ data }) => {
      const asked = waiting.get(data.id);
      if (!asked) return;
      waiting.delete(data.id);
      if (data.error) asked.reject(new Error("the layout failed"));
      else asked.resolve(data.data);
    };
    worker.postMessage({ id: 0, cmd: "register", algorithms: ["layered"] });
  }

  function askWorker(graph) {
    if (!worker) startWorker();
    const id = ++lastRequest;
    return new Promise((resolve, reject) => {
      // A layout that takes too long is stopped, never moved to this thread.
      const timer = setTimeout(
        () => stopWorker(new Error("the layout took too long")),
        LAYOUT_LIMIT_MS,
      );
      const done = (then) => (value) => {
        clearTimeout(timer);
        then(value);
      };
      waiting.set(id, { resolve: done(resolve), reject: done(reject) });
      worker.postMessage({ id, cmd: "layout", graph, layoutOptions: {}, options: {} });
    });
  }

  function showAsMap(on) {
    canvas.classList.toggle("estate-canvas--map", on);
    view.classList.toggle("estate-view--map", on);
    zoomButtons.hidden = !on;
    if (on) {
      view.tabIndex = 0; // so that the arrow keys can scroll it
      return;
    }
    view.removeAttribute("tabindex");
    canvas.removeAttribute("style");
    for (const element of [...cards, ...links]) element.removeAttribute("style");
    lines.replaceChildren();
  }

  function toGraph() {
    // Cards and labels must look as they will on the map to be measured.
    const before = canvas.classList.contains("estate-canvas--map");
    canvas.classList.add("estate-canvas--map");
    const size = (element) => ({ width: element.offsetWidth, height: element.offsetHeight });
    const graph = {
      id: "estate",
      layoutOptions: {
        "elk.algorithm": "layered",
        "elk.direction": "RIGHT",
        "elk.edgeRouting": "ORTHOGONAL",
        "elk.aspectRatio": String(view.clientWidth / Math.max(window.innerHeight * 0.7, 1)),
        "elk.padding": "[top=24,left=24,bottom=24,right=24]",
        "elk.spacing.nodeNode": "32",
        "elk.spacing.componentComponent": "32",
        "elk.layered.spacing.nodeNodeBetweenLayers": "48",
      },
      children: cards.map((card) => ({ id: card.dataset.group, ...size(card) })),
      edges: links.map((link, i) => ({
        id: `link-${i}`,
        sources: [link.dataset.a],
        targets: [link.dataset.b],
        labels: [
          {
            id: `label-${i}`,
            text: "links", // ELK leaves out a label without a text
            ...size(link),
            layoutOptions: { "elk.edgeLabels.inline": "true", "elk.edgeLabels.placement": "CENTER" },
          },
        ],
      })),
    };
    canvas.classList.toggle("estate-canvas--map", before);
    return graph;
  }

  function putAt(element, { x, y }) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error("the layout has no place");
    element.style.left = `${x}px`;
    element.style.top = `${y}px`;
  }

  function draw(laidOut) {
    const places = new Map(laidOut.children.map((child) => [child.id, child]));
    for (const card of cards) putAt(card, places.get(card.dataset.group));
    const paths = laidOut.edges.map((edge, i) => {
      putAt(links[i], edge.labels[0]);
      const path = document.createElementNS(SVG, "path");
      const parts = edge.sections.map((section) => {
        const points = [section.startPoint, ...(section.bendPoints || []), section.endPoint];
        return "M" + points.map(({ x, y }) => `${Number(x)},${Number(y)}`).join("L");
      });
      path.setAttribute("d", parts.join(""));
      return path;
    });
    lines.replaceChildren(...paths);
    canvas.style.width = `${laidOut.width}px`;
    canvas.style.height = `${laidOut.height}px`;
  }

  let zoom = 1;
  let newest = 0;
  let failed = false;

  function setZoom(value) {
    zoom = Math.min(ZOOM.max, Math.max(ZOOM.min, value));
    canvas.style.zoom = String(zoom);
  }

  function fit(least) {
    const width = parseFloat(canvas.style.width);
    setZoom(Math.max(least, Math.min(1, (view.clientWidth - 2) / width)));
  }

  // `kept` is the card the person just opened or closed: it stays where it is
  // on the screen, and the others move around it.
  async function layOut(kept) {
    if (failed) return;
    const mine = ++newest;
    const first = !canvas.classList.contains("estate-canvas--map");
    try {
      await document.fonts.ready;
      if (mine !== newest) return;
      const laidOut = await askWorker(toGraph());
      if (mine !== newest) return; // a card changed since; the next answer counts
      const before = kept && kept.getBoundingClientRect();
      draw(laidOut);
      showAsMap(true);
      if (before && !first) {
        const after = kept.getBoundingClientRect();
        view.scrollLeft += after.left - before.left;
        view.scrollTop += after.top - before.top;
      }
      if (first) {
        fit(ZOOM.firstMin);
        // Start in the middle: the corners of a layout are often empty.
        view.scrollLeft = (view.scrollWidth - view.clientWidth) / 2;
        view.scrollTop = (view.scrollHeight - view.clientHeight) / 2;
      }
      canvas.dataset.layout = "done";
    } catch {
      if (failed) return;
      failed = true;
      stopWorker(new Error("stopped"));
      showAsMap(false);
      canvas.dataset.layout = "failed";
      message.textContent =
        "The lines cannot be drawn. The cards and the list of links under them show the same.";
    }
  }

  zoomButtons.addEventListener("click", (event) => {
    const button = event.target.closest("[data-zoom]");
    if (!button) return;
    if (button.dataset.zoom === "fit") fit(ZOOM.min);
    else setZoom(button.dataset.zoom === "in" ? zoom * ZOOM.step : zoom / ZOOM.step);
  });

  // ---- what is inside a card -------------------------------------------

  function line(text, className) {
    const element = document.createElement("p");
    element.textContent = text;
    element.className = className || "estate-inside__more";
    return element;
  }

  function button(text, onClick) {
    const element = document.createElement("button");
    element.type = "button";
    element.textContent = text;
    element.addEventListener("click", onClick);
    return element;
  }

  async function openDetails(id, row) {
    await window.htmx.ajax("GET", "/ui/topology/node/" + encodeURIComponent(id), {
      target: "#node-drawer",
      swap: "outerHTML",
    });
    // The details take room from the map, or stand under it on a small screen.
    row.scrollIntoView({ block: "nearest", inline: "nearest" });
    document.getElementById("node-drawer").scrollIntoView({ block: "nearest" });
  }

  function nodeRow(node) {
    const row = document.createElement("li");
    const inside = node.child_count ? `, ${node.child_count.toLocaleString("en-US")} inside` : "";
    row.append(button(`${node.name} (${node.kind}${inside})`, () => openDetails(node.id, row)));
    return row;
  }

  async function readInside(group, cursor) {
    const query = new URLSearchParams({ group, limit: String(PAGE_SIZE) });
    if (cursor) query.set("cursor", cursor);
    // With this header an ended session answers 204 and says where to sign in.
    const answer = await fetch(`/ui/topology/api/expand?${query}`, {
      headers: { "HX-Request": "true", Accept: "application/json" },
      credentials: "same-origin",
    });
    const signIn = answer.headers.get("HX-Redirect");
    if (answer.status === 204 && signIn) {
      window.location.assign(signIn);
      return null;
    }
    if (answer.status !== 200) throw new Error(`the server answered ${answer.status}`);
    const page = await answer.json();
    if (!Array.isArray(page.nodes) || !Number.isInteger(page.total_count)) {
      throw new Error("the server sent no list");
    }
    return page;
  }

  // Adds the page after `cursor` to the list. `box` ends with one line that
  // says what is missing, so a cut-off list never looks complete.
  async function addPage(box, group, list, cursor) {
    // A pressed button goes away here, so the focus must move on afterwards.
    const pressed = box.lastElementChild.tagName === "BUTTON";
    box.lastElementChild.replaceWith(line("Loading…"));
    let page;
    try {
      page = await readInside(group, cursor);
    } catch {
      const retry = button("This cannot be read now. Try again.", () =>
        addPage(box, group, list, cursor),
      );
      retry.classList.add("estate-inside__more");
      box.lastElementChild.replaceWith(retry);
      if (pressed) retry.focus();
      layOut(box.parentElement);
      return;
    }
    if (!page) return; // on the way to the sign-in page
    const rows = page.nodes.map(nodeRow);
    list.append(...rows);
    const shown = list.childElementCount;
    const total = page.total_count.toLocaleString("en-US");
    let end;
    if (page.next_cursor) {
      end = button(`Show more (${shown.toLocaleString("en-US")} of ${total})`, () =>
        addPage(box, group, list, page.next_cursor),
      );
      end.classList.add("estate-inside__more");
    } else if (page.limit_reason === "changed" || shown !== page.total_count) {
      end = line("The list changed while it was read. Load the page again to see all of it.");
    } else {
      end = line(`All ${total} shown.`);
    }
    box.lastElementChild.replaceWith(end);
    if (pressed && rows.length) rows[0].firstElementChild.focus();
    layOut(box.parentElement);
  }

  for (const card of cards) {
    const toggle = card.querySelector(".estate-expand");
    if (!toggle) continue;
    const box = document.getElementById(toggle.getAttribute("aria-controls"));
    toggle.hidden = false;
    toggle.addEventListener("click", () => {
      const open = toggle.getAttribute("aria-expanded") !== "true";
      toggle.setAttribute("aria-expanded", String(open));
      box.hidden = !open;
      if (open && !box.childElementCount) {
        const list = document.createElement("ul");
        box.append(list, line("Loading…"));
        addPage(box, card.dataset.group, list, null);
      } else {
        layOut(card);
      }
    });
  }

  layOut();
})();
