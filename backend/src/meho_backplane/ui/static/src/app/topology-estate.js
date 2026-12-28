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
//   * shows details next to the map: of a card that the person picks, and of
//     the links behind a line. topology-estate-details.js fills the panel;
//   * opens the branch down to a node that the person searched, or that the
//     address names (?selected=). Back and Forward follow the address;
//   * changes to a focused view of one part of the estate and back
//     (topology-estate-focus.js). The map stays as it was meanwhile;
//   * marks what changed since a time (?drift=) and shows removed nodes
//     (topology-estate-drift.js);
//   * keeps the health on the cards up to date (topology-estate-live.js), and
//     draws the map again when the person presses "Apply changes";
//   * zooms. Moving around is the browser's own scrolling, so the keyboard
//     and touch work without code here. topology-estate-keys.js has the keys that
//     go from card to card, and topology-estate-minimap.js the minimap;
//   * saves the map as a picture (topology-estate-export.js);
//   * keeps the targets without nodes in a tray above the map, until the person
//     wants them on it (topology-estate-tray.js).
//
// It only reads. Names come from outside systems, so they go into the page
// as text (textContent), never as HTML.

import { closeDetails, loadDetails, sayInDetails } from "./topology-estate-details.js";
import {
  asOnTheMap,
  button,
  cardSize,
  drawLines,
  isVisible,
  LAYERED,
  markLines,
  putAt,
  setUpZoom,
} from "./topology-estate-draw.js";
import { setUpDrift } from "./topology-estate-drift.js";
import { setUpExport } from "./topology-estate-export.js";
import { setUpFind } from "./topology-estate-find.js";
import { readFocus, setUpFocus, writeFocus } from "./topology-estate-focus.js";
import { setUpKeys } from "./topology-estate-keys.js";
import { startLive } from "./topology-estate-live.js";
import { setUpMinimap } from "./topology-estate-minimap.js";
import { NotFound, readJson } from "./topology-estate-read.js";
import { setUpTray } from "./topology-estate-tray.js";
import { askWorker, stopWorker } from "./topology-estate-worker.js";

const PAGE_SIZE = 20;
// The most the map holds inside all open cards together. More would freeze the
// page for a moment at each step.
const MAX_NODES = 500;
const MAX_LINES = 500;
// Most links that one request for details names.
const MAX_NAMED_LINKS = 100;
const FIRST_ZOOM = 0.8; // the smallest one the map starts with
const UNASSIGNED = "unassigned"; // the group of the nodes without a target

// Why a node is not inside its parent. MEHO shows it one level up instead.
const PARENT_NOTES = {
  one: "",
  none: "",
  many: "Is inside more than one node",
  loop: "Its parents form a loop",
  missing: "Its parent is not known",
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
  const pickMessage = document.getElementById("estate-pick-message");
  const links = [...canvas.querySelectorAll(".estate-link")];
  for (const link of links) {
    // For the mouse, and for the list when there is no map. On the map the
    // keyboard has the line itself.
    link.append(button([...link.childNodes], () => pickLinks(lineBetweenTargets(link).query)));
  }
  // Fixed now: the details panel makes the map narrower later, and that must
  // not move the cards.
  const mapRatio = view.clientWidth / Math.max(window.innerHeight * 0.7, 1);
  const zoom = setUpZoom(canvas, view, zoomButtons, () => minimap.follow());
  const minimap = setUpMinimap({ view, zoom: () => zoom.value });

  // What the details panel shows: the id of a node or of a target without a
  // node, or the query for the links of a line.
  let picked = null;
  let pickedLinks = null;
  let pickedRemoved = null; // the card, when it is a removed node
  let pickedIn = null; // the button in the list of reasons, when it was that one

  // ---- cards -----------------------------------------------------------

  // A box is a target's card or, inside another box, a node's card.
  // `shown` holds the node boxes by node id.
  const shown = new Map();
  const targets = [...canvas.querySelectorAll(".estate-card")].map((element) => {
    const { group, node } = element.dataset;
    const title = element.querySelector(".estate-card__name");
    const box = makeBox(group, node || null, title.textContent, element, "group", null);
    title.append(button([...title.childNodes], () => pick(box)));
    return box;
  });

  function makeBox(id, node, name, element, asks, parent) {
    const box = {
      id,
      node, // the node it stands for; a target can be without one
      name,
      element,
      asks, // the name of the id in a request for what is inside
      parent,
      head: element.querySelector(".estate-head"),
      live: element.querySelector(".estate-live"),
      checked: false, // its health was read
      toggle: element.querySelector(".estate-expand"),
      visit: null, // set while the box is open; a new one each time
      children: new Map(),
      removed: new Map(), // the cards of removed nodes; only a target has some
      edges: new Map(),
      others: new Map(), // the ends of those edges that came without a card
      edgesCut: false,
      alone: new Set(), // nodes shown before their page was read
      page: null, // the last page that was read
      failure: null, // why the last read did not work
      reading: null, // ends when that page is there
      loading: false, // that page is on its way
    };
    // The free space of a card works like its name.
    element.addEventListener("click", (event) => {
      const on = event.target;
      if (on.closest("button, .estate-line")) return;
      if (on.closest(".estate-card, .estate-node") === element) pick(box);
    });
    if (box.toggle) {
      box.inside = element.querySelector(".estate-inside");
      box.status = box.inside.querySelector(".estate-inside__status");
      box.note = box.inside.querySelector(".estate-inside__links");
      box.list = box.inside.querySelector(".estate-nodes");
      box.lines = box.inside.querySelector(".estate-lines");
      box.toggle.hidden = false;
      box.toggle.addEventListener("click", () => {
        if (!box.visit) return open(box);
        stopLooking();
        close(box);
      });
    }
    return box;
  }

  function open(box) {
    box.visit = {};
    box.toggle.setAttribute("aria-expanded", "true");
    box.inside.hidden = false;
    box.reading = addPage(box, null);
  }

  // Forgets what was inside, so that opening it again reads it again.
  function forget(box) {
    box.visit = null;
    for (const child of box.children.values()) {
      forget(child);
      shown.delete(child.id);
    }
    for (const held of [box.children, box.edges, box.others, box.alone]) held.clear();
    box.edgesCut = false;
    box.page = null;
    box.failure = null;
    box.loading = false;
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

  const MAP_FULL = `The map holds at most ${MAX_NODES} nodes.`;
  class MapFull extends Error {}

  function line(text) {
    const element = document.createElement("p");
    element.textContent = text;
    return element;
  }

  function nodeBox(node, parent) {
    const element = nodeTemplate.content.firstElementChild.cloneNode(true);
    element.dataset.node = node.id;
    const name = element.querySelector(".estate-node__name");
    name.textContent = node.name;
    element.querySelector(".estate-node__kind").textContent = node.kind;
    const note = element.querySelector(".estate-node__note");
    note.textContent = Object.hasOwn(PARENT_NOTES, node.parent_state)
      ? PARENT_NOTES[node.parent_state]
      : "Its place is not known";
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
      inside.querySelector(".estate-lines").setAttribute("aria-label", `Links inside ${node.name}`);
    } else {
      toggle.remove();
      inside.remove();
    }
    const box = makeBox(node.id, node.id, node.name, element, "parent", parent);
    name.addEventListener("click", () => pick(box));
    if (picked === node.id && !canvas.querySelector("li[data-picked]")) mark(element);
    drift.mark(box);
    return box;
  }

  async function readInside(box, cursor) {
    const query = { [box.asks]: box.id, limit: String(PAGE_SIZE) };
    if (cursor) query.cursor = cursor;
    return readExpansion(query);
  }

  async function readExpansion(query) {
    const page = await readJson("/ui/topology/api/expand", query);
    if (!page) return null;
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
    live.lookAtNew();
    return added;
  }

  // Adds the page after `cursor`. The status line says what is missing, so a
  // cut-off list never looks complete.
  async function addPage(box, cursor) {
    const { visit } = box;
    // A pressed button goes away here, so the focus must move on afterwards.
    const pressed = box.status.querySelector("button") !== null;
    box.status.replaceChildren(line("Loading…"));
    box.loading = true;
    let added = [];
    try {
      const page = await readInside(box, cursor);
      if (!page || box.visit !== visit) return; // signs in again, or was closed
      added = addNodes(box, page);
      for (const node of page.nodes) box.alone.delete(node.id);
      box.page = page;
      sayWhatIsShown(box);
    } catch (error) {
      if (box.visit !== visit) return;
      box.failure = error;
      const why =
        error instanceof MapFull
          ? `${MAP_FULL} Hide another card, then try again.`
          : "This cannot be read now. Try again.";
      box.status.replaceChildren(
        button(why, () => {
          box.reading = addPage(box, cursor);
        }),
      );
    }
    box.loading = false;
    if (pressed) {
      const end = box.status.firstElementChild;
      const next = added.length ? added[0].element.querySelector("button") : end;
      (next.tagName === "BUTTON" ? next : box.toggle).focus({ preventScroll: true });
    }
    layOut(box.element);
  }

  function sayWhatIsShown(box) {
    const { page } = box;
    const count = box.children.size;
    const total = page.total_count.toLocaleString("en-US");
    let end;
    if (page.next_cursor) {
      end = button(`Show more (${count.toLocaleString("en-US")} of ${total})`, () => {
        box.reading = addPage(box, page.next_cursor);
      });
    } else if (page.limit_reason === "changed" || count !== page.total_count) {
      end = line("The list changed while it was read. Hide it and show it again to see all.");
    } else {
      end = line(`All ${total} shown.`);
    }
    box.status.replaceChildren(end);
  }

  // Shows one node inside `box` without the pages before it: in a target with
  // thousands of nodes, nobody can page to it.
  async function addAlone(box, node) {
    const { visit } = box;
    const inside = await readExpansion({ parent: node.id, limit: "1" });
    if (!inside || box.visit !== visit) return;
    addNodes(box, {
      nodes: [{ ...node, child_count: inside.total_count }],
      edges: [],
      other_nodes: [],
      edges_complete: !box.edgesCut,
    });
    box.alone.add(node.id);
    // While a page is read, the line says so and changes by itself.
    if (box.status.querySelector("button") || !box.page.next_cursor) sayWhatIsShown(box);
    layOut(box.element); // at once: a layout that is on its way has no place for it
  }

  // What a picture of the map says about it (topology-estate-export.js).
  function whatIsOnTheMap() {
    const onMap = tray.onMap();
    const boxes = [...onMap, ...shown.values()];
    const open = boxes.filter((box) => box.visit);
    return {
      targets: onMap.length,
      inTray: tray.count,
      nodes: shown.size,
      closed: boxes.filter((box) => box.toggle && !box.visit).length,
      reading: open.some((box) => box.loading),
      cutOff: open.filter((box) => box.children.size !== box.page?.total_count).length,
      linesLeft: open.some((box) => !box.note.hidden),
    };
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

  // Finds the lines to draw: box -> [{ from, to, ids }, ...], where `from` and
  // `to` are cards directly inside that box and `ids` are the links of the
  // line. A link between nodes deeper down joins the cards they are in. Two
  // cards have one line, however many links they have. Links to another target
  // are left out: the page has a line for them.
  function findLines() {
    const found = new Map();
    const joined = new Map();
    const visit = (box, target) => {
      let left = 0;
      for (const [id, [from, to]] of box.edges) {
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
        if (joined.has(key)) {
          joined.get(key).ids.add(id); // two open cards can both know a link
          continue;
        }
        if (joined.size === MAX_LINES) {
          left += 1;
          continue;
        }
        const drawn = { from: a[split], to: b[split], ids: new Set([id]) };
        joined.set(key, drawn);
        const holder = a[split - 1];
        if (!found.has(holder)) found.set(holder, []);
        found.get(holder).push(drawn);
      }
      if (box.visit) {
        const cut = box.edgesCut || box.alone.size > 0;
        const count = cut ? "Some" : left.toLocaleString("en-US");
        const are = left === 1 && !cut ? "link is" : "links are";
        box.note.textContent = `${count} more ${are} not drawn. The details of a node list them.`;
        box.note.hidden = !left && !cut;
      }
      for (const child of box.children.values()) visit(child, target);
    };
    for (const target of targets) visit(target, target);
    return found;
  }

  // What a line answers to a click, Enter or Space, and its name for a screen
  // reader.
  function lineBetweenCards({ from, to, ids }) {
    const named = [...ids].slice(0, MAX_NAMED_LINKS);
    const query = new URLSearchParams(named.map((id) => ["edge", id]));
    if (ids.size > named.length) query.set("left_out", String(ids.size - named.length));
    return {
      query: query.toString(),
      label: `${ids.size} link${ids.size === 1 ? "" : "s"} between ${from.name} and ${to.name}`,
      ends: [from.id, to.id],
    };
  }

  function lineBetweenTargets(link) {
    return {
      query: new URLSearchParams({ a: link.dataset.a, b: link.dataset.b }).toString(),
      label: link.textContent.replace(/\s+/g, " ").trim(),
      ends: [link.dataset.a, link.dataset.b],
    };
  }

  // ---- layout ----------------------------------------------------------

  function showAsMap(on) {
    canvas.classList.toggle("estate-canvas--map", on);
    view.classList.toggle("estate-view--map", on);
    zoomButtons.hidden = !on;
    for (const link of links) link.firstElementChild.tabIndex = on ? -1 : 0;
    if (on) {
      view.tabIndex = 0; // so that the arrow keys can scroll it
      return;
    }
    minimap.draw(null);
    view.removeAttribute("tabindex");
    canvas.removeAttribute("style");
    for (const element of canvas.querySelectorAll(".estate-card, .estate-node, .estate-link")) {
      element.removeAttribute("style");
    }
    for (const drawing of canvas.querySelectorAll(".estate-lines")) drawing.replaceChildren();
  }

  // All cards that stand in the card of this box.
  const cardsIn = (box) => [...box.children.values(), ...(box.removed?.values() || [])];

  function toElk(box, inner) {
    box.border = { x: box.element.clientLeft, y: box.element.clientTop };
    const { width, height } = cardSize(box, box.parent ? "node" : "target");
    const node = { id: box.id, width, height };
    const inside = cardsIn(box);
    if (!inside.length) return node;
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
      children: inside.map((child) => toElk(child, inner)),
      edges: (box.drawn = inner.get(box) || []).map(({ from, to }, i) => ({
        id: `inside-${box.id}-${i}`,
        sources: [from.id],
        targets: [to.id],
      })),
    };
  }

  function toGraph() {
    const inner = findLines();
    return {
      id: "estate",
      layoutOptions: {
        ...LAYERED,
        "elk.aspectRatio": String(mapRatio),
        "elk.padding": "[top=24,left=24,bottom=24,right=24]",
        "elk.spacing.nodeNode": "32",
        "elk.spacing.componentComponent": "32",
        "elk.layered.spacing.nodeNodeBetweenLayers": "48",
      },
      children: tray.onMap().map((target) => toElk(target, inner)),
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
  }

  function drawBoxes(boxes, laidOut, border) {
    const places = new Map(laidOut.children.map((child) => [child.id, child]));
    for (const box of boxes) {
      const place = places.get(box.id);
      putAt(box.element, place, border);
      const inside = cardsIn(box);
      const full = inside.length > 0;
      box.element.style.width = full ? `${place.width}px` : "";
      // Also when it is closed: the lines end where the layout sees its edge.
      box.element.style.height = `${place.height}px`;
      if (!full) continue;
      drawBoxes(inside, place, box.border);
      if (!box.lines) continue; // nothing in it but removed nodes
      drawLines(box.lines, place.edges || [], box.drawn.map(lineBetweenCards), pickLinks, box.border);
    }
  }

  function draw(laidOut) {
    drawBoxes(tray.onMap(), laidOut);
    links.forEach((link, i) => putAt(link, laidOut.edges[i].labels[0]));
    drawLines(lines, laidOut.edges, links.map(lineBetweenTargets), pickLinks);
    markLines(canvas, pickedLinks);
    canvas.style.width = `${laidOut.width}px`;
    canvas.style.height = `${laidOut.height}px`;
  }

  let newest = 0;
  let failed = false;
  // The map is hidden while a focused view is open, and hidden cards have no
  // size. So a layout waits until the map is there again.
  let late = true;

  // Scrolls no further than needed to show the end of a card, and never its
  // start out of view.
  function bringIntoView(card) {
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
    late = view.hidden;
    if (late) return;
    const mine = ++newest;
    const first = !canvas.classList.contains("estate-canvas--map");
    canvas.dataset.layout = "working";
    try {
      await document.fonts.ready;
      if (mine !== newest) return;
      const laidOut = await askWorker(asOnTheMap(canvas, toGraph));
      if (mine !== newest) return; // a card changed since; the next answer counts
      late = view.hidden;
      if (late) return;
      const before = kept && kept.getBoundingClientRect();
      draw(laidOut);
      showAsMap(true);
      minimap.draw(laidOut);
      zoom.set(zoom.value);
      if (first) {
        zoom.fit(FIRST_ZOOM);
        // Start in the middle: the corners of a layout are often empty.
        view.scrollLeft = (view.scrollWidth - view.clientWidth) / 2;
        view.scrollTop = (view.scrollHeight - view.clientHeight) / 2;
      } else if (before) {
        const after = kept.getBoundingClientRect();
        view.scrollLeft += after.left - before.left;
        view.scrollTop += after.top - before.top;
        bringIntoView(kept);
        const focused = document.activeElement;
        if (kept.contains(focused)) focused.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
      canvas.dataset.layout = "done";
    } catch {
      if (failed) return;
      late = view.hidden;
      if (late) return;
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

  // ---- what is picked: a card, or the links of a line --------------------

  // Turns out of date whatever was picked before and is still being read.
  let turn = 0;

  // The person does something else, so no card opens by itself any more.
  function stopLooking() {
    turn += 1;
    pickMessage.textContent = "";
  }

  function mark(element) {
    const marked = "li[data-picked]";
    for (const old of document.querySelectorAll(
      `:is(#estate-canvas, #estate-tray, #estate-removed-elsewhere) ${marked}`,
    )) {
      old.removeAttribute("data-picked");
      old.removeAttribute("aria-current");
    }
    if (!element) return;
    element.setAttribute("data-picked", "");
    element.setAttribute("aria-current", "true");
  }

  function setPicked(id, query, element) {
    picked = id;
    pickedLinks = query;
    pickedRemoved = null;
    pickedIn = document.activeElement?.closest?.("#estate-focus-reasons button") || null;
    mark(element);
    markLines(canvas, query);
    focus.mark(id, query);
  }

  // The address has the picked card, so it can be shared. The links of a line
  // can be a hundred ids, so they are only in the history of this browser.
  // `want` changes the view too: a focused one, or null for the map.
  function setAddress(id, query, want) {
    const url = new URL(window.location.href);
    if (want !== undefined) writeFocus(url, want);
    if (id) url.searchParams.set("selected", id);
    else url.searchParams.delete("selected");
    if (url.href !== window.location.href || (window.history.state?.links ?? null) !== query) {
      window.history.pushState(query ? { links: query } : null, "", url);
    }
    window.mehoTopology.syncViewLinks();
  }

  const idOf = (box) => box.node || box.id;

  async function pick(box) {
    stopLooking();
    setAddress(idOf(box), null);
    await showCard(box);
  }

  async function showCard(box) {
    setPicked(idOf(box), null, box.element);
    if (box.node) {
      const mine = await loadDetails("/ui/topology/node/" + encodeURIComponent(box.node));
      if (!mine) return;
    } else {
      sayInDetails(box.name, aboutTarget(box));
    }
    showNextToDetails(box.head);
  }

  // The details of a card without a node of its own.
  function aboutTarget(box) {
    if (box.id === UNASSIGNED) return "These nodes belong to no target. Open the card to see them.";
    if (box.toggle) {
      return "The map has no node for this target itself. Open the card to see what is inside.";
    }
    const lastRead = box.live.querySelector(".estate-note").textContent.trim();
    return `MEHO knows no nodes of this target, so there is nothing to show inside. ${lastRead}.`;
  }

  // The last known state of a removed node. Its details only read.
  async function showRemoved(card) {
    setPicked(card.node.id, null, card.element);
    pickedRemoved = card;
    const query = new URLSearchParams({ since: drift.since });
    const path = `/ui/topology/removed/${encodeURIComponent(card.node.id)}?${query}`;
    if (await loadDetails(path)) showNextToDetails(card.head);
  }

  // A node of a focused view.
  async function showNode(id) {
    if (!window.mehoTopology.NODE_ID.test(id)) return sayNotFound();
    if (drift.on) {
      const mine = turn;
      await drift.ready;
      if (mine !== turn) return;
      if (drift.removed(id)) return showRemoved(drift.removed(id));
    }
    setPicked(id, null, null);
    if (await loadDetails("/ui/topology/node/" + encodeURIComponent(id))) {
      document.getElementById("node-drawer").scrollIntoView({ block: "nearest" });
    }
  }

  // The details take room from the map, or stand under it on a small screen.
  function showNextToDetails(element) {
    element.scrollIntoView({ block: "nearest", inline: "nearest" });
    document.getElementById("node-drawer").scrollIntoView({ block: "nearest" });
  }

  async function pickLinks(query) {
    stopLooking();
    setAddress(null, query);
    await showLinks(query);
  }

  async function showLinks(query) {
    setPicked(null, query, null);
    if (await loadDetails(`/ui/topology/links?${query}`)) {
      document.getElementById("node-drawer").scrollIntoView({ block: "nearest" });
    }
  }

  function pickNothing() {
    stopLooking();
    setPicked(null, null, null);
  }

  // A node that is gone, one of another tenant and one that never existed.
  function sayNotFound() {
    pickNothing();
    closeDetails();
    pickMessage.textContent =
      "The selected node was not found. It may be gone, or you may not see it.";
    const url = new URL(window.location.href);
    url.searchParams.delete("selected");
    window.history.replaceState(null, "", url);
    window.mehoTopology.syncViewLinks();
  }

  // Opens the cards down to the node `id` and shows its details.
  async function reveal(id) {
    const mine = ++turn;
    pickMessage.textContent = "";
    if (id !== UNASSIGNED && !window.mehoTopology.NODE_ID.test(id)) return sayNotFound();
    let box = targets.find((target) => target.id === id || target.node === id) || shown.get(id);
    if (!box) {
      setPicked(id, null, null);
      pickMessage.textContent = "Looking for the node…";
      if (drift.on) {
        await drift.ready;
        if (mine !== turn) return;
        const card = drift.removed(id);
        if (card) return revealRemoved(card, mine);
      }
      let why;
      try {
        box = await openBranch(id, () => mine === turn);
        if (mine !== turn) return;
        why = "The map is older than this node. Load the page again.";
      } catch (error) {
        if (mine !== turn) return;
        if (error instanceof NotFound && !drift.failed) return sayNotFound();
        if (error instanceof NotFound) {
          // It may be a removed one. Nobody can tell now, so the address stays.
          pickMessage.textContent =
            "The selected node is not in the estate now. MEHO cannot tell if it was removed.";
          closeDetails();
          return;
        }
        if (!(error instanceof MapFull)) {
          // Not known is not the same as not there: the address stays.
          pickMessage.replaceChildren(
            "The node cannot be read now. ",
            button("Try again", () => reveal(id)),
          );
          closeDetails();
          return;
        }
        why = `${MAP_FULL} Hide a card to see this node on the map.`;
      }
      pickMessage.textContent = "";
      if (!box) {
        pickMessage.textContent = why;
        await loadDetails("/ui/topology/node/" + encodeURIComponent(id));
        return;
      }
    }
    tray.reveal(box);
    box.head.scrollIntoView({ block: "center", inline: "center" });
    box.element.querySelector("button").focus({ preventScroll: true });
    await showCard(box);
  }

  async function revealRemoved(card, mine) {
    pickMessage.textContent = "";
    await drift.show(card);
    if (mine !== turn) return;
    card.head.scrollIntoView({ block: "center", inline: "center" });
    card.element.querySelector("button").focus({ preventScroll: true });
    await showRemoved(card);
  }

  // Gives the box of the node, or null when it has no place on this map.
  async function openBranch(id, isWanted) {
    const found = await readJson("/ui/topology/api/branch", { node: id });
    if (!found) return null;
    if (!Array.isArray(found.branch) || !found.branch.length) throw new Error("no branch");
    let box = targets.find((target) => target.id === found.group);
    if (!box) return openPageOf(found.group);
    // So deep that the server leaves out the outermost nodes: there is no way
    // to say where the first one belongs.
    if (found.branch_complete !== true) return null;
    const top = box;
    for (const step of found.branch) {
      if (!box.toggle) return null;
      const failedBefore = box.visit && box.failure;
      if (!box.visit) open(box);
      await box.reading;
      if (isWanted() && !box.page && failedBefore) {
        box.reading = addPage(box, null);
        await box.reading;
      }
      if (!isWanted()) return null;
      if (!box.page) throw box.failure || new Error("the card cannot be read");
      if (!shown.has(step.id)) await addAlone(box, step);
      if (!isWanted()) return null;
      box = shown.get(step.id);
      if (!box) return null; // the person closed the card
    }
    await layOut(top.element);
    return box;
  }

  // With very many targets the page holds only some of them, sorted by id. The
  // page after the id just before this one starts with it.
  function openPageOf(group) {
    if (!("paged" in canvas.dataset)) return null;
    const before = group === UNASSIGNED ? "f".repeat(32) : previousId(group);
    const cursor = before.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, "$1-$2-$3-$4-$5");
    const url = new URL(window.location.href);
    if (url.searchParams.get("cursor") === cursor) return null;
    url.searchParams.set("cursor", cursor);
    window.location.assign(url);
    return new Promise(() => {}); // the page goes away
  }

  const previousId = (id) =>
    (BigInt("0x" + id.replaceAll("-", "")) - 1n).toString(16).padStart(32, "0");

  // Shows what the address and the history say: when the page opens, and on
  // Back and Forward.
  async function followAddress() {
    const { searchParams } = new URL(window.location.href);
    find.setText(searchParams.get("q") || "");
    drift.follow(searchParams);
    const selected = searchParams.get("selected");
    const query = window.history.state?.links;
    const focused = focus.follow(searchParams);
    if (!focused) {
      const mine = turn;
      await ready;
      if (turn !== mine) return;
    }
    if (query) {
      pickNothing();
      await showLinks(query);
    } else if (selected && focused) {
      stopLooking();
      await showNode(selected.toLowerCase());
    } else if (selected) {
      await reveal(selected.toLowerCase());
    } else {
      pickNothing();
      closeDetails();
    }
  }

  window.addEventListener("popstate", followAddress);

  // The card or the line whose details are shown, or null when it is not on the
  // map that the person sees.
  function pickedOnPage() {
    if (pickedIn?.isConnected) return pickedIn;
    if (pickedLinks !== null) {
      const lines = document.querySelectorAll(
        focus.current ? "#estate-focus-canvas .estate-line" : "#estate-canvas .estate-line",
      );
      const link = links.find((one) => lineBetweenTargets(one).query === pickedLinks);
      return (
        [...lines].find((one) => one.dataset.links === pickedLinks) ||
        (focus.current ? null : link?.querySelector("button")) ||
        null
      );
    }
    const box = focus.current
      ? focus.boxes().find(({ id }) => id === picked)
      : pickedRemoved || targets.find((one) => idOf(one) === picked) || shown.get(picked);
    return box?.element.querySelector("button") || null;
  }

  // Closes the details, also those that are on their way. The focus goes back to
  // what they were about, and never gets lost.
  function leaveDetails() {
    const back = pickedOnPage();
    closeDetails();
    pickNothing();
    setAddress(null, null);
    const map = document.getElementById(focus.current ? "estate-focus-view" : "estate-view");
    const next = [back, map].find(isVisible);
    next?.focus({ preventScroll: true });
    if (next === back) back?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  document.addEventListener("meho:topology-drawer-closed", leaveDetails);

  // The ends of a link in the details are nodes of this map.
  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("#node-drawer a[data-select-node]");
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    goTo(link.dataset.selectNode);
  });

  function goTo(id) {
    if (focus.has(id)) {
      stopLooking();
      setAddress(id, null);
      showNode(id);
    } else if (focus.current) {
      setAddress(id, null, null); // the map has it
      followAddress();
    } else {
      setAddress(id, null);
      reveal(id);
    }
  }

  // ---- a focused view instead of the map ---------------------------------

  let place = { left: 0, top: 0 }; // where the map was scrolled to

  function showMap(on, takeFocus) {
    if (on === !view.hidden) return;
    if (!on) place = { left: view.scrollLeft, top: view.scrollTop };
    view.hidden = !on;
    for (const element of [zoomButtons, minimap.button, message, again, tray.part, ...drift.parts]) element.classList.toggle("hidden", !on);
    if (!on) return;
    view.scrollTo(place.left, place.top);
    if (takeFocus) view.focus({ preventScroll: true });
    if (late) ready = drawMap();
  }

  function goFocus(want) {
    stopLooking();
    setAddress(picked, pickedLinks, want);
    followAddress();
  }

  const focus = setUpFocus({
    go: goFocus,
    showMap,
    // A target without a node and a removed node have details, but no place in
    // the graph.
    selected: () => (pickedRemoved || targets.some(({ id }) => id === picked) ? null : picked),
    pick(id) {
      stopLooking();
      setAddress(id, null);
      showNode(id);
    },
    pickLinks,
    lookAtNew: () => live.lookAtNew(),
  });

  // The details of a node have links to the focused views that start there.
  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("#node-drawer a[data-estate-focus]");
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    const want = readFocus(new URL(link.href).searchParams);
    // "Path from here" and "Path to here" keep the other end.
    if (want.mode === "path" && focus.current?.mode === "path") {
      want.focus ||= focus.current.focus;
      want.to ||= focus.current.to;
    }
    goFocus(want);
  });

  // The name filter of the table is this text too.
  const find = setUpFind(goTo, (text) => {
    const url = new URL(window.location.href);
    if (text) url.searchParams.set("q", text);
    else url.searchParams.delete("q");
    window.history.replaceState(window.history.state, "", url);
    window.mehoTopology.syncViewLinks();
  });

  // ---- what changed since a time ------------------------------------------

  function goDrift(value) {
    const url = new URL(window.location.href);
    if (value) url.searchParams.set("drift", value);
    else url.searchParams.delete("drift");
    if (url.href !== window.location.href) {
      window.history.pushState(window.history.state, "", url);
    }
    window.mehoTopology.syncViewLinks();
    drift.follow(url.searchParams);
  }

  // All marks are new, and so are the cards of the removed nodes. `known` is
  // false when the changes cannot be read.
  function afterDrift(known) {
    tray.place();
    if (!pickedRemoved) return;
    const card = drift.removed(picked);
    if (card) {
      pickedRemoved = card;
      mark(card.element);
      return;
    }
    pickNothing();
    closeDetails();
    if (!known) return; // it may still be a removed one: the address stays
    const url = new URL(window.location.href);
    url.searchParams.delete("selected");
    window.history.replaceState(window.history.state, "", url);
    window.mehoTopology.syncViewLinks();
  }

  // ---- "Apply changes" --------------------------------------------------

  // Loads the page again. The address keeps what is selected and the filters.
  // What it does not have goes along in the state of the browser history.
  document.getElementById("estate-apply").addEventListener("click", () => {
    const open = [];
    const visit = (box) => {
      if (!box.visit) return;
      open.push([box.id, box.children.size]);
      box.children.forEach(visit);
    };
    targets.forEach(visit);
    const { left, top } = view.hidden ? place : { left: view.scrollLeft, top: view.scrollTop };
    const map = { open, removed: drift.open(), all: tray.all, zoom: zoom.value, left, top };
    window.history.replaceState({ ...window.history.state, map }, "");
    window.location.reload();
  });

  // Gives what "Apply changes" kept, once.
  function takeKept() {
    const { map = null, links = null } = window.history.state || {};
    if (map) window.history.replaceState(links && { links }, "");
    return map;
  }

  // Opens the cards that were open, with as many nodes as they had. A card
  // that is gone is left out. Stops when the person does something else.
  async function reopen({ open: wasOpen, zoom: before, left, top }, mine) {
    zoom.set(before);
    for (const [id, count] of wasOpen) {
      const box = targets.find((target) => target.id === id) || shown.get(id);
      if (!box?.toggle || box.visit) continue;
      open(box);
      const { visit } = box;
      await box.reading;
      while (turn === mine && box.visit === visit && box.children.size < count && !box.failure) {
        if (!box.page?.next_cursor) break;
        box.reading = addPage(box, box.page.next_cursor);
        await box.reading;
      }
      if (turn !== mine) return;
    }
    await layOut();
    if (turn !== mine) return;
    view.scrollTo(left, top);
    view.focus({ preventScroll: true });
  }

  // Draws the map for the first time, or again when it could not be drawn while a
  // focused view was open. The first time the cards from before come back.
  async function drawMap() {
    const mine = turn;
    await layOut();
    if (!kept || failed || late || turn !== mine) return;
    const before = kept;
    kept = null;
    await reopen(before, mine);
  }

  const live = startLive({
    canvas,
    targets,
    boxes: () => [...shown.values(), ...focus.boxes()],
    view,
  });
  let kept = takeKept();
  let ready = Promise.resolve(); // ends when the map is drawn
  const drift = setUpDrift({
    canvas,
    targets,
    boxes: () => [...shown.values()],
    openWith: kept?.removed || [],
    go: goDrift,
    pick(card) {
      stopLooking();
      setAddress(card.node.id, null);
      showRemoved(card);
    },
    layOut,
    applied: afterDrift,
  });
  const tray = setUpTray({
    canvas,
    targets,
    hasChanges: (box) => drift.has(box.id),
    all: kept?.all === true,
    layOut,
  });
  setUpExport({ estate: canvas, onMap: whatIsOnTheMap, focused: () => focus.current, drift });
  setUpKeys({
    leave: leaveDetails,
    isPicked: () => picked !== null || pickedLinks !== null,
    minimap,
    say(text) {
      pickMessage.textContent = text;
    },
  });
  const { searchParams } = new URL(window.location.href);
  find.setText(searchParams.get("q") || "");
  drift.follow(searchParams);
  if (readFocus(searchParams)) {
    followAddress();
  } else {
    ready = drawMap();
    ready.then(() => {
      const { searchParams: now } = new URL(window.location.href);
      if (turn === 0 && (now.has("selected") || window.history.state?.links)) followAddress();
    });
  }
}
