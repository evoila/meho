// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

// Candidate "plain": real buttons on one layer that moves and scales, and one
// SVG for the links. No library besides elkjs.

import "./shared.css";
import { classOf, detailOf, inSteps, keyboard, labelOf, openDetails, run } from "./shared.js";

const SVG = "http://www.w3.org/2000/svg";
const map = document.getElementById("map");

function movable(view, width, height) {
  const at = { x: 0, y: 0, zoom: 1 };
  const apply = () => {
    view.style.transform = `translate(${at.x}px, ${at.y}px) scale(${at.zoom})`;
  };
  const zoomTo = (zoom, x, y) => {
    const next = Math.min(2, Math.max(0.02, zoom));
    at.x = x - ((x - at.x) * next) / at.zoom;
    at.y = y - ((y - at.y) * next) / at.zoom;
    at.zoom = next;
    apply();
  };
  map.addEventListener("wheel", (event) => {
    event.preventDefault();
    const box = map.getBoundingClientRect();
    const zoom = at.zoom * 2 ** (-event.deltaY * 0.002);
    zoomTo(zoom, event.clientX - box.x, event.clientY - box.y);
  }, { passive: false });
  let from = null;
  map.addEventListener("pointerdown", (event) => {
    if (event.button === 0) from = { x: event.clientX - at.x, y: event.clientY - at.y };
  });
  window.addEventListener("pointermove", (event) => {
    if (!from) return;
    at.x = event.clientX - from.x;
    at.y = event.clientY - from.y;
    apply();
  });
  window.addEventListener("pointerup", () => (from = null));

  const zoom = Math.min(1, (map.clientWidth * 0.9) / width, (map.clientHeight * 0.9) / height);
  Object.assign(at, {
    zoom,
    x: (map.clientWidth - width * zoom) / 2,
    y: (map.clientHeight - height * zoom) / 2,
  });
  apply();
  // Bring a node into view when the keyboard reaches it outside the visible part.
  return (node) => {
    const x = at.x + node.x * at.zoom;
    const y = at.y + node.y * at.zoom;
    const w = node.width * at.zoom;
    const h = node.height * at.zoom;
    if (x >= 0 && y >= 0 && x + w <= map.clientWidth && y + h <= map.clientHeight) return;
    at.x += map.clientWidth / 2 - x - w / 2;
    at.y += map.clientHeight / 2 - y - h / 2;
    apply();
  };
}

function button(node) {
  const element = document.createElement("button");
  element.type = "button";
  element.className = "plain-node";
  element.dataset.id = node.id;
  element.tabIndex = -1;
  element.setAttribute("aria-label", labelOf(node));
  Object.assign(element.style, {
    left: `${node.x}px`, top: `${node.y}px`, width: `${node.width}px`, height: `${node.height}px`,
    zIndex: node.box ? node.depth : 1000,
  });
  const card = document.createElement("div");
  card.className = classOf(node);
  for (const text of [node.name, detailOf(node)]) {
    card.appendChild(document.createElement("span")).textContent = text;
  }
  element.appendChild(card);
  return element;
}

run(async ({ nodes, edges, width, height }) => {
  const view = document.createElement("div");
  view.className = "plain-view";
  const links = document.createElementNS(SVG, "svg");
  links.setAttribute("aria-hidden", "true");
  links.style.zIndex = 999;
  view.appendChild(links);
  map.setAttribute("role", "group");
  map.setAttribute("aria-label", "Topology map. Use the arrow keys to move between nodes.");
  const reveal = movable(view, width, height);
  map.replaceChildren(view);

  const byId = new Map(nodes.map((node) => [node.id, node]));
  const keys = keyboard(nodes);
  let current = null;
  const elements = new Map();
  await inSteps(nodes, (some) => {
    const added = some.map((node) => [node.id, button(node)]);
    for (const [id, element] of added) elements.set(id, element);
    view.append(...added.map(([, element]) => element));
  });
  await inSteps(edges, (some) => {
    links.append(...some.map((edge) => {
      const path = document.createElementNS(SVG, "path");
      path.setAttribute("class", "map-link");
      path.setAttribute("d", edge.path);
      return path;
    }));
  });
  const setCurrent = (id) => {
    if (current) elements.get(current).tabIndex = -1;
    current = id;
    elements.get(id).tabIndex = 0;
  };
  setCurrent(keys.first);
  view.addEventListener("keydown", (event) => {
    const next = keys.next(event.target.dataset.id, event.key);
    if (!next) return;
    event.preventDefault();
    elements.get(next).focus({ preventScroll: true });
  });
  view.addEventListener("focusin", ({ target }) => {
    setCurrent(target.dataset.id);
    if (target.matches(":focus-visible")) reveal(byId.get(target.dataset.id));
  });
  view.addEventListener("click", (event) => {
    const element = event.target.closest("button");
    if (element) openDetails(byId.get(element.dataset.id), element);
  });
});
