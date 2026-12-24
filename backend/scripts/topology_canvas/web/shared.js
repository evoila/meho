// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

// What both candidates share: loading a scene, the elkjs worker, the keyboard
// rules and the details panel. Only the drawing differs between the two.

const CARD = { width: 200, height: 52 };
const query = new URLSearchParams(location.search);
export const batch = Number(query.get("batch") ?? 0);

// The benchmark reads this object.
export const bench = (window.__bench = { state: "loading", layouts: 0 });

export const nextFrame = () => new Promise((done) => requestAnimationFrame(done));

function show(text) {
  document.getElementById("map-status").textContent = text;
}

function startWorker() {
  let worker;
  const started = performance.now();
  const elk = new ELK({ workerFactory: () => (worker = new Worker("/elk-worker.min.js")) });
  const broken = new Promise((_, reject) => {
    worker.onerror = () => reject(new Error("the layout worker did not start"));
  });
  broken.catch(() => {});
  const ready = Promise.race([elk.knownLayoutAlgorithms(), broken]).then(() => {
    bench.workerStartMs = performance.now() - started;
  });
  ready.catch(() => {});
  return { elk, ready, broken, stop: () => worker.terminate() };
}

async function readScene() {
  const answer = await fetch(`/${query.get("scene")}.json`);
  if (answer.status !== 200) throw new Error(`the server answered ${answer.status}`);
  const scene = await answer.json();
  if (!Array.isArray(scene.nodes) || !Array.isArray(scene.edges)) {
    throw new Error("the server sent no map");
  }
  return scene;
}

function toElk(scene) {
  const byId = new Map(scene.nodes.map((n) => [n.id, { id: n.id, ...CARD }]));
  const children = [];
  for (const node of scene.nodes) {
    const box = byId.get(node.parent);
    if (!box) {
      children.push(byId.get(node.id));
      continue;
    }
    (box.children ??= []).push(byId.get(node.id));
    box.layoutOptions = { "elk.padding": "[top=64,left=12,bottom=12,right=12]" };
  }
  return {
    id: "root",
    layoutOptions: {
      "elk.algorithm": "layered",
      "elk.hierarchyHandling": "INCLUDE_CHILDREN",
      "elk.edgeRouting": "ORTHOGONAL",
      "org.eclipse.elk.json.shapeCoords": "ROOT",
      "org.eclipse.elk.json.edgeCoords": "ROOT",
    },
    children,
    edges: scene.edges.map((e) => ({ id: e.id, sources: [e.from], targets: [e.to] })),
  };
}

function place(scene, laidOut) {
  const info = new Map(scene.nodes.map((n) => [n.id, n]));
  const nodes = [];
  const walk = (children, depth) => {
    for (const { id, x, y, width, height, children: inner } of children ?? []) {
      nodes.push({ ...info.get(id), x, y, width, height, depth, box: Boolean(inner) });
      walk(inner, depth + 1);
    }
  };
  walk(laidOut.children, 0);
  const edges = laidOut.edges.map((edge) => {
    const points = edge.sections.flatMap((s) => [s.startPoint, ...(s.bendPoints ?? []), s.endPoint]);
    return {
      id: edge.id,
      from: edge.sources[0],
      to: edge.targets[0],
      path: "M" + points.map((p) => `${p.x},${p.y}`).join("L"),
    };
  });
  return { nodes, edges, width: laidOut.width, height: laidOut.height };
}

// Load the scene, lay it out in the worker and give the result to `draw`.
// Any failure ends in a message with the way to the table, never in an empty map.
export async function run(draw) {
  let worker;
  let timer;
  try {
    worker = startWorker();
    const [scene] = await Promise.all([readScene(), worker.ready]);
    if (!scene.nodes.length) {
      show("There are no nodes to show.");
      bench.state = "empty";
      return;
    }
    const limit = Number(query.get("limit") ?? 30_000);
    const tooLong = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error("the layout took too long")), limit);
    });
    const started = performance.now();
    const laidOut = await Promise.race([worker.elk.layout(toElk(scene)), worker.broken, tooLong]);
    bench.layoutMs = performance.now() - started;
    bench.layouts += 1;
    bench.layoutDone = performance.now();
    const placed = place(scene, laidOut);
    bench.size = [placed.width, placed.height];
    await draw(placed);
    const drawn = (selector) => document.querySelectorAll(selector).length;
    while (drawn(".map-node") < placed.nodes.length || drawn(".map-link") < placed.edges.length) {
      await nextFrame();
    }
    await nextFrame();
    await nextFrame();
    bench.drawnAt = performance.now();
    show(`${placed.nodes.length} nodes and ${placed.edges.length} links.`
      + (scene.complete === true ? "" : " The map is cut off. The table has everything."));
    bench.state = "drawn";
  } catch (error) {
    show(`The map cannot be drawn: ${error.message}. Use the table view.`);
    bench.state = "failed";
  } finally {
    clearTimeout(timer);
    worker?.stop();
  }
}

// Draw a long list a few items per frame, so that the page can answer in between.
export async function inSteps(items, add) {
  const size = batch || items.length || 1;
  for (let i = 0; i < items.length; i += size) {
    add(items.slice(i, i + size));
    await nextFrame();
  }
}

export const labelOf = (node) =>
  `${node.name}, ${node.kind}, ${node.health === "none" ? "no sensor" : `health ${node.health}`}`;
export const classOf = (node) => `map-node map-${node.health}${node.box ? " map-box" : ""}`;
export const detailOf = (node) =>
  node.health === "none" ? node.kind : `${node.kind} · ${node.health}`;

// One Tab stop for the whole map. Left and Right go through every node in
// reading order, Up and Down to the nearest node above or below.
export function keyboard(nodes) {
  const order = [...nodes].sort((a, b) => a.y - b.y || a.x - b.x);
  const at = new Map(order.map((node, i) => [node.id, i]));
  const vertical = (from, sign) => {
    const distance = (n) => Math.abs(n.y - from.y) + 2 * Math.abs(n.x - from.x);
    const there = order.filter((n) => (n.y - from.y) * sign > 0);
    return there.length ? there.reduce((a, b) => (distance(b) < distance(a) ? b : a)) : from;
  };
  const moves = {
    ArrowRight: (i) => order[Math.min(i + 1, order.length - 1)],
    ArrowLeft: (i) => order[Math.max(i - 1, 0)],
    ArrowDown: (i) => vertical(order[i], 1),
    ArrowUp: (i) => vertical(order[i], -1),
    Home: () => order[0],
    End: () => order[order.length - 1],
  };
  return { first: order[0].id, next: (id, key) => moves[key]?.(at.get(id)).id };
}

export function openDetails(node, returnTo) {
  const drawer = document.getElementById("node-drawer");
  drawer.textContent = labelOf(node);
  drawer.onkeydown = (event) => {
    if (event.key === "Escape") returnTo.focus();
  };
  drawer.focus();
}
