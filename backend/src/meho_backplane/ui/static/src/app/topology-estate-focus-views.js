// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Turns an answer of /ui/topology/api/focus into what the focused view of the
// estate page shows: its title, a summary, what is missing, the cards, the
// lines and the reasons. It touches no page. A bad answer throws, so it never
// looks like an empty one.
//
// An edge reads "`from` depends on `to`". So a cause stands on the left and
// what it can reach on the right, and an arrow points to what a card depends on.

// The most the map draws. The list under it has all assets of the answer.
export const MAX_CARDS = 300;
export const MAX_LINES = 500;
// Most cards on top of each other. More of the same step stand next to them.
const COLUMN_SIZE = 20;

const count = (number) => number.toLocaleString("en-US");
const plural = (number, one, more = `${one}s`) => `${count(number)} ${number === 1 ? one : more}`;

function must(good) {
  if (!good) throw new Error("the server sent a bad answer");
}

const isText = (value) => typeof value === "string" && value !== "";

function mustBeGraph({ nodes, edges }) {
  must(Array.isArray(nodes) && Array.isArray(edges));
  must(nodes.every((node) => isText(node?.id) && isText(node.kind) && isText(node.name)));
  const ids = new Set(nodes.map(({ id }) => id));
  must(ids.size === nodes.length);
  must(
    edges.every(
      (edge) =>
        isText(edge?.id) &&
        isText(edge.kind) &&
        ids.has(edge.from_node_id) &&
        ids.has(edge.to_node_id),
    ),
  );
}

// ---- cards and lines ------------------------------------------------------

function card(node, note = "") {
  const place = node.target_name ? `${node.kind} in ${node.target_name}` : node.kind;
  return { id: node.id, name: node.name, place, note };
}

const KIND_WORDS = { "same-as": "is the same thing as", "backed-up-by": "is backed up by" };
const relationWords = (kind) =>
  Object.hasOwn(KIND_WORDS, kind) ? KIND_WORDS[kind] : kind.replace(/[._-]/g, " ");

// One line for all edges that go the same way between two cards. `important`
// holds the ids of the edges that must not be left out. A cause is on the left,
// unless `leftOf` says something else.
function makeLines(edges, cards, important = new Set(), leftOf = (edge) => edge.to_node_id) {
  const names = new Map(cards.map(({ id, name }) => [id, name]));
  const lines = new Map();
  let left = 0;
  const ordered = [
    ...edges.filter(({ id }) => important.has(id)),
    ...edges.filter(({ id }) => !important.has(id)),
  ];
  for (const edge of ordered) {
    const { id, from_node_id: from, to_node_id: to, kind } = edge;
    const key = `${from} ${to}`;
    const known = lines.get(key);
    if (known) {
      known.ids.push(id);
      known.kinds.add(kind);
    } else if (from === to || !names.has(from) || !names.has(to) || lines.size === MAX_LINES) {
      left += 1;
    } else {
      lines.set(key, { from, to, start: leftOf(edge), ids: [id], kinds: new Set([kind]) });
    }
  }
  const drawn = [...lines.values()].map(({ from, to, start, ids, kinds }) => ({
    start,
    end: start === from ? to : from,
    ids,
    label: `${names.get(from)} ${[...kinds].map(relationWords).join(" and ")} ${names.get(to)}`,
    // "The same thing" has no direction.
    arrowAt: kinds.size === 1 && kinds.has("same-as") ? null : start === to ? "start" : "end",
  }));
  return { lines: drawn, left };
}

function sayWhatIsNotDrawn(cardsLeft, linesLeft) {
  const said = [];
  if (cardsLeft) {
    said.push(
      `The map draws ${count(MAX_CARDS)} assets. ` +
        `${plural(cardsLeft, "more asset is", "more assets are")} only in the list under it.`,
    );
  }
  if (linesLeft) {
    said.push(
      `${plural(linesLeft, "more link is", "more links are")} not drawn. ` +
        "The details of an asset list its links.",
    );
  }
  return said;
}

// ---- around one asset -----------------------------------------------------

const SIDE_LIMITS = {
  node_limit: (what) => `There are too many ${what} for one view. Only the nearest are here.`,
  edge_limit: (what) => `The ${what} have too many links for one view. Some of them are missing.`,
  time_limit: (what) => `Reading the ${what} took too long. Some of them are missing.`,
};

function sayWhatIsMissing(side, what, hops, maxHops) {
  if (side.complete) return [];
  if (side.limit_reason !== "hop_limit") {
    must(Object.hasOwn(SIDE_LIMITS, side.limit_reason));
    return [SIDE_LIMITS[side.limit_reason](what)];
  }
  const far = `There are more ${what} than the ones up to ${plural(hops, "step")} away.`;
  return [
    hops < maxHops
      ? `${far} Choose more steps to see them.`
      : `${far} This view goes no further. Pick an asset at the end and look from there.`,
  ];
}

const SIDES = {
  upstream: { title: "Dependencies", what: "dependencies", none: "MEHO knows no dependency." },
  downstream: {
    title: "Affected systems",
    what: "affected systems",
    none: "MEHO knows nothing that depends on it.",
  },
};

// The columns of the map from left to right, as numbers for elkjs. A step with
// many cards gets more than one.
function numberColumns(upstream, downstream) {
  const chunks = (nodes, side) => {
    const steps = Map.groupBy(nodes, (node) => node[side].hops);
    return [...steps.keys()]
      .sort((a, b) => a - b)
      .flatMap((step) => {
        const all = steps.get(step);
        const parts = Math.ceil(all.length / COLUMN_SIZE);
        return Array.from({ length: parts }, (_, i) =>
          all.slice(i * COLUMN_SIZE, (i + 1) * COLUMN_SIZE),
        );
      });
  };
  const [left, right] = [chunks(upstream, "upstream"), chunks(downstream, "downstream")];
  const columns = new Map();
  const middle = Math.max(left.length, 1);
  left.forEach((nodes, i) => nodes.forEach(({ id }) => columns.set(id, middle - 1 - i)));
  right.forEach((nodes, i) => nodes.forEach(({ id }) => columns.set(id, middle + 1 + i)));
  return { columns, middle };
}

function aroundOne(answer, { mode, hops, maxHops }) {
  mustBeGraph(answer);
  const [root, ...others] = answer.nodes;
  must(root?.id === answer.root_id);
  const main = mode === "impact" ? "downstream" : "upstream";
  for (const side of [answer.upstream, answer.downstream]) {
    must(typeof side?.complete === "boolean" && Number.isInteger(side.returned_count));
  }
  // A node on both sides has one card: where it is nearer, or on the main side.
  const sideOf = ({ upstream, downstream }) => {
    must(upstream || downstream);
    if (!upstream || !downstream) return upstream ? "upstream" : "downstream";
    if (upstream.hops === downstream.hops) return main;
    return upstream.hops < downstream.hops ? "upstream" : "downstream";
  };
  // The nearest first, so what is not drawn is the furthest away.
  const drawn = others.slice(0, MAX_CARDS - 1);
  const on = { upstream: [], downstream: [] };
  for (const node of drawn) on[sideOf(node)].push(node);
  const { columns, middle } = numberColumns(on.upstream, on.downstream);

  const column = (side) => {
    const { title, what, none } = SIDES[side];
    const { returned_count: number, complete } = answer[side];
    const elsewhere = `No other ${what} than the assets on the other side.`;
    return {
      id: side,
      title: `${title} (${complete ? "" : "at least "}${count(number)})`,
      main: side === main,
      cards: on[side].map((node) => ({
        ...card(node, `${plural(node[side].hops, "step")} away${node.upstream && node.downstream ? ", on both sides" : ""}`),
        column: columns.get(node.id),
      })),
      empty: number ? elsewhere : complete ? none : `The ${what} are not known.`,
      emptyColumn: middle + (side === "upstream" ? -1 : 1),
    };
  };
  const groups = [
    column("upstream"),
    {
      id: "root",
      title: "Selected asset",
      cards: [{ ...card(root), column: middle, root: true }],
    },
    column("downstream"),
  ];
  const cards = groups.flatMap((group) => group.cards);
  const steps = new Set(
    others.flatMap(({ upstream, downstream }) =>
      [upstream, downstream].filter(Boolean).map((reach) => reach.via_edge_id),
    ),
  );
  const { lines, left } = makeLines(answer.edges, cards, steps);

  const { returned_count: affected, complete: allAffected } = answer.downstream;
  const { returned_count: needed, complete: allNeeded } = answer.upstream;
  const howMany = (number, all) => `${all ? "" : "at least "}${plural(number, "asset")}`;
  const summary =
    mode === "impact"
      ? affected
        ? `If ${root.name} fails, ${howMany(affected, allAffected)} can be affected.`
        : allAffected
          ? `MEHO knows nothing that depends on ${root.name}.`
          : `MEHO does not know what depends on ${root.name}.`
      : needed
        ? `When ${root.name} has a problem, the cause can be in ${howMany(needed, allNeeded)} that it depends on.`
        : allNeeded
          ? `MEHO knows nothing that ${root.name} depends on.`
          : `MEHO does not know what ${root.name} depends on.`;
  const missing = [main, main === "upstream" ? "downstream" : "upstream"].flatMap((side) =>
    sayWhatIsMissing(answer[side], SIDES[side].what, hops, maxHops),
  );
  if (answer.root_in_loop) missing.push(`${root.name} is part of a loop: it depends on itself.`);
  return {
    title: mode === "impact" ? `Impact of ${root.name}` : `Root cause: what ${root.name} depends on`,
    names: [[root.id, root.name]],
    summary,
    missing: [...missing, ...sayWhatIsNotDrawn(others.length - drawn.length, left)],
    groups,
    placed: true,
    lines,
    reasons: (main === "upstream" ? ["upstream", "downstream"] : ["downstream", "upstream"]).map(
      (side) => ({
        title: SIDES[side].title,
        none: SIDES[side].none,
        items: others
          .filter((node) => node[side])
          .map((node) => {
            must(isText(node[side].explanation));
            return { id: node.id, name: node.name, text: node[side].explanation };
          }),
      }),
    ),
  };
}

// ---- from one asset to another --------------------------------------------

const SEARCH_LIMITS = {
  hop_limit: (hops) =>
    `MEHO found no path of up to ${plural(hops, "step")}. There may be a longer one.`,
  frontier_limit: () =>
    "Too many assets are around both of them, so MEHO stopped the search. There may be a path.",
  time_limit: () => "The search took too long, so MEHO stopped it. There may be a path.",
};

function pathBetween(answer, { hops, maxHops }) {
  const { from_node: from, to_node: to, status, nodes, edges } = answer;
  must(isText(from?.id) && isText(from.name) && isText(to?.id) && isText(to.name));
  const view = {
    title: `Path from ${from.name} to ${to.name}`,
    names: [
      [from.id, from.name],
      [to.id, to.name],
    ],
    missing: [],
    groups: [],
    lines: [],
    reasons: [],
  };
  if (status === "no_path") {
    return {
      ...view,
      summary:
        `No path found between ${from.name} and ${to.name}. ` +
        "MEHO read everything that is connected to one of them, and the other one is not there.",
    };
  }
  if (status === "limit_reached") {
    must(Object.hasOwn(SEARCH_LIMITS, answer.limit_reason));
    return {
      ...view,
      summary: "",
      missing: [SEARCH_LIMITS[answer.limit_reason](hops)],
      lookFurther: answer.limit_reason === "hop_limit" && hops < maxHops,
    };
  }
  must(status === "found");
  mustBeGraph(answer);
  must(nodes.length === edges.length + 1 && nodes[0].id === from.id && nodes.at(-1).id === to.id);
  const cards = nodes.map((node, i) => ({
    ...card(node, i === 0 ? "Start" : i === nodes.length - 1 ? "End" : `Step ${i}`),
    column: i,
    root: i === 0 || i === nodes.length - 1,
  }));
  const before = new Map(edges.map((edge, i) => [edge.id, nodes[i].id]));
  return {
    ...view,
    summary: `${from.name} and ${to.name} are connected in ${plural(edges.length, "step")}.`,
    groups: [{ id: "path", title: "Assets on the path", cards }],
    lines: makeLines(edges, cards, new Set(), (edge) => before.get(edge.id)).lines,
    startAt: from.id,
    reasons: [
      {
        title: "Each step",
        numbered: true,
        items: edges.map((edge) => {
          must(isText(edge.explanation));
          return { links: [edge.id], text: edge.explanation };
        }),
      },
    ],
  };
}

// ---- what needs a look ----------------------------------------------------

const UNHEALTHY_LIMITS = {
  node_limit: (shown) =>
    `More than ${plural(shown, "asset")} need a look. Only the worst are here.`,
  edge_limit: () => "These assets have too many links for one view. Some links are missing.",
  time_limit: () => "Reading the links took too long, so the map has none.",
};

const STATUS_WORDS = {
  critical: "Its own sensors say critical.",
  warning: "Its own sensors say warning.",
  unknown: "Its sensors give no answer now, so its health is not known.",
};

function whyUnhealthy({ status, impact, impact_from: causes }) {
  const said = Object.hasOwn(STATUS_WORDS, status) ? [STATUS_WORDS[status]] : [];
  if (impact) {
    const reached = impact === "critical" ? "a critical node" : "a node with a warning";
    said.push(`It depends on ${reached}${causes.length ? `: ${causes.join(", ")}` : ""}.`);
  }
  return said.join(" ");
}

function onlyUnhealthy(answer) {
  mustBeGraph(answer);
  const { counts, nodes, sensor_health: sensors } = answer;
  must(["available", "partial", "unavailable"].includes(sensors));
  const names = ["critical", "warning", "impacted_critical", "impacted_warning", "no_answer"];
  must([...names, "monitored"].every((name) => Number.isInteger(counts?.[name])));
  must(nodes.every((node) => Array.isArray(node.impact_from) && isText(node.status)));
  const listed = nodes.filter((node) => !node.context);
  const view = { title: "Only unhealthy assets", names: [], missing: [], groups: [], lines: [], reasons: [] };

  if (!listed.length) {
    must(answer.complete === true && !counts.no_answer);
    return sensors === "unavailable"
      ? {
          ...view,
          summary: "",
          missing: ["No asset has a sensor, so MEHO cannot tell what is healthy."],
          addSensor: true,
        }
      : {
          ...view,
          summary:
            `Everything is healthy. All ${plural(counts.monitored, "asset")} with a sensor ` +
            "gave a good answer.",
          healthy: true,
        };
  }

  const missing = [];
  if (sensors === "unavailable") {
    missing.push("No sensor gives an answer now, so MEHO cannot tell what is healthy.");
  }
  if (!answer.complete) {
    must(Object.hasOwn(UNHEALTHY_LIMITS, answer.limit_reason));
    missing.push(UNHEALTHY_LIMITS[answer.limit_reason](listed.length));
  }
  const drawn = nodes.slice(0, MAX_CARDS);
  const make = (node) => ({ ...card(node), health: node });
  const groups = [
    { id: "listed", title: "Need a look", cards: drawn.filter((n) => !n.context).map(make) },
    { id: "context", title: "What they are on", cards: drawn.filter((n) => n.context).map(make) },
  ].filter((group) => group.cards.length);
  const cards = groups.flatMap((group) => group.cards);
  const ids = new Set(listed.map(({ id }) => id));
  // The way of a failure first: from one listed asset to another.
  const ways = answer.edges.filter((e) => ids.has(e.from_node_id) && ids.has(e.to_node_id));
  const { lines, left } = makeLines(answer.edges, cards, new Set(ways.map(({ id }) => id)));
  const parts = [
    [counts.critical, "critical"],
    [counts.warning, "warning"],
    [counts.impacted_critical + counts.impacted_warning, "affected by them"],
    [counts.no_answer, "without an answer from a sensor"],
  ].filter(([number]) => number);
  return {
    ...view,
    summary: `${parts.map(([number, words]) => `${count(number)} ${words}`).join(", ")}.`,
    missing: [...missing, ...sayWhatIsNotDrawn(nodes.length - drawn.length, left)],
    groups,
    lines,
    reasons: [
      {
        title: "Why they need a look",
        items: listed.map((node) => ({ id: node.id, name: node.name, text: whyUnhealthy(node) })),
      },
    ],
  };
}

export const VIEWS = {
  impact: aroundOne,
  "root-cause": aroundOne,
  path: pathBetween,
  unhealthy: onlyUnhealthy,
};
