// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Draws a focused view of the estate page: the columns with their cards, the
// lines, and under the map the reasons as a list. The words come from
// topology-estate-focus-views.js. When the layout fails, the cards stay as
// lists next to each other and the reasons say how they belong together.
//
// Names come from outside systems, so they go into the page as text only.

import { button, cardSize, drawLines, LAYERED, putAt, setUpZoom } from "./topology-estate-draw.js";
import { showOnNode } from "./topology-estate-live.js";
import { askWorker } from "./topology-estate-worker.js";

const HEAD_ROOM = 56; // for the titles above the columns
const MAX_NAMED_LINKS = 100; // that one request for details names

// `pick(id)` and `pickLinks(query)` are the answers to a click.
export function setUpFocusMap({ pick, pickLinks }) {
  const view = document.getElementById("estate-focus-view");
  const canvas = document.getElementById("estate-focus-canvas");
  const columns = canvas.querySelector(".estate-focus__columns");
  const lines = canvas.querySelector(".estate-lines");
  const reasons = document.getElementById("estate-focus-reasons");
  const problem = document.getElementById("estate-focus-lines-problem");
  const zoomButtons = document.getElementById("estate-focus-zoom");
  const nodeTemplate = document.getElementById("estate-node-template");
  const zoom = setUpZoom(canvas, view, zoomButtons);

  let boxes = new Map(); // node id -> its card
  let newest = 0;

  function clear() {
    newest += 1;
    boxes = new Map();
    for (const part of [columns, lines, reasons]) part.replaceChildren();
    problem.textContent = "";
    showAsMap(false);
    view.hidden = true;
    delete canvas.dataset.layout;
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
    for (const element of canvas.querySelectorAll("[style]")) element.removeAttribute("style");
    lines.replaceChildren();
  }

  function makeCard(node) {
    const element = nodeTemplate.content.firstElementChild.cloneNode(true);
    element.dataset.node = node.id;
    element.classList.toggle("estate-node--root", Boolean(node.root));
    const name = element.querySelector(".estate-node__name");
    name.textContent = node.name;
    element.querySelector(".estate-node__kind").textContent = node.place;
    const note = element.querySelector(".estate-node__note");
    note.textContent = node.note;
    note.hidden = !node.note;
    element.querySelector(".estate-expand").remove();
    element.querySelector(".estate-inside").remove();
    if (node.health) showOnNode(element, node.health);
    // The free space of a card works like its name.
    element.addEventListener("click", () => pick(node.id));
    return {
      id: node.id,
      element,
      head: element.querySelector(".estate-head"),
      live: element.querySelector(".estate-live"),
      checked: false, // topology-estate-live.js reads its health
    };
  }

  function makeColumn({ id, title, main, cards, empty }) {
    const column = document.createElement("section");
    column.className = "estate-focus__column";
    column.dataset.column = id;
    column.toggleAttribute("data-main", Boolean(main));
    const heading = document.createElement("h3");
    heading.className = "estate-focus__column-title";
    heading.id = `estate-focus-column-${id}`;
    heading.textContent = title;
    column.setAttribute("aria-labelledby", heading.id);
    column.append(heading);
    if (cards.length) {
      const list = document.createElement("ul");
      list.className = "estate-nodes";
      for (const node of cards) {
        const box = makeCard(node);
        boxes.set(node.id, box);
        list.append(box.element);
      }
      column.append(list);
    } else {
      const nothing = document.createElement("p");
      nothing.className = "estate-focus__empty";
      nothing.textContent = empty;
      column.append(nothing);
    }
    return column;
  }

  function makeReasons({ title, items, none, numbered }) {
    const part = document.createElement("section");
    const heading = document.createElement("h4");
    heading.textContent = title;
    part.append(heading);
    if (!items.length) {
      const nothing = document.createElement("p");
      nothing.textContent = none;
      part.append(nothing);
      return part;
    }
    const list = document.createElement(numbered ? "ol" : "ul");
    for (const { id, name, links, text } of items) {
      const item = document.createElement("li");
      const words = document.createElement("span");
      words.textContent = text;
      if (id) item.append(button(name, () => pick(id)), words);
      else item.append(words, button("Show the evidence", () => pickLinks(queryFor(links))));
      list.append(item);
    }
    part.append(list);
    return part;
  }

  function queryFor(ids) {
    const query = new URLSearchParams(ids.slice(0, MAX_NAMED_LINKS).map((id) => ["edge", id]));
    if (ids.length > MAX_NAMED_LINKS) {
      query.set("left_out", String(ids.length - MAX_NAMED_LINKS));
    }
    return query.toString();
  }

  // ---- layout ---------------------------------------------------------------

  // What stands where nothing is: a side without an asset says so in its column.
  const emptyId = (group) => `empty-${group.id}`;
  const emptyText = (group) =>
    columns.querySelector(`[data-column="${group.id}"] .estate-focus__empty`);

  function toGraph({ groups, placed }, drawn) {
    const inColumn = (column) => ({ "elk.partitioning.partition": String(column) });
    const children = groups.flatMap((group) => {
      if (!group.cards.length) {
        const { offsetWidth: width, offsetHeight: height } = emptyText(group);
        const layoutOptions = inColumn(group.emptyColumn);
        return [{ id: emptyId(group), width, height, layoutOptions }];
      }
      return group.cards.map(({ id, column }) => ({
        id,
        ...cardSize(boxes.get(id), "node"),
        ...(column === undefined ? {} : { layoutOptions: inColumn(column) }),
      }));
    });
    const inColumns = groups.some(({ cards }) => cards.some(({ column }) => column !== undefined));
    return {
      id: "focus",
      layoutOptions: {
        ...LAYERED,
        "elk.padding": `[top=${placed ? HEAD_ROOM : 24},left=24,bottom=24,right=24]`,
        "elk.spacing.nodeNode": "16",
        "elk.spacing.componentComponent": "32",
        "elk.layered.spacing.nodeNodeBetweenLayers": "56",
        // The lines of one card start as one. A hundred next to each other would
        // need more room than the cards.
        "elk.layered.mergeEdges": "true",
        ...(inColumns
          ? { "elk.partitioning.activate": "true", "elk.separateConnectedComponents": "false" }
          : { "elk.aspectRatio": "1.6" }),
        // Half as high as the normal way when a hundred cards hang on one.
        ...(placed ? { "elk.layered.nodePlacement.strategy": "SIMPLE" } : {}),
      },
      children,
      edges: drawn.map(({ start, end }, i) => ({
        id: `focus-${i}`,
        sources: [start],
        targets: [end],
      })),
    };
  }

  function draw({ groups, lines: drawn, placed }, laidOut) {
    const places = new Map(laidOut.children.map((child) => [child.id, child]));
    for (const group of groups) {
      const parts = group.cards.length
        ? group.cards.map(({ id }) => [boxes.get(id).element, places.get(id)])
        : [[emptyText(group), places.get(emptyId(group))]];
      for (const [element, place] of parts) {
        putAt(element, place);
        // The lines end where the layout sees the edge of the card.
        element.style.height = `${place.height}px`;
      }
      if (!placed) continue;
      const left = Math.min(...parts.map(([, { x }]) => x));
      // A margin, not a place: the title stays in view when the map scrolls down.
      columns.querySelector(`[data-column="${group.id}"] h3`).style.marginInlineStart = `${left}px`;
    }
    const words = drawn.map(({ ids, label, arrowAt }) => ({ query: queryFor(ids), label, arrowAt }));
    drawLines(lines, laidOut.edges, words, pickLinks);
    canvas.style.width = `${laidOut.width}px`;
    canvas.style.height = `${laidOut.height}px`;
  }

  // Shows one card in the middle, or the start of a path on the left.
  function lookAt(focus, atStart) {
    const [inner, outer] = [boxes.get(focus).element, view].map((e) => e.getBoundingClientRect());
    view.scrollBy(
      atStart ? 0 : (inner.left + inner.right - outer.left - outer.right) / 2,
      (inner.top + inner.bottom - outer.top - outer.bottom) / 2,
    );
  }

  // Gives false when another view came in the meantime.
  async function show(focused) {
    clear();
    const mine = newest;
    if (!focused.groups.length) return true;
    columns.append(...focused.groups.map(makeColumn));
    columns.toggleAttribute("data-placed", Boolean(focused.placed));
    reasons.append(...focused.reasons.map(makeReasons));
    view.hidden = false;
    await layOut(focused, mine);
    return mine === newest;
  }

  async function layOut(focused, mine) {
    canvas.dataset.layout = "working";
    problem.replaceChildren();
    try {
      await document.fonts.ready;
      if (mine !== newest) return;
      // The cards must look as they will on the map to be measured.
      canvas.classList.add("estate-canvas--map");
      const graph = toGraph(focused, focused.lines);
      canvas.classList.remove("estate-canvas--map");
      const laidOut = await askWorker(graph);
      if (mine !== newest) return;
      draw(focused, laidOut);
      showAsMap(true);
      zoom.set(1);
      zoom.fit(0.8);
      const root = focused.groups.flatMap(({ cards }) => cards).find((one) => one.root);
      if (root) lookAt(root.id, focused.startAt === root.id);
      canvas.dataset.layout = "done";
    } catch {
      if (mine !== newest) return;
      showAsMap(false);
      canvas.dataset.layout = "failed";
      problem.replaceChildren(
        "The lines cannot be drawn. The list under the assets says how they belong together. ",
        button("Draw the map again", async () => {
          await layOut(focused, newest);
          const end = canvas.dataset.layout === "failed" ? problem.querySelector("button") : view;
          end?.focus({ preventScroll: true });
        }),
      );
    }
  }

  return { show, clear, canvas, boxes: () => boxes };
}
