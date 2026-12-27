// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Keeps the health and the last read on the cards of the estate map up to
// date, from /ui/topology/api/status.
//
//   * It changes words and colours only. No card moves, and it never asks for
//     a layout: the map has room for the longest text (LIVE_ROOM).
//   * One check at a time, and none while nobody sees the tab.
//   * An answer counts as a whole or not at all. After an error the cards keep
//     what they had, lose their colours, and a message says how old it is.
//   * When the server says that the session or the tenant is another one, it
//     stops for good.
//   * When targets, nodes or links came or went, it says so and changes
//     nothing. The person decides when the map is drawn again.
//
// The words are those of ui/routes/topology/estate.py.

import { askServer, NotAllowed, SignedOut, TenantChanged } from "./topology-estate-read.js";

const PATH = "/ui/topology/api/status";
// The most that one request may name (routes/topology/status.py).
const MAX_NODES = 100;
const MAX_GROUPS = 50;
const LONGEST_WAIT_MS = 5 * 60 * 1000;
// New cards come one after the other when a branch opens. One check for all.
const NEW_WAIT_MS = 300;

// Room for .estate-live in rem: all pills in five rows and two lines of text
// on a target, three lines of text on a node.
export const LIVE_ROOM = { target: 12, node: 3.5 };

const STATES = ["critical", "warning", "unknown", "healthy", "unmonitored"];
const NODE_WORDS = {
  critical: "Critical",
  warning: "Warning",
  unknown: "Health unknown",
  healthy: "Healthy",
  unmonitored: "No sensor",
};
const IMPACT_WORDS = {
  critical: "affected by a critical node",
  warning: "affected by a warning",
};
const DISCOVERY = {
  fresh: ["healthy", (ago) => `Read ${ago}`],
  stale: ["warning", (ago) => `Stale: last read ${ago}`],
  never: ["warning", () => "Never read"],
  skipped: ["unmonitored", () => "Not read for the map"],
  removed: ["unmonitored", () => "Not read any more"],
  not_applicable: ["unmonitored", () => "No target to read"],
};
const FRESHNESS = ["observed", "old_observation", "stale", "asserted"];

const number = (count) => count.toLocaleString("en-US");

function ago(then, now) {
  const seconds = Math.trunc((now - then) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.trunc(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.trunc(seconds / 3600)} h ago`;
  if (seconds < 604800) return `${Math.trunc(seconds / 86400)} d ago`;
  return then.toISOString().slice(0, 10);
}

// ---- the answer ---------------------------------------------------------

function must(good) {
  if (!good) throw new Error("the server sent a bad status");
}

const isTime = (value) => typeof value === "string" && !Number.isNaN(Date.parse(value));

// Every id that was asked for must be there, as known or as missing.
function mustAnswer(asked, known, missing) {
  must(Array.isArray(known) && Array.isArray(missing));
  const answered = new Set([...known.map((one) => one?.id), ...missing]);
  must(answered.size === asked.length && asked.every((id) => answered.has(id)));
}

function checkAnswer(answer, groups, nodes, withStructure) {
  must(isTime(answer?.as_of));
  if (withStructure) must(typeof answer.structure === "string" && answer.structure);
  mustAnswer(groups, answer.groups, answer.missing_groups);
  mustAnswer(nodes, answer.nodes, answer.missing_nodes);
  const counts = [...STATES, "impacted_critical", "impacted_warning", "old_observations"];
  for (const { health, discovery } of answer.groups) {
    must(counts.every((name) => Number.isInteger(health?.[name]) && health[name] >= 0));
    must(Object.hasOwn(DISCOVERY, discovery?.state));
    const at = discovery.last_success_at;
    must(at === null || isTime(at));
    must(at !== null || !["fresh", "stale"].includes(discovery.state));
  }
  for (const { status, impact, freshness } of answer.nodes) {
    must(STATES.includes(status) && FRESHNESS.includes(freshness));
    must(impact === null || Object.hasOwn(IMPACT_WORDS, impact));
  }
  return answer;
}

// ---- the words on a card ------------------------------------------------

// Leaves alone what is right already, so that a text a person marked stays marked.
function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function setPills(list, kind, pills) {
  const old = [...list.children].map((pill) => [pill.dataset.state, pill.textContent]);
  if (JSON.stringify(old) === JSON.stringify(pills)) return;
  list.replaceChildren(
    ...pills.map(([state, text]) => {
      const pill = document.createElement("li");
      pill.className = `estate-pill estate-pill--${kind}`;
      pill.dataset.state = state;
      pill.textContent = text;
      return pill;
    }),
  );
  list.hidden = !pills.length;
}

function showOnTarget(card, group, now) {
  const [direct, propagated] = card.querySelectorAll(".estate-live > .estate-pills");
  const note = card.querySelector(".estate-live > .estate-note");
  let state = "unknown";
  let text = "Last read not known";
  let at = null;
  if (group) {
    const { health, discovery } = group;
    const found = STATES.filter((name) => health[name]);
    setPills(
      direct,
      "direct",
      found.map((name) => [
        name,
        `${number(health[name])} ${name === "unmonitored" ? "without a sensor" : name}`,
      ]),
    );
    setPills(
      propagated,
      "propagated",
      Object.keys(IMPACT_WORDS)
        .filter((name) => health[`impacted_${name}`])
        .map((name) => [name, `${number(health[`impacted_${name}`])} ${IMPACT_WORDS[name]}`]),
    );
    card.dataset.state = found[0] || "unmonitored";
    at = discovery.last_success_at && new Date(discovery.last_success_at);
    const [colour, words] = DISCOVERY[discovery.state];
    [state, text] = [colour, words(at && ago(at, now))];
    if (health.old_observations) {
      state = "warning";
      text += `, ${number(health.old_observations)} nodes not seen lately`;
    }
  } else {
    setPills(direct, "direct", [["unknown", "Health not known"]]);
    setPills(propagated, "propagated", []);
    card.dataset.state = "unknown";
  }
  note.dataset.state = state;
  if (note.lastElementChild.tagName !== (at ? "TIME" : "SPAN")) {
    note.lastElementChild.replaceWith(document.createElement(at ? "time" : "span"));
  }
  const words = note.lastElementChild;
  setText(words, text);
  if (at) {
    words.dateTime = at.toISOString();
    words.title = `${at.toISOString().slice(0, 16).replace("T", " ")} UTC`;
  }
}

// `node` has what the server says about it, or is missing when it is gone.
export function showOnNode(card, node) {
  const find = (part) => card.querySelector(`:scope > .estate-head .estate-node__${part}`);
  const [health, impact, seen] = ["health", "impact", "seen"].map(find);
  health.dataset.state = node ? node.status : "unknown";
  setText(health, node ? NODE_WORDS[node.status] : "Not there any more");
  const reached = node?.impact ? IMPACT_WORDS[node.impact] : "";
  setText(impact, reached && reached[0].toUpperCase() + reached.slice(1));
  impact.hidden = !reached;
  seen.hidden = !["old_observation", "stale"].includes(node?.freshness);
}

// ---- the checks ----------------------------------------------------------

// `targets` are the boxes of the targets, `boxes()` gives those of all nodes. A
// node can have two: one on the map and one in a focused view.
export function startLive({ canvas, targets, boxes, view }) {
  const NODE_ID = window.mehoTopology.NODE_ID;
  const every = Number(canvas.dataset.checkSeconds) * 1000;
  const cursor = new URL(window.location.href).searchParams.get("cursor");
  const upToDate = document.getElementById("estate-health");
  const time = upToDate.querySelector("time");
  const problem = document.getElementById("estate-health-problem");
  const changed = document.querySelector("#estate-changed .estate-changed");

  let timer = 0;
  let running = null; // the AbortController of the check that is on its way
  let dueAt = Date.now() + every; // the next check of the whole map
  let newDueAt = Infinity; // the next one that asks for new cards only
  let failures = 0;
  let stopped = false;

  function plan() {
    window.clearTimeout(timer);
    if (stopped || running || document.hidden) return;
    timer = window.setTimeout(check, Math.max(0, Math.min(dueAt, newDueAt) - Date.now()));
  }

  async function ask(whole, signal) {
    const groups = whole ? targets.map((box) => box.id) : [];
    const nodes = whole ? nodeIds(boxes()) : newNodes();
    const answers = [];
    let from = 0;
    do {
      const someGroups = groups.slice(from * MAX_GROUPS, (from + 1) * MAX_GROUPS);
      const someNodes = nodes.slice(from * MAX_NODES, (from + 1) * MAX_NODES);
      const query = [
        ...someGroups.map((id) => ["group", id]),
        ...someNodes.map((id) => ["node", id]),
      ];
      const withStructure = whole && !from;
      if (withStructure) query.push(["structure", "true"], ...(cursor ? [["cursor", cursor]] : []));
      const answer = await askServer(PATH, query, signal);
      answers.push(checkAnswer(answer, someGroups, someNodes, withStructure));
      from += 1;
    } while (from * MAX_GROUPS < groups.length || from * MAX_NODES < nodes.length);
    return answers;
  }

  async function check() {
    const mine = (running = new AbortController());
    const whole = Date.now() >= dueAt;
    try {
      const answers = await ask(whole, mine.signal);
      if (running !== mine) return; // the tab was hidden; a new check follows
      showNodes(answers);
      if (whole) showRest(answers);
      newDueAt = newNodes().length ? Date.now() : Infinity;
    } catch (error) {
      if (running !== mine) return;
      fail(error);
    }
    running = null;
    plan();
  }

  function showNodes(answers) {
    const nodes = new Map(answers.flatMap((one) => one.nodes).map((one) => [one.id, one]));
    const gone = new Set(answers.flatMap((one) => one.missing_nodes));
    for (const box of boxes()) {
      // Neither: the card was opened after the request.
      if (!nodes.has(box.id) && !gone.has(box.id)) continue;
      showOnNode(box.element, nodes.get(box.id));
      box.checked = true;
      // Once it is out of date, the map stays so until it is drawn again.
      if (gone.has(box.id)) changed.hidden = false;
    }
  }

  // The targets, and how old the health is: that of all cards, so a check of
  // the new cards does not change it.
  function showRest(answers) {
    const groups = new Map(answers.flatMap((one) => one.groups).map((one) => [one.id, one]));
    const now = new Date(answers[0].as_of);
    for (const box of targets) showOnTarget(box.element, groups.get(box.id), now);
    const allThere = targets.every((box) => groups.has(box.id));
    if (!allThere || answers[0].structure !== canvas.dataset.structure) changed.hidden = false;

    failures = 0;
    dueAt = Date.now() + every;
    sayTime(now);
    if (problem.contains(document.activeElement)) view.focus({ preventScroll: true });
    problem.replaceChildren();
    upToDate.hidden = false;
    canvas.dataset.health = "live";
  }

  const nodeIds = (some) => [
    ...new Set(some.map(({ id }) => id).filter((id) => NODE_ID.test(id))),
  ];
  const newNodes = () => nodeIds(boxes().filter((box) => !box.checked));

  function sayTime(now) {
    time.dateTime = now.toISOString();
    setText(time, `${now.toISOString().slice(11, 19)} UTC`);
  }

  function fail(error) {
    let why;
    let action;
    stopped = true;
    newDueAt = Infinity; // the next check of the whole map has them too
    if (error instanceof SignedOut) {
      why = "You are signed out, so MEHO stopped checking the health.";
      action = link("Sign in again", () => window.mehoSessionExpiry.loginUrl());
    } else if (error instanceof NotAllowed) {
      why = "You may not read the health any more, so MEHO stopped checking it.";
      action = link("Sign in again", () => window.mehoSessionExpiry.loginUrl());
    } else if (error instanceof TenantChanged) {
      why = "The tenant changed, so MEHO stopped checking the health.";
      action = link("Reload the page", () => window.location.pathname + window.location.search);
    } else {
      stopped = false;
      failures += 1;
      dueAt = Date.now() + Math.min(LONGEST_WAIT_MS, every * 2 ** failures);
      why = "MEHO cannot read the health now and tries again by itself.";
      action = document.createElement("button");
      action.type = "button";
      action.textContent = "Try again now";
      action.addEventListener("click", () => {
        dueAt = Date.now();
        plan();
      });
    }
    canvas.dataset.health = "old";
    upToDate.hidden = true;
    const text = `${why} The map shows the health from ${time.textContent}. `;
    // The same message again would be read out again, and take the focus away.
    if (problem.firstChild?.textContent === text) return;
    const hadFocus = problem.contains(document.activeElement);
    problem.replaceChildren(text, action);
    if (hadFocus) action.focus({ preventScroll: true });
  }

  // The address can change while the message is there, so it is read late.
  function link(text, address) {
    const element = document.createElement("a");
    element.textContent = text;
    element.href = address();
    element.addEventListener("click", () => {
      element.href = address();
    });
    return element;
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      running?.abort();
      running = null;
    }
    plan(); // at once when the check is overdue
  });

  sayTime(new Date(time.dateTime));
  upToDate.hidden = false;
  canvas.dataset.health = "live";
  plan();

  return {
    // New cards are on the map: they want their health now, not at the next
    // check. After an error the next try is early enough.
    lookAtNew() {
      if (failures || !newNodes().length) return;
      newDueAt = Date.now() + NEW_WAIT_MS;
      plan();
    },
  };
}
