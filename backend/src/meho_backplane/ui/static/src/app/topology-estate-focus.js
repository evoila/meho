// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The focused views of the estate page. Each shows one part of the estate
// instead of the whole map:
//
//   * impact      what depends on an asset, with what it depends on itself;
//   * root-cause  the same three columns, seen from the other side;
//   * path        how two assets are connected;
//   * unhealthy   only what needs a look, and what that is on.
//
// The address holds the view (?mode=, focus=, to=, hops=), and this script
// always shows what the address says. topology-estate-focus-views.js turns the
// answer of the server into words, topology-estate-focus-map.js draws it.
//
// "Nothing is there" and "MEHO cannot tell" are two answers. Before each read
// the old view goes away, so an error never stands next to old assets.

import { button, markLines } from "./topology-estate-draw.js";
import { setUpFocusMap } from "./topology-estate-focus-map.js";
import { VIEWS } from "./topology-estate-focus-views.js";
import { setUpPicker } from "./topology-estate-find.js";
import { NotAllowed, NotFound, readJson, SignedOut, TenantChanged } from "./topology-estate-read.js";

const PATH = "/ui/topology/api/focus";
const PARAMETERS = ["mode", "focus", "to", "hops"];

const ONE_ASSET = { ends: ["focus"], first: "Asset", reach: "hops", start: "Pick an asset to start." };
// `ends` are the assets a view needs, `first` is the word for the first of them,
// and `reach` is which of the two lists of steps it has.
const MODES = {
  impact: {
    ...ONE_ASSET,
    title: "Impact of an asset",
    query: ({ focus, hops }) => ({ mode: "blast_radius", direction: "both", node: focus, hops }),
    unknown: "This does not mean that nothing is affected.",
  },
  "root-cause": {
    ...ONE_ASSET,
    title: "Root cause of a problem",
    query: ({ focus, hops }) => ({ mode: "dependencies", direction: "both", node: focus, hops }),
    unknown: "This does not mean that the asset depends on nothing.",
  },
  path: {
    ends: ["focus", "to"],
    first: "From",
    reach: "path",
    title: "Path between two assets",
    start: "Pick both assets to see how they are connected.",
    query: ({ focus, to, hops }) => ({ mode: "path", node: focus, to, max_hops: hops }),
    unknown: "This does not mean that there is no path.",
  },
  unhealthy: {
    ends: [],
    title: "Only unhealthy assets",
    query: () => ({ mode: "unhealthy" }),
    unknown: "This does not mean that everything is healthy.",
  },
};

const reaches = Object.fromEntries(
  ["hops", "path"].map((name) => [name, document.getElementById(`estate-focus-${name}`)]),
);
const normalOf = (list) => [...list.options].find((option) => option.defaultSelected).value;

// What an address asks for, or null for the whole estate. A number of steps
// that the list does not have counts as the normal one.
export function readFocus(params) {
  const mode = params.get("mode");
  if (!Object.hasOwn(MODES, mode)) return null;
  const { ends, reach } = MODES[mode];
  const want = { mode };
  for (const end of ends) want[end] = params.get(end)?.toLowerCase() || null;
  if (reach) {
    const list = reaches[reach];
    const known = [...list.options].some(({ value }) => value === params.get("hops"));
    want.hops = known ? params.get("hops") : normalOf(list);
  }
  return want;
}

export function writeFocus(url, want) {
  for (const name of PARAMETERS) url.searchParams.delete(name);
  if (!want) return;
  const { ends, reach } = MODES[want.mode];
  url.searchParams.set("mode", want.mode);
  for (const end of ends) if (want[end]) url.searchParams.set(end, want[end]);
  if (reach && want.hops && want.hops !== normalOf(reaches[reach])) {
    url.searchParams.set("hops", want.hops);
  }
}

// `go(want)` puts a view in the address and shows it, `showMap(on)` shows or
// hides the whole map, `selected()` is the node in the details.
export function setUpFocus({ go, showMap, selected, pick, pickLinks, lookAtNew }) {
  const panel = document.getElementById("estate-focus");
  const title = document.getElementById("estate-focus-title");
  const modes = document.getElementById("estate-modes");
  const again = document.getElementById("estate-focus-again");
  const message = document.getElementById("estate-focus-message");
  const missing = document.getElementById("estate-focus-missing");
  const readAt = document.getElementById("estate-focus-read-at");
  const legend = document.getElementById("estate-focus-legend");
  const { NODE_ID } = window.mehoTopology;

  let current = null; // what is shown, as readFocus gives it
  let running = null; // the AbortController of the read that is on its way
  let marked = { id: null, query: null };
  const names = new Map(); // of the assets that were picked or shown

  const map = setUpFocusMap({ pick, pickLinks });
  const pickers = Object.fromEntries(
    ["focus", "to"].map((end) => {
      const box = document.getElementById(`estate-focus-${end}`);
      const picker = setUpPicker(box, ({ id, name }) => {
        names.set(id, name);
        go({ ...current, [end]: id });
      });
      return [end, { box, picker }];
    }),
  );

  modes.hidden = false;
  modes.addEventListener("click", (event) => {
    const mode = event.target.closest("[data-mode]")?.dataset.mode;
    if (!mode) return;
    if (mode === current?.mode) return go(null); // pressed again: the whole estate
    go({ mode, focus: current?.focus || selected() });
  });
  document.getElementById("estate-focus-back").addEventListener("click", () => go(null));
  again.addEventListener("click", read);
  for (const list of Object.values(reaches)) {
    list.addEventListener("change", () => go({ ...current, hops: list.value }));
  }

  // ---- what the panel says ----------------------------------------------

  function say(text, ...actions) {
    // A pressed button goes away here, so the focus must not get lost.
    const hadFocus = message.contains(document.activeElement);
    message.replaceChildren(...[text, ...actions].filter(Boolean).flatMap((part) => [part, " "]));
    if (hadFocus) title.focus({ preventScroll: true });
  }

  function link(text, address) {
    const element = document.createElement("a");
    element.textContent = text;
    element.href = address;
    return element;
  }

  function sayProblem(error, { unknown }) {
    message.dataset.state = "problem";
    if (error instanceof NotFound) {
      const which = current.mode === "path" ? "One of the two assets" : "The asset";
      say(`${which} was not found. It may be gone, or you may not see it.`);
    } else if (error instanceof TenantChanged) {
      say(
        "The tenant changed, so nothing is shown.",
        link("Reload the page", window.location.pathname + window.location.search),
      );
    } else if (error instanceof SignedOut) {
      say("You are signed out, so nothing is shown.", signIn());
    } else if (error instanceof NotAllowed) {
      say(`You may not read this. ${unknown}`, signIn());
    } else {
      say(`MEHO cannot read this now. ${unknown}`, button("Try again", read));
    }
  }

  const signIn = () => link("Sign in again", window.mehoSessionExpiry.loginUrl());

  // ---- reading -----------------------------------------------------------

  function clear() {
    running?.abort();
    running = null;
    map.clear();
    missing.replaceChildren();
    missing.hidden = true;
    legend.hidden = true;
    readAt.textContent = "";
    again.hidden = true;
    delete message.dataset.state;
  }

  async function read() {
    clear();
    const want = current;
    const mode = MODES[want.mode];
    title.textContent = mode.title;
    const ids = mode.ends.map((end) => want[end]);
    if (ids.includes(null)) return say(mode.start);
    if (!ids.every((id) => NODE_ID.test(id))) return sayProblem(new NotFound(), mode);
    if (new Set(ids).size < ids.length) {
      return say("Both ends are the same asset. Pick another one.");
    }
    const mine = (running = new AbortController());
    say("Reading…");
    try {
      const answer = await readJson(PATH, mode.query(want), mine.signal);
      if (mine !== running || !answer) return; // signs in again
      const hops = Number(want.hops);
      const maxHops = Number(reaches[mode.reach]?.options[reaches[mode.reach].length - 1].value);
      const view = VIEWS[want.mode](answer, { mode: want.mode, hops, maxHops });
      for (const [id, name] of view.names) names.set(id, name);
      showNames();
      title.textContent = view.title;
      say(view.summary, ...actionsFor(view, want, maxHops));
      if (view.healthy) message.dataset.state = "healthy";
      missing.replaceChildren(...view.missing.map(makeItem));
      missing.hidden = !view.missing.length;
      legend.hidden = !view.lines.length;
      const time = document.createElement("time");
      time.dateTime = new Date().toISOString();
      time.textContent = `${time.dateTime.slice(11, 19)} UTC`;
      readAt.replaceChildren("Read at ", time, ".");
      again.hidden = false;
      const drawing = map.show(view);
      mark(marked.id, marked.query);
      lookAtNew();
      if (await drawing) mark(marked.id, marked.query); // the lines are there now
    } catch (error) {
      if (mine !== running) return;
      clear();
      sayProblem(error, mode);
    }
  }

  function makeItem(text) {
    const item = document.createElement("li");
    item.textContent = text;
    return item;
  }

  function actionsFor(view, want, maxHops) {
    if (view.addSensor) return [link("Add a sensor", "/ui/sensors")];
    if (!view.lookFurther) return [];
    return [button(`Look up to ${maxHops} steps far`, () => go({ ...want, hops: String(maxHops) }))];
  }

  // ---- what the rest of the page asks for ----------------------------------

  function showNames() {
    for (const [end, { picker }] of Object.entries(pickers)) {
      const id = current?.[end];
      picker.setText(id ? names.get(id) || id : "");
    }
  }

  function mark(id, query) {
    marked = { id, query };
    for (const [own, { element }] of map.boxes()) {
      element.toggleAttribute("data-picked", own === id);
      if (own === id) element.setAttribute("aria-current", "true");
      else element.removeAttribute("aria-current");
    }
    markLines(map.canvas, query);
  }

  // Shows what the address asks for. Gives false when that is the whole estate.
  function follow(params) {
    const want = readFocus(params);
    for (const one of modes.querySelectorAll("[data-mode]")) {
      one.setAttribute("aria-pressed", String(one.dataset.mode === want?.mode));
    }
    if (!want) {
      if (!current) return false;
      const hadFocus = panel.contains(document.activeElement);
      current = null;
      clear();
      panel.hidden = true;
      showMap(true, hadFocus);
      return false;
    }
    if (JSON.stringify(want) === JSON.stringify(current)) return true; // only the selection changed
    current = want;
    const { ends, first, reach } = MODES[want.mode];
    pickers.focus.box.querySelector("label").textContent = first;
    for (const [end, { box }] of Object.entries(pickers)) box.hidden = !ends.includes(end);
    for (const [name, list] of Object.entries(reaches)) {
      list.parentElement.hidden = name !== reach;
      if (name === reach) list.value = want.hops;
    }
    showNames();
    showMap(false);
    panel.hidden = false;
    read();
    return true;
  }

  return {
    follow,
    mark,
    has: (id) => map.boxes().has(id),
    boxes: () => [...map.boxes().values()],
    get current() {
      return current;
    },
  };
}
