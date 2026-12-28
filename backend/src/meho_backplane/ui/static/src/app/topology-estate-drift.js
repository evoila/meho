// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Marks on the estate map what changed since a time the person picks, from
// /ui/topology/api/drift:
//
//   * a target says how many nodes were added, changed and removed;
//   * the card of a node that was added or changed says so, and which fields;
//   * a removed node is a card with a dashed edge. Its target opens and closes
//     these cards. When the target is not on the map, they stand above it.
//
// The address holds the time (?drift=), and this script always shows what the
// address says. The words of the targets and the messages come from the server
// (ui/routes/topology/estate_drift.py).
//
// "Nothing changed" and "MEHO cannot tell" are two answers. An answer counts as
// a whole or not at all, and after an error every old mark goes away.
//
// Names come from outside systems, so they go into the page as text only.

import { button } from "./topology-estate-draw.js";
import {
  BadQuestion,
  NotAllowed,
  readJson,
  SignedOut,
  TenantChanged,
} from "./topology-estate-read.js";

const PATH = "/ui/topology/api/drift";
const CUSTOM = "custom"; // the choice of the list that shows the field for a time
const NODE_WORDS = { created: "Added", updated: "Changed" };
const STATES = ["drift", "none", "unknown"];
const NOT_KNOWN = { state: "unknown", text: "Changes not known", badges: [] };
const UNKNOWN = "This does not mean that nothing changed.";

// ---- the answer ---------------------------------------------------------

function must(good) {
  if (!good) throw new Error("the server sent bad changes");
}

const isText = (value) => typeof value === "string" && value !== "";
const isTime = (value) => isText(value) && !Number.isNaN(Date.parse(value));

function checkWords(words) {
  must(STATES.includes(words?.state) && isText(words.text) && Array.isArray(words.badges));
  for (const { change, text } of words.badges) {
    must((change === "removed" || Object.hasOwn(NODE_WORDS, change)) && isText(text));
  }
}

function checkAnswer(answer) {
  must(isTime(answer?.since) && isText(answer.summary));
  const { notices, groups, changed, removed } = answer;
  must([notices, groups, changed, removed].every(Array.isArray) && notices.every(isText));
  checkWords(answer.other_groups);
  for (const group of groups) {
    must(isText(group?.id));
    checkWords(group);
  }
  for (const node of changed) {
    must(isText(node?.id) && Object.hasOwn(NODE_WORDS, node.change));
    must(node.fields === null || isText(node.fields));
  }
  for (const node of removed) {
    must([node?.id, node?.kind, node?.name, node?.group, node?.group_label].every(isText));
    must(isTime(node.removed_at));
  }
  return answer;
}

// ---- the marks ------------------------------------------------------------

function item(text, className, change) {
  const element = document.createElement("li");
  element.textContent = text;
  if (className) element.className = className;
  if (change) element.dataset.change = change;
  return element;
}

// `targets` are the boxes of the targets and `boxes()` gives those of the nodes
// on the map. `openWith` are the targets whose removed nodes were on the map
// before. `go(value)` puts a time in the address, `pick(card)` shows the details
// of a removed node, `layOut(element)` draws the map again, and `applied(known)`
// is called when all marks are new.
export function setUpDrift({ canvas, targets, boxes, openWith, go, pick, layOut, applied }) {
  const tool = document.getElementById("estate-drift");
  const list = document.getElementById("estate-drift-window");
  const custom = document.getElementById("estate-drift-custom");
  const since = document.getElementById("estate-drift-since");
  const message = document.getElementById("estate-drift-message");
  const elsewhere = document.getElementById("estate-removed-elsewhere");
  const template = document.getElementById("estate-removed-template");
  const here = new Set(targets.map((target) => target.id));
  const open = new Set(openWith); // ids of the targets that show their removed nodes

  let current = null; // what the address asks for, or null
  let running = null; // the AbortController of the read that is on its way
  let answer = null;
  let failed = false;
  let groups = new Map();
  let changed = new Map();
  let removed = new Map(); // node id -> its card
  let ready = Promise.resolve(); // ends when the marks are those of the address

  // ---- one card ------------------------------------------------------------

  const partOf = (box) => box.element.querySelector(":scope > .estate-head > .estate-changes");

  function markNode(box) {
    const part = partOf(box);
    const change = changed.get(box.id);
    part.hidden = !change;
    const badge = part.querySelector(".estate-badge");
    badge.textContent = change ? NODE_WORDS[change.change] : "";
    badge.dataset.change = change ? change.change : "";
    const fields = part.querySelector(".estate-node__fields");
    fields.textContent = change?.fields || "";
    fields.hidden = !change?.fields;
  }

  function markTarget(box) {
    const part = partOf(box);
    const words = answer ? groups.get(box.id) || answer.other_groups : NOT_KNOWN;
    const on = Boolean(answer) || failed;
    part.hidden = !on;
    box.element.querySelector(":scope > .estate-head > .estate-day").hidden = on;
    const text = part.querySelector(".estate-changes__text");
    text.textContent = words.text;
    text.dataset.state = words.state;
    const badges = part.querySelector(".estate-pills");
    badges.replaceChildren(
      ...words.badges.map((badge) => item(badge.text, "estate-badge", badge.change)),
    );
    badges.hidden = !words.badges.length;
    showRemoved(box);
  }

  // The button of a target for its removed nodes, and their cards.
  function showRemoved(box) {
    const part = partOf(box);
    const toggle = part.querySelector(".estate-removed-toggle");
    const own = [...removed.values()].filter(({ node }) => node.group === box.id);
    const on = own.length > 0 && open.has(box.id);
    toggle.hidden = !own.length;
    toggle.setAttribute("aria-expanded", String(on));
    toggle.querySelector("span").textContent =
      `${on ? "Hide" : "Show"} ${own.length.toLocaleString("en-US")} removed`;
    box.removed = new Map((on ? own : []).map((card) => [card.id, card]));
    part.querySelector(".estate-nodes").replaceChildren(...(on ? own : []).map((c) => c.element));
  }

  function makeCard(node) {
    const element = template.content.firstElementChild.cloneNode(true);
    const name = element.querySelector(".estate-node__name");
    name.textContent = node.name;
    const inPlace = here.has(node.group) ? node.kind : `${node.kind} in ${node.group_label}`;
    element.querySelector(".estate-node__kind").textContent = inPlace;
    const at = new Date(node.removed_at).toISOString();
    element.querySelector(".estate-node__fields").textContent =
      `${at.slice(0, 16).replace("T", " ")} UTC`;
    const card = {
      // Not the id of the node: it can be back, and then it has a card too.
      id: `removed-${node.id}`,
      node,
      element,
      head: element.querySelector(".estate-head"),
      children: new Map(),
      parent: targets.find((target) => target.id === node.group) || null,
    };
    // The free space of a card works like its name.
    element.addEventListener("click", () => pick(card));
    return card;
  }

  for (const target of targets) {
    partOf(target)
      .querySelector(".estate-removed-toggle")
      .addEventListener("click", () => {
        if (!open.delete(target.id)) open.add(target.id);
        showRemoved(target);
        applied(true);
        layOut(target.element);
      });
  }

  // ---- all marks ---------------------------------------------------------

  function take(newAnswer) {
    answer = newAnswer;
    groups = new Map((answer?.groups || []).map((group) => [group.id, group]));
    changed = new Map((answer?.changed || []).map((node) => [node.id, node]));
    removed = new Map((answer?.removed || []).map((node) => [node.id, makeCard(node)]));
    targets.forEach(markTarget);
    boxes().forEach(markNode);
    const others = [...removed.values()].filter((card) => !card.parent);
    elsewhere.querySelector("ul").replaceChildren(...others.map((card) => card.element));
    elsewhere.hidden = !others.length;
  }

  function say(state, text, ...more) {
    // A pressed button goes away here, so the focus must not get lost.
    const hadFocus = message.contains(document.activeElement);
    if (state) message.dataset.state = state;
    else delete message.dataset.state;
    const line = document.createElement("p");
    line.append(text, ...more.flatMap((part) => [" ", part]));
    message.replaceChildren(...(text ? [line] : []));
    if (hadFocus) list.focus({ preventScroll: true });
  }

  function link(text, address) {
    const element = document.createElement("a");
    element.textContent = text;
    element.href = address;
    return element;
  }

  function sayAnswer() {
    say("", answer.summary);
    const read = document.createElement("span");
    read.textContent = ` Read at ${new Date().toISOString().slice(11, 16)} UTC.`;
    message.firstElementChild.append(read);
    if (!answer.notices.length) return;
    const notices = document.createElement("ul");
    notices.className = "estate-drift-message__notices";
    notices.setAttribute("aria-label", "What is missing");
    notices.append(...answer.notices.map((text) => item(text)));
    message.append(notices);
  }

  function sayProblem(error) {
    if (error instanceof BadQuestion) {
      say("problem", `MEHO cannot use this time. Pick one in the past. ${UNKNOWN}`);
    } else if (error instanceof TenantChanged) {
      say(
        "problem",
        "The tenant changed, so no change is shown.",
        link("Reload the page", window.location.pathname + window.location.search),
      );
    } else if (error instanceof SignedOut || error instanceof NotAllowed) {
      const why = error instanceof SignedOut ? "You are signed out." : "You may not read the changes.";
      say("problem", `${why} ${UNKNOWN}`, link("Sign in again", window.mehoSessionExpiry.loginUrl()));
    } else {
      say(
        "problem",
        `MEHO cannot read the changes now. ${UNKNOWN}`,
        button("Try again", () => {
          ready = read();
        }),
      );
    }
  }

  async function read() {
    running?.abort();
    running = null;
    failed = false;
    if (!current) {
      const wasOn = canvas.dataset.drift !== undefined;
      delete canvas.dataset.drift;
      say("", "");
      if (!wasOn) return;
      take(null);
      applied(true);
      await layOut();
      return;
    }
    const mine = (running = new AbortController());
    canvas.dataset.drift = "working";
    say("", "Reading the changes…");
    let state = "done";
    try {
      const got = await readJson(PATH, { drift: current }, mine.signal);
      if (mine !== running || !got) return; // signs in again
      take(checkAnswer(got));
      sayAnswer();
      if (!custom.hidden) since.value = new Date(answer.since).toISOString().slice(0, 16);
    } catch (error) {
      if (mine !== running) return;
      failed = true;
      state = "failed";
      take(null);
      sayProblem(error);
    }
    applied(!failed);
    await layOut();
    if (mine === running) canvas.dataset.drift = state;
  }

  // ---- the controls --------------------------------------------------------

  list.addEventListener("change", () => {
    custom.hidden = list.value !== CUSTOM;
    if (list.value === CUSTOM) since.focus();
    else go(list.value || null);
  });

  function askForTime() {
    // The field gives no time zone. Its label says that it is UTC.
    if (since.value) go(`${since.value}Z`);
    else since.focus();
  }
  custom.querySelector("button").addEventListener("click", askForTime);
  since.addEventListener("keydown", (event) => {
    if (event.key === "Enter") askForTime();
  });

  tool.hidden = false;

  return {
    // Shows what the address asks for.
    follow(params) {
      const want = params.get("drift")?.trim() || null;
      const known = [...list.options].some(({ value }) => value === want && value !== CUSTOM);
      list.value = want === null || known ? want || "" : CUSTOM;
      custom.hidden = list.value !== CUSTOM;
      if (want !== current) {
        current = want;
        ready = read();
      }
      return ready;
    },
    mark: markNode,
    // The card of a removed node, or undefined. Not every one is on the map now.
    removed: (id) => removed.get(id),
    // Opens the target of the card, so that the card is on the map.
    show({ parent }) {
      if (!parent || open.has(parent.id)) return Promise.resolve();
      open.add(parent.id);
      showRemoved(parent);
      return layOut(parent.element);
    },
    // Says that something changed in this target, as far as MEHO knows.
    has: (id) => groups.get(id)?.state === "drift",
    open: () => [...open],
    // Where the window of the marks starts.
    get since() {
      return answer?.since;
    },
    get on() {
      return current !== null;
    },
    get failed() {
      return failed;
    },
    get ready() {
      return ready;
    },
    parts: [tool, message, elsewhere],
  };
}
