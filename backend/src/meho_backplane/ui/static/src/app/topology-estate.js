// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The estate overview (templates/topology/estate.html). The page already
// holds a card for every target and every link between them. This script
//
//   * opens a card: what is inside comes as smaller cards in it, a page at a
//     time, and each of those can be opened the same way;
//   * asks the elkjs worker for a place for each card and link label, and
//     draws the lines as SVG paths. When that fails, the page is a grid of
//     cards and a list of links, and an open card holds a plain list;
//   * zooms. Moving around is the browser's own scrolling, so the keyboard
//     and touch work without code here.
//
// It only reads. Names come from outside systems, so they go into the page
// as text (textContent), never as HTML.

import { askWorker, stopWorker } from "./topology-estate-worker.js";

const PAGE_SIZE = 20;
// The most the map holds inside all open cards together. More would freeze the
// page for a moment at each step.
const MAX_NODES = 500;
const MAX_LINES = 500;
const ZOOM = { min: 0.25, max: 2, step: 1.25, firstMin: 0.8 };
const SVG = "http://www.w3.org/2000/svg";

// Why a node is not inside its parent. MEHO shows it one level up instead.
const PARENT_NOTES = {
  one: "",
  none: "",
  many: "Is inside more than one node",
  loop: "Its parents form a loop",
  missing: "Its parent is not known",
};

// The same input always gives the same places.
const LAYERED = {
  "elk.algorithm": "layered",
  "elk.direction": "RIGHT",
  "elk.edgeRouting": "ORTHOGONAL",
  "elk.randomSeed": "1",
};

const canvas = document.getElementById("estate-canvas");
if (canvas) start(); // else: no targets, or the server could not answer

function start() {
  const view = document.getElementById("estate-view");
  const lines = document.getElementById("estate-lines");
  const message = document.getElementById("estate-message");
  const again = document.getElementById("estate-again");
  const zoomButtons = document.getElementById("estate-zoom");
  const nodeTemplate = document.getElementById("estate-node-template");
  const links = [...canvas.querySelectorAll(".estate-link")];
  // Fixed now: the details panel makes the map narrower later, and that must
  // not move the cards.
  const mapRatio = view.clientWidth / Math.max(window.innerHeight * 0.7, 1);

  // ---- cards -----------------------------------------------------------

  // A box is a target's card or, inside another box, a node's card.
  // `shown` holds the node boxes by node id.
  const shown = new Map();
  const targets = [...canvas.querySelectorAll(".estate-card")].map((element) =>
    makeBox(element.dataset.group, element, "group", null),
  );

  function makeBox(id, element, asks, parent) {
    const box = {
      id,
      element,
      asks, // the name of the id in a request for what is inside
      parent,
      head: element.querySelector(".estate-head"),
      toggle: element.querySelector(".estate-expand"),
      visit: null, // set while the box is open; a new one each time
      children: new Map(),
      edges: new Map(),
      others: new Map(), // the ends of those edges that came without a card
      edgesCut: false,
    };
    if (box.toggle) {
      box.inside = element.querySelector(".estate-inside");
      box.status = box.inside.querySelector(".estate-inside__status");
      box.note = box.inside.querySelector(".estate-inside__links");
      box.list = box.inside.querySelector(".estate-nodes");
      box.lines = box.inside.querySelector(".estate-lines");
      box.toggle.hidden = false;
      box.toggle.addEventListener("click", () => (box.visit ? close(box) : open(box)));
    }
    return box;
  }

  function open(box) {
    box.visit = {};
    box.toggle.setAttribute("aria-expanded", "true");
    box.inside.hidden = false;
    addPage(box, null);
  }

  // Forgets what was inside, so that opening it again reads it again.
  function forget(box) {
    box.visit = null;
    for (const child of box.children.values()) {
      forget(child);
      shown.delete(child.id);
    }
    for (const held of [box.children, box.edges, box.others]) held.clear();
    box.edgesCut = false;
  }

  function close(box) {
    forget(box);
    box.toggle.setAttribute("aria-expanded", "false");
    box.inside.hidden = true;
    for (const part of [box.status, box.list, box.lines]) part.replaceChildren();
    box.note.hidden = true;
    layOut(box.element);
  }

  // ---- what is inside a card -------------------------------------------

  class MapFull extends Error {}

  function line(text) {
    const element = document.createElement("p");
    element.textContent = text;
    return element;
  }

  function button(text, onClick) {
    const element = document.createElement("button");
    element.type = "button";
    element.textContent = text;
    element.addEventListener("click", onClick);
    return element;
  }

  async function openDetails(id, element) {
    await window.htmx.ajax("GET", "/ui/topology/node/" + encodeURIComponent(id), {
      target: "#node-drawer",
      swap: "outerHTML",
    });
    // The details take room from the map, or stand under it on a small screen.
    element.scrollIntoView({ block: "nearest", inline: "nearest" });
    document.getElementById("node-drawer").scrollIntoView({ block: "nearest" });
  }

  function nodeBox(node, parent) {
    const element = nodeTemplate.content.firstElementChild.cloneNode(true);
    const name = element.querySelector(".estate-node__name");
    name.textContent = node.name;
    name.addEventListener("click", () => openDetails(node.id, element));
    element.querySelector(".estate-node__kind").textContent = node.kind;
    const note = element.querySelector(".estate-node__note");
    note.textContent = Object.hasOwn(PARENT_NOTES, node.parent_state) ? PARENT_NOTES[node.parent_state] : "Its place is not known";
    note.hidden = !note.textContent;
    const toggle = element.querySelector(".estate-expand");
    const inside = element.querySelector(".estate-inside");
    if (node.child_count) {
      inside.id = `estate-inside-${node.id}`;
      toggle.setAttribute("aria-controls", inside.id);
      toggle.querySelector(".estate-expand__count").textContent =
        node.child_count.toLocaleString("en-US");
      toggle.querySelector(".sr-only").textContent = node.name;
      inside.querySelector(".estate-nodes").setAttribute("aria-label", `Inside ${node.name}`);
    } else {
      toggle.remove();
      inside.remove();
    }
    return makeBox(node.id, element, "parent", parent);
  }

  async function readInside(box, cursor) {
    const query = new URLSearchParams({ [box.asks]: box.id, limit: String(PAGE_SIZE) });
    if (cursor) query.set("cursor", cursor);
    // With this header an ended session answers 204 and says where to sign in.
    const answer = await fetch(`/ui/topology/api/expand?${query}`, {
      headers: {
        "HX-Request": "true",
        Accept: "application/json",
        "Meho-Tenant": document.body.dataset.mehoTenant || "",
      },
      credentials: "same-origin",
    });
    const signIn = answer.headers.get("HX-Redirect");
    if (answer.status === 204 && signIn) {
      window.location.assign(signIn);
      return null;
    }
    if (answer.status === 409 && answer.headers.get("x-meho-tenant-changed")) {
      window.mehoPageTenant?.probeTenantChanged?.();
      throw new Error("the tenant changed");
    }
    if (answer.status !== 200) throw new Error(`the server answered ${answer.status}`);
    const page = await answer.json();
    if (
      ![page.nodes, page.edges, page.other_nodes].every(Array.isArray) ||
      !Number.isInteger(page.total_count)
    ) {
      throw new Error("the server sent no list");
    }
    return page;
  }

  // Makes the cards first and keeps them last: a bad page adds nothing.
  function addNodes(box, page) {
    for (const node of page.nodes) {
      if (typeof node?.id !== "string" || typeof node.name !== "string" || typeof node.kind !== "string") {
        throw new Error("the server sent a bad node");
      }
    }
    // A node that moved between two reads stays where it is.
    const added = page.nodes.filter(({ id }) => !shown.has(id)).map((node) => nodeBox(node, box));
    const edges = page.edges.map((edge) => [edge.id, [edge.from_node_id, edge.to_node_id]]);
    const others = page.other_nodes.map((node) => [node.id, node]);
    if (shown.size + added.length > MAX_NODES) throw new MapFull();
    for (const child of added) {
      box.children.set(child.id, child);
      shown.set(child.id, child);
    }
    for (const [id, ends] of edges) box.edges.set(id, ends);
    for (const [id, node] of others) box.others.set(id, node);
    box.edgesCut ||= page.edges_complete !== true;
    box.list.append(...added.map((child) => child.element));
    return added;
  }

  // Adds the page after `cursor`. The status line says what is missing, so a
  // cut-off list never looks complete.
  async function addPage(box, cursor) {
    const { visit } = box;
    // A pressed button goes away here, so the focus must move on afterwards.
    const pressed = box.status.querySelector("button") !== null;
    box.status.replaceChildren(line("Loading…"));
    let added = [];
    let end;
    try {
      const page = await readInside(box, cursor);
      if (!page || box.visit !== visit) return; // signs in again, or was closed
      added = addNodes(box, page);
      const count = box.children.size;
      const total = page.total_count.toLocaleString("en-US");
      if (page.next_cursor) {
        end = button(`Show more (${count.toLocaleString("en-US")} of ${total})`, () =>
          addPage(box, page.next_cursor),
        );
      } else if (page.limit_reason === "changed" || count !== page.total_count) {
        end = line("The list changed while it was read. Hide it and show it again to see all.");
      } else {
        end = line(`All ${total} shown.`);
      }
    } catch (error) {
      if (box.visit !== visit) return;
      const why =
        error instanceof MapFull
          ? `The map holds at most ${MAX_NODES} nodes. Hide another card, then try again.`
          : "This cannot be read now. Try again.";
      end = button(why, () => addPage(box, cursor));
    }
    box.status.replaceChildren(end);
    if (pressed) {
      const next = added.length ? added[0].element.querySelector("button") : end;
      (next.tagName === "BUTTON" ? next : box.toggle).focus({ preventScroll: true });
    }
    layOut(box.element);
  }

  // ---- lines inside a target -------------------------------------------

  // The boxes around a node, the target first and its own box last. A node
  // without a card counts as the open card it is directly inside.
  function pathTo(id, others) {
    let box = shown.get(id) || shown.get(others.get(id)?.parent_id);
    const path = [];
    for (; box; box = box.parent) path.unshift(box);
    return path;
  }

  // Finds the lines to draw: box -> [[from, to], ...], where `from` and `to`
  // are cards directly inside that box. A link between nodes deeper down joins
  // the cards they are in. Two cards have one line, however many links they
  // have. Links to another target are left out: the page has a line for them.
  function findLines() {
    const found = new Map();
    const joined = new Set();
    const visit = (box, target) => {
      let left = 0;
      for (const [from, to] of box.edges.values()) {
        const groups = [box.others.get(from)?.group, box.others.get(to)?.group];
        if (groups.some((group) => group !== undefined && group !== target.id)) continue;
        const [a, b] = [pathTo(from, box.others), pathTo(to, box.others)];
        let split = 0;
        while (split < a.length && a[split] === b[split]) split += 1;
        // Not on the map, or one end is inside the other.
        if (!split || split === a.length || split === b.length) {
          left += 1;
          continue;
        }
        const key = [a[split].id, b[split].id].sort().join(" ");
        if (joined.has(key)) continue;
        if (joined.size === MAX_LINES) {
          left += 1;
          continue;
        }
        joined.add(key);
        const holder = a[split - 1];
        if (!found.has(holder)) found.set(holder, []);
        found.get(holder).push([a[split].id, b[split].id]);
      }
      if (box.visit) {
        const count = box.edgesCut ? "Some" : left.toLocaleString("en-US");
        const are = left === 1 && !box.edgesCut ? "link is" : "links are";
        box.note.textContent = `${count} more ${are} not drawn. The details of a node list them.`;
        box.note.hidden = !left && !box.edgesCut;
      }
      for (const child of box.children.values()) visit(child, target);
    };
    for (const target of targets) visit(target, target);
    return found;
  }

  // ---- layout ----------------------------------------------------------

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
    for (const element of canvas.querySelectorAll(".estate-card, .estate-node, .estate-link")) {
      element.removeAttribute("style");
    }
    for (const drawing of canvas.querySelectorAll(".estate-lines")) drawing.replaceChildren();
  }

  function toElk(box, inner) {
    const { element, head } = box;
    // The head has a fixed width, so its size does not depend on what is
    // inside the card or on what was open before.
    box.border = { x: element.clientLeft, y: element.clientTop };
    const width = head.offsetWidth + element.offsetWidth - element.clientWidth;
    const height = head.offsetHeight + element.offsetHeight - element.clientHeight;
    const node = { id: box.id, width, height };
    if (!box.children.size) return node;
    return {
      ...node,
      layoutOptions: {
        ...LAYERED,
        "elk.aspectRatio": "1.6",
        "elk.padding": `[top=${height},left=16,bottom=16,right=16]`,
        "elk.nodeSize.constraints": "MINIMUM_SIZE",
        "elk.nodeSize.minimum": `(${width},${height})`,
        "elk.spacing.nodeNode": "16",
        "elk.spacing.componentComponent": "16",
        "elk.layered.spacing.nodeNodeBetweenLayers": "32",
      },
      children: [...box.children.values()].map((child) => toElk(child, inner)),
      edges: (inner.get(box) || []).map(([from, to], i) => ({
        id: `inside-${box.id}-${i}`,
        sources: [from],
        targets: [to],
      })),
    };
  }

  function toGraph() {
    // Cards and labels must look as they will on the map to be measured.
    const before = canvas.classList.contains("estate-canvas--map");
    canvas.classList.add("estate-canvas--map");
    const inner = findLines();
    const graph = {
      id: "estate",
      layoutOptions: {
        ...LAYERED,
        "elk.aspectRatio": String(mapRatio),
        "elk.padding": "[top=24,left=24,bottom=24,right=24]",
        "elk.spacing.nodeNode": "32",
        "elk.spacing.componentComponent": "32",
        "elk.layered.spacing.nodeNodeBetweenLayers": "48",
      },
      children: targets.map((target) => toElk(target, inner)),
      edges: links.map((link, i) => ({
        id: `link-${i}`,
        sources: [link.dataset.a],
        targets: [link.dataset.b],
        labels: [
          {
            id: `label-${i}`,
            text: "links", // ELK leaves out a label without a text
            width: link.offsetWidth,
            height: link.offsetHeight,
            layoutOptions: { "elk.edgeLabels.inline": "true", "elk.edgeLabels.placement": "CENTER" },
          },
        ],
      })),
    };
    canvas.classList.toggle("estate-canvas--map", before);
    return graph;
  }

  function putAt(element, place, border = { x: 0, y: 0 }) {
    if (!Number.isFinite(place?.x) || !Number.isFinite(place.y)) {
      throw new Error("the layout has no place");
    }
    element.style.left = `${place.x - border.x}px`;
    element.style.top = `${place.y - border.y}px`;
  }

  function drawLines(drawing, edges, border = { x: 0, y: 0 }) {
    const paths = edges.map((edge) => {
      const path = document.createElementNS(SVG, "path");
      const parts = edge.sections.map((section) => {
        const points = [section.startPoint, ...(section.bendPoints || []), section.endPoint];
        return "M" + points.map(({ x, y }) => `${x - border.x},${y - border.y}`).join("L");
      });
      path.setAttribute("d", parts.join(""));
      return path;
    });
    drawing.replaceChildren(...paths);
  }

  function drawBoxes(boxes, laidOut, border) {
    const places = new Map(laidOut.children.map((child) => [child.id, child]));
    for (const box of boxes) {
      const place = places.get(box.id);
      putAt(box.element, place, border);
      const full = box.children.size > 0;
      box.element.style.width = full ? `${place.width}px` : "";
      box.element.style.height = full ? `${place.height}px` : "";
      if (!full) continue;
      drawBoxes(box.children.values(), place, box.border);
      drawLines(box.lines, place.edges || [], box.border);
    }
  }

  function draw(laidOut) {
    drawBoxes(targets, laidOut);
    links.forEach((link, i) => putAt(link, laidOut.edges[i].labels[0]));
    drawLines(lines, laidOut.edges);
    canvas.style.width = `${laidOut.width}px`;
    canvas.style.height = `${laidOut.height}px`;
  }

  let zoom = 1;
  let newest = 0;
  let failed = false;

  function setZoom(value) {
    zoom = Math.min(ZOOM.max, Math.max(ZOOM.min, value));
    // Not the CSS "zoom": with that a text can wrap differently at each zoom,
    // so the places would change, and every change costs a whole new page layout.
    canvas.style.transform = `scale(${zoom})`;
    // The room it takes when it scrolls. A transform does not change that.
    canvas.style.marginBottom = `${parseFloat(canvas.style.height) * (zoom - 1)}px`;
    canvas.style.marginRight = `${parseFloat(canvas.style.width) * (zoom - 1)}px`;
  }

  function fit(least) {
    const width = parseFloat(canvas.style.width);
    setZoom(Math.max(least, Math.min(1, (view.clientWidth - 2) / width)));
  }

  // Scrolls no further than needed to show the end of a card, and never its
  // start out of view.
  function reveal(card) {
    const [inner, outer] = [card.getBoundingClientRect(), view.getBoundingClientRect()];
    const step = (start, end) => Math.max(0, Math.min(start, end) + 16);
    view.scrollBy(
      step(inner.left - outer.left - 32, inner.right - outer.right),
      step(inner.top - outer.top - 32, inner.bottom - outer.bottom),
    );
  }

  // `kept` is the card the person just opened or closed: it stays where it is
  // on the screen when its inside fits there, and the others move around it.
  async function layOut(kept) {
    if (failed) return;
    const mine = ++newest;
    const first = !canvas.classList.contains("estate-canvas--map");
    canvas.dataset.layout = "working";
    try {
      await document.fonts.ready;
      if (mine !== newest) return;
      const laidOut = await askWorker(toGraph());
      if (mine !== newest) return; // a card changed since; the next answer counts
      const before = kept && kept.getBoundingClientRect();
      draw(laidOut);
      showAsMap(true);
      setZoom(zoom);
      if (first) {
        fit(ZOOM.firstMin);
        // Start in the middle: the corners of a layout are often empty.
        view.scrollLeft = (view.scrollWidth - view.clientWidth) / 2;
        view.scrollTop = (view.scrollHeight - view.clientHeight) / 2;
      } else if (before) {
        const after = kept.getBoundingClientRect();
        view.scrollLeft += after.left - before.left;
        view.scrollTop += after.top - before.top;
        reveal(kept);
        const focused = document.activeElement;
        if (kept.contains(focused)) focused.scrollIntoView({ block: "nearest", inline: "nearest" });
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
      again.hidden = false;
    }
  }

  again.addEventListener("click", async () => {
    failed = false;
    message.textContent = "";
    again.hidden = true;
    await layOut();
    // The button went away, so the focus moves on.
    (failed ? again : view).focus({ preventScroll: true });
  });

  zoomButtons.addEventListener("click", (event) => {
    const pressed = event.target.closest("[data-zoom]");
    if (!pressed) return;
    if (pressed.dataset.zoom === "fit") fit(ZOOM.min);
    else setZoom(pressed.dataset.zoom === "in" ? zoom * ZOOM.step : zoom / ZOOM.step);
  });

  layOut();
}
