// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// What the two maps of the estate page have in common: the whole estate
// (topology-estate.js) and a part of it (topology-estate-focus.js). It
// measures cards for elkjs, puts them where elkjs says, draws the lines as SVG
// and zooms.
//
// Names come from outside systems, so they go into the page as text only.

import { LIVE_ROOM } from "./topology-estate-live.js";

const SVG = "http://www.w3.org/2000/svg";
const ZOOM = { min: 0.25, max: 2, step: 1.25 };
// Below this zoom a card shows its name and its health only (styles.css).
const COMPACT_BELOW = 0.5;
const ARROW = { length: 9, half: 4.5 };

// The same input always gives the same places.
export const LAYERED = {
  "elk.algorithm": "layered",
  "elk.direction": "RIGHT",
  "elk.edgeRouting": "ORTHOGONAL",
  "elk.randomSeed": "1",
};

// How the page moves to another place. Some people get ill from movement, so
// their computer can ask for none.
export const motion = () =>
  window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth";

// Safari knows checkVisibility() only since 17.4, and MEHO supports 16.4.
export const isVisible = (element) =>
  Boolean(
    element &&
      (element.checkVisibility ? element.checkVisibility() : element.getClientRects().length > 0),
  );

// Runs `measure` while the cards look as they do on the map at the normal zoom.
// A layout must not depend on the zoom.
export function asOnTheMap(canvas, measure) {
  const wasMap = canvas.classList.contains("estate-canvas--map");
  const wasCompact = canvas.hasAttribute("data-compact");
  canvas.classList.add("estate-canvas--map");
  canvas.removeAttribute("data-compact");
  try {
    return measure();
  } finally {
    canvas.classList.toggle("estate-canvas--map", wasMap);
    canvas.toggleAttribute("data-compact", wasCompact);
  }
}

// `content` is a text, or elements that are on the page already.
export function button(content, onClick) {
  const element = document.createElement("button");
  element.type = "button";
  element.append(...[content].flat());
  element.addEventListener("click", onClick);
  return element;
}

// The size of a card without what is inside it. The head has a fixed width, so
// the size does not depend on what is inside the card or on what was open
// before. The health changes later and can then need more lines. The room for
// them is there from the start, so no card moves or covers another one. A
// removed node has no health, and so no `live`.
export function cardSize({ element, head, live }, kind) {
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
  return {
    width: head.offsetWidth + element.offsetWidth - element.clientWidth,
    height:
      head.offsetHeight +
      (live ? Math.max(0, LIVE_ROOM[kind] * rem - live.offsetHeight) : 0) +
      element.offsetHeight -
      element.clientHeight,
  };
}

export function putAt(element, place, border = { x: 0, y: 0 }) {
  if (!Number.isFinite(place?.x) || !Number.isFinite(place.y)) {
    throw new Error("the layout has no place");
  }
  element.style.left = `${place.x - border.x}px`;
  element.style.top = `${place.y - border.y}px`;
}

// A triangle with its tip at `tip`, coming from `from`.
function arrow(tip, from) {
  const length = Math.hypot(tip.x - from.x, tip.y - from.y) || 1;
  const [x, y] = [(tip.x - from.x) / length, (tip.y - from.y) / length];
  const back = { x: tip.x - x * ARROW.length, y: tip.y - y * ARROW.length };
  const corners = [
    tip,
    { x: back.x - y * ARROW.half, y: back.y + x * ARROW.half },
    { x: back.x + y * ARROW.half, y: back.y - x * ARROW.half },
  ];
  return "M" + corners.map((corner) => `${corner.x},${corner.y}`).join("L") + "Z";
}

// `lines` says for each of `edges` of the layout what its line stands for:
// `query` for the links behind it, `label` for a screen reader, `ends` with the
// ids of the two cards and `arrowAt`, the end ("start" or "end") with an arrow.
// `pick(query)` is the answer to a click, Enter or Space. Tab stops at one line
// only; topology-estate-keys.js goes to the others.
export function drawLines(drawing, edges, lines, pick, border = { x: 0, y: 0 }) {
  const drawn = edges.map((edge, i) => {
    const { query, label, ends, arrowAt } = lines[i];
    const parts = [];
    const tips = [];
    for (const section of edge.sections) {
      const points = [section.startPoint, ...(section.bendPoints || []), section.endPoint].map(
        ({ x, y }) => ({ x: x - border.x, y: y - border.y }),
      );
      parts.push("M" + points.map(({ x, y }) => `${x},${y}`).join("L"));
      if (arrowAt === "start") tips.push(arrow(points[0], points[1]));
      if (arrowAt === "end") tips.push(arrow(points.at(-1), points.at(-2)));
    }
    const element = document.createElementNS(SVG, "g");
    element.setAttribute("class", "estate-line");
    element.setAttribute("role", "button");
    element.setAttribute("tabindex", i ? "-1" : "0");
    element.setAttribute("aria-label", label);
    element.dataset.links = query;
    element.dataset.ends = ends.join(" ");
    // The line a person sees, its arrow, and a wide line that is easy to hit.
    for (const [part, path] of [["ink", parts], ["tip", tips], ["hit", parts]]) {
      if (!path.length) continue;
      const shape = document.createElementNS(SVG, "path");
      shape.setAttribute("class", `estate-line__${part}`);
      shape.setAttribute("d", path.join(""));
      element.append(shape);
    }
    element.addEventListener("click", () => pick(query));
    element.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault(); // Space would scroll the map
      pick(query);
    });
    return element;
  });
  drawing.replaceChildren(...drawn);
}

// Marks the lines that stand for the links `query`.
export function markLines(root, query) {
  for (const line of root.querySelectorAll(".estate-line")) {
    line.toggleAttribute("data-picked", line.dataset.links === query);
  }
}

// The zoom of one map. `buttons` holds [data-zoom] buttons, and `changed` is
// called after each change.
export function setUpZoom(canvas, view, buttons, changed = () => {}) {
  let zoom = 1;
  const own = {
    get value() {
      return zoom;
    },
    set(value) {
      zoom = Math.min(ZOOM.max, Math.max(ZOOM.min, value));
      // Not the CSS "zoom": with that a text can wrap differently at each zoom,
      // so the places would change, and every change costs a whole new page layout.
      canvas.style.transform = `scale(${zoom})`;
      // The room it takes when it scrolls. A transform does not change that.
      canvas.style.marginBottom = `${parseFloat(canvas.style.height) * (zoom - 1)}px`;
      canvas.style.marginRight = `${parseFloat(canvas.style.width) * (zoom - 1)}px`;
      // The styles make the text of a small card, and what has the focus, larger again.
      canvas.style.setProperty("--estate-zoom", String(zoom));
      canvas.toggleAttribute("data-compact", zoom < COMPACT_BELOW);
      changed();
    },
    // Makes the whole width fit, but no smaller than `least`.
    fit(least = ZOOM.min) {
      const width = parseFloat(canvas.style.width);
      own.set(Math.max(least, Math.min(1, (view.clientWidth - 2) / width)));
    },
  };
  buttons.addEventListener("click", (event) => {
    const pressed = event.target.closest("[data-zoom]")?.dataset.zoom;
    if (pressed === "fit") own.fit();
    else if (pressed) own.set(pressed === "in" ? zoom * ZOOM.step : zoom / ZOOM.step);
  });
  return own;
}
