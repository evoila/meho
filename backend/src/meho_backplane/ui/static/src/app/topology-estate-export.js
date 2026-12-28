// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// "Export PNG" on the estate page: saves the map that the person sees, the whole
// estate or a focused view, as a picture. topology-estate-picture.js draws it.
//
// A picture leaves the page, and with it everything around the map. So the
// footer of the picture says what the page says: which view it is, with which
// choices, from when it is, what is missing and what the signs mean. All of it is
// on the page already; nothing is read from the server.

import { makePicture, readMap, TooLarge } from "./topology-estate-picture.js";

const number = (count) => count.toLocaleString("en-US");
const plural = (count, one, more) => `${number(count)} ${count === 1 ? one : more}`;
const byId = (id) => document.getElementById(id);

// The words of an element, without its buttons and links.
const wordsOf = (element) =>
  [...(element?.childNodes || [])]
    .filter((node) => !["A", "BUTTON"].includes(node.nodeName))
    .map((node) => node.textContent)
    .join("")
    .replace(/\s+/g, " ")
    .trim();

function utc(value) {
  const at = new Date(value ?? "");
  if (Number.isNaN(at.getTime())) return null;
  return `${at.toISOString().slice(0, 19).replace("T", " ")} UTC`;
}
const from = (what, element) => `${what} ${utc(element?.dateTime) || "at a time that is not known"}.`;

// `estate` is the canvas of the whole map and `onMap()` says what it holds.
// `focused()` is the focused view that is open, or null, and `drift` holds the
// marks of the changes.
export function setUpExport({ estate, onMap, focused, drift }) {
  const press = byId("estate-export");
  const message = byId("estate-export-message");
  const focusCanvas = byId("estate-focus-canvas");
  const canvasNow = () => (focused() ? focusCanvas : estate);
  let running = false;
  let last = null; // the map of the last message

  function say(text, state = "") {
    message.textContent = text;
    message.dataset.state = state;
    last = canvasNow();
  }

  // Without a map there is nothing to save.
  function update() {
    press.hidden = !canvasNow().classList.contains("estate-canvas--map");
    if (message.textContent && !running && last !== canvasNow()) say("");
  }
  const watch = new MutationObserver(update);
  for (const element of [estate, focusCanvas]) {
    watch.observe(element, { attributeFilter: ["class"] });
  }
  watch.observe(byId("estate-focus"), { attributeFilter: ["hidden"] });

  // ---- what the footer says -----------------------------------------------------

  // Of what is on the map now. The other map is hidden.
  const count = (selector) => canvasNow().querySelectorAll(selector).length;

  function choices(view) {
    const said = [];
    if (view?.hops) said.push(`Up to ${plural(Number(view.hops), "step", "steps")}`);
    if (drift.on && !view) {
      const list = byId("estate-drift-window");
      const since = utc(drift.since);
      said.push(`Changes: ${list.selectedOptions[0].textContent.trim()}${since ? `, since ${since}` : ""}`);
    } else {
      said.push(view ? "Changes: not shown in this view" : "Changes: off");
    }
    const search = byId("estate-find-text").value.trim();
    said.push(`Search text: ${search ? `"${search}"` : "none"}`);
    if ("paged" in estate.dataset) {
      const later = new URL(window.location.href).searchParams.has("cursor");
      said.push(`Page of targets: ${later ? "a later one" : "the first one"}`);
    }
    return `${said.join(". ")}.`;
  }

  // What is missing on both maps.
  function healthGaps() {
    const said = [];
    const problem = wordsOf(byId("estate-health-problem"));
    if (problem) said.push(problem);
    const nodes = count('.estate-node__health[data-state="unknown"]');
    const inTargets = count('[data-test="direct"] > .estate-pill[data-state="unknown"]');
    if (nodes) said.push(`The health of ${plural(nodes, "node", "nodes")} on the map is not known.`);
    if (inTargets) {
      said.push(`The health of some nodes is not known in ${plural(inTargets, "target", "targets")}.`);
    }
    if (!byId("estate-changed").firstElementChild.hidden) {
      said.push("The estate changed after this map was drawn.");
    }
    return said;
  }

  function estateGaps({ inTray, cutOff, linesLeft }) {
    const page = document.querySelector(".estate-page");
    const said = [
      wordsOf(page.querySelector('[data-test="estate-paged"] > span')),
      wordsOf(page.querySelector('[data-test="estate-links-cut"]')),
    ];
    if (inTray) {
      const are = inTray === 1 ? "is" : "are";
      said.push(`${plural(inTray, "target", "targets")} without nodes ${are} not in this picture.`);
    }
    if (cutOff) {
      said.push(`${plural(cutOff, "open card does", "open cards do")} not show everything inside.`);
    }
    if (linesLeft) said.push("Some links inside the open cards are not drawn.");
    const old = count('.estate-live > .estate-note:is([data-state="warning"], [data-state="unknown"])');
    if (old) {
      said.push(
        `${plural(old, "target was", "targets were")} not read lately, ` +
          "or MEHO has not seen some of the nodes lately.",
      );
    }
    const news = byId("estate-drift-message");
    if (news.dataset.state === "problem") said.push(wordsOf(news.querySelector("p")));
    said.push(...[...news.querySelectorAll("li")].map(wordsOf));
    const unknown = count('.estate-changes:not([hidden]) > .estate-changes__text[data-state="unknown"]');
    if (unknown) said.push(`The changes are not known for ${plural(unknown, "target", "targets")}.`);
    const day = [...estate.querySelectorAll(".estate-day:not([hidden])")];
    if (day.some((one) => one.dataset.state === "unknown" || wordsOf(one).startsWith("At least"))) {
      said.push("MEHO does not know all changes of the last 24 hours.");
    }
    const elsewhere = byId("estate-removed-elsewhere");
    if (!elsewhere.hidden) {
      const gone = elsewhere.querySelectorAll("li").length;
      said.push(
        `${plural(gone, "removed node is", "removed nodes are")} not in this picture: ` +
          "their target is not on the map.",
      );
    }
    return said.filter(Boolean);
  }

  function legend(view) {
    // Old health has no colours on the map.
    const as = (state) => (estate.dataset.health === "old" ? "muted" : state);
    const items = [
      { sign: "dot", colour: as("healthy"), text: "Healthy" },
      { sign: "dot", colour: as("warning"), text: "Warning" },
      { sign: "dot", colour: as("critical"), text: "Critical" },
      { sign: "dot", colour: "muted", text: "Unknown, or no sensor" },
    ];
    if (view) {
      if (count(".estate-line__tip")) {
        items.push({ sign: "arrow", colour: "subtle", text: "Points to what an asset depends on" });
      }
      if (count(".estate-node--root")) {
        items.push({ sign: "frame", colour: "text", text: "The asset of this view" });
      }
    } else {
      items.push({ sign: "pill", colour: "muted", text: "A failure that comes from another node" });
      if (count(".estate-line")) items.push({ sign: "line", colour: "subtle", text: "Links between two cards" });
      if (drift.on) {
        items.push(
          { sign: "+", colour: "healthy", text: "Added" },
          { sign: "~", colour: "warning", text: "Changed" },
          { sign: "\u2212", colour: "critical", text: "Removed" },
          { sign: "dashed", colour: "subtle", text: "The card of a removed node" },
        );
      }
    }
    if (count("li[data-picked], .estate-line[data-picked]")) {
      items.push({ sign: "frame", colour: "primary", text: "Selected" });
    }
    return items;
  }

  function describe(now) {
    const view = focused();
    const held = onMap();
    const health = from("Health from", byId("estate-health").querySelector("time"));
    const rows = [["Filters", choices(view)]];
    let gaps;
    if (view) {
      const read = from("Read", byId("estate-focus-read-at").querySelector("time"));
      const found = wordsOf(byId("estate-focus-message"));
      rows.unshift(["Observed", `${read} ${health}`]);
      if (found) rows.push(["Result", found]);
      rows.push(["Shown", `${plural(count(".estate-node"), "asset", "assets")}.`]);
      gaps = [...[...byId("estate-focus-missing").children].map(wordsOf), ...healthGaps()];
    } else {
      const read = from("Map read", document.querySelector('[data-test="estate-totals"] time'));
      rows.unshift(["Observed", `${health} ${read}`]);
      const news = byId("estate-drift-message");
      if (drift.on && news.dataset.state !== "problem") {
        rows.push(["Changes", wordsOf(news.querySelector("p"))]);
      }
      const closed = held.closed
        ? ` ${plural(held.closed, "card is", "cards are")} closed: what is inside is not shown.`
        : "";
      rows.push([
        "Shown",
        `${plural(held.targets, "target", "targets")} and ` +
          `${plural(held.nodes, "node", "nodes")} in open cards.${closed}`,
      ]);
      gaps = [...estateGaps(held), ...healthGaps()];
    }
    rows.push(["Exported", utc(now)]);
    const text = {
      title: `MEHO topology: ${view ? wordsOf(byId("estate-focus-title")) : "Estate map"}`,
      rows,
      gaps,
      whole: "MEHO knows of nothing that is missing on this map.",
      legend: legend(view),
    };
    return (size) =>
      size === 1
        ? text
        : {
            ...text,
            rows: [...rows, ["Size", `${Math.round(size * 100)}% of the normal size, because the map is large.`]],
          };
  }

  // ---- saving --------------------------------------------------------------------

  // Cards without a place, or old marks next to new words, are no picture.
  const isChanging = () =>
    canvasNow().dataset.layout === "working" ||
    (!focused() && (estate.dataset.drift === "working" || onMap().reading));

  function save(blob, name) {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = name;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
  }

  async function run() {
    if (running) return;
    if (isChanging()) return say("The map still changes, so nothing was saved. Try again in a moment.", "problem");
    running = true;
    press.setAttribute("aria-busy", "true");
    say("Making the picture\u2026");
    try {
      // The map and its words, before anything can change.
      const now = new Date();
      const about = describe(now);
      const map = readMap(canvasNow());
      const name = `meho-topology-estate-${now.toISOString().slice(0, 19).replaceAll(":", "-")}Z.png`;
      await new Promise((resolve) => window.setTimeout(resolve)); // shows the message
      save(await makePicture(map, about), name);
      const partial = about(1).gaps.length > 0;
      say(`Saved ${name}.${partial ? " The map is not complete, and the picture says so." : ""}`);
    } catch (error) {
      say(
        error instanceof TooLarge
          ? "The map is too large for one picture, so nothing was saved. Close some cards, or open a view of one part."
          : "The picture cannot be made, so nothing was saved. Try again.",
        "problem",
      );
    } finally {
      running = false;
      press.removeAttribute("aria-busy");
      update();
    }
  }

  press.addEventListener("click", run);
  update();
}
