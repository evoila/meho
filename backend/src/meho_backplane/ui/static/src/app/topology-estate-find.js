// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The search boxes of the estate page. Each searches the whole estate on the
// server, also what no open card shows. The arrow keys and Enter pick a match,
// Escape closes the list. "/" puts the cursor in the one above the map, and
// Escape there goes back to where the person was. The other ones pick an asset for a focused view (topology-estate-focus.js).
//
// Names come from outside systems, so they go into the page as text only.

import { isVisible } from "./topology-estate-draw.js";
import { isForPage } from "./topology-estate-keys.js";
import { readJson } from "./topology-estate-read.js";

const MATCHES = 10;
const WAIT_MS = 200;

// Calls `pick(match)` for the match a person picks, and `searched(text)` for each
// text that was searched.
function setUpSearch(box, pick, searched) {
  const input = box.querySelector("input");
  const panel = box.querySelector(".estate-found");
  const list = panel.querySelector("ul");
  const status = panel.querySelector("p");
  const template = document.getElementById("estate-found-template");

  let matches = [];
  let active = -1;
  let timer = 0;
  let newest = 0; // an answer to an older text is thrown away

  function show(text) {
    status.textContent = text;
    panel.hidden = false;
    input.setAttribute("aria-expanded", String(matches.length > 0));
  }

  // Forgets the matches, so that nobody can pick one of an older text.
  function forget() {
    newest += 1;
    window.clearTimeout(timer);
    matches = [];
    list.replaceChildren();
    setActive(-1);
  }

  function close() {
    forget();
    panel.hidden = true;
    input.setAttribute("aria-expanded", "false");
  }

  function setActive(index) {
    active = index;
    [...list.children].forEach((row, i) => row.setAttribute("aria-selected", String(i === index)));
    const row = list.children[index];
    if (row) {
      input.setAttribute("aria-activedescendant", row.id);
      row.scrollIntoView({ block: "nearest" });
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  }

  function choose(match) {
    close();
    pick(match);
  }

  function makeRow(match, index) {
    const row = template.content.firstElementChild.cloneNode(true);
    row.id = `${list.id}-${index}`;
    row.querySelector(".estate-found__name").textContent = match.name;
    const inside = [match.group_label, ...match.ancestors.map(({ name }) => name)];
    row.querySelector(".estate-found__place").textContent =
      `${match.kind} in ${inside.join(" / ")}`;
    // The input keeps the focus, so the list does not close before the click.
    row.addEventListener("pointerdown", (event) => event.preventDefault());
    row.addEventListener("click", () => choose(match));
    return row;
  }

  async function search() {
    forget();
    const mine = newest;
    const text = input.value.trim();
    searched(text);
    if (!text) return close();
    show("Searching…");
    try {
      const page = await readJson("/ui/topology/api/search", { q: text, limit: String(MATCHES) });
      if (mine !== newest || !page) return;
      const rows = page.matches.map(makeRow);
      if (!Number.isInteger(page.total_count)) throw new Error("the server sent no count");
      matches = page.matches;
      list.replaceChildren(...rows);
      const total = page.total_count.toLocaleString("en-US");
      if (!matches.length) show("No node matches.");
      else if (page.complete === true) show(`${total} node${total === "1" ? "" : "s"} found.`);
      else show(`The first ${matches.length} of ${total} nodes. Type more to find fewer.`);
    } catch {
      if (mine !== newest) return;
      matches = [];
      list.replaceChildren();
      show("The search did not work. Try again.");
    }
  }

  input.addEventListener("input", () => {
    forget();
    if (!input.value.trim()) {
      searched("");
      close();
      return;
    }
    show("Searching…");
    timer = window.setTimeout(search, WAIT_MS);
  });

  input.addEventListener("keydown", async (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!matches.length) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      const from = active < 0 && step < 0 ? 0 : active;
      setActive((from + step + matches.length) % matches.length);
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (!matches.length) await search();
      if (matches.length) choose(matches[Math.max(active, 0)]);
    } else if (event.key === "Escape" && !panel.hidden) {
      event.preventDefault(); // the browser would clear the text
      close();
    }
  });

  input.addEventListener("focus", () => {
    if (input.value.trim() && panel.hidden) search();
  });
  box.addEventListener("focusout", (event) => {
    if (!box.contains(event.relatedTarget)) close();
  });

  return input;
}

// The search box above the map: `pick(id)` gets the node a person picks.
export function setUpFind(pick, searched) {
  const box = document.getElementById("estate-find");
  const input = setUpSearch(box, ({ id }) => pick(id), searched);
  box.hidden = false;

  let cameFrom = null; // what had the focus when the person pressed "/"
  document.addEventListener("keydown", (event) => {
    if (event.key !== "/" || !isForPage(event)) return;
    event.preventDefault(); // or the box would hold a "/"
    cameFrom = document.activeElement;
    input.focus();
    input.select();
  });
  // The first Escape closes the list. This is the next one.
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    event.preventDefault(); // the browser would clear the text
    const back = cameFrom;
    input.blur();
    if (back?.isConnected && isVisible(back)) back.focus({ preventScroll: true });
  });
  input.addEventListener("blur", () => {
    cameFrom = null;
  });

  return {
    setText(text) {
      input.value = text;
    },
  };
}

// A field that holds one asset: `pick(match)` gets the one a person picks. A text
// that nobody picked a match for goes away again, so the field never names
// another asset than the view shows.
export function setUpPicker(box, pick) {
  let kept = "";
  const input = setUpSearch(
    box,
    (match) => {
      kept = match.name;
      input.value = kept;
      pick(match);
    },
    () => {},
  );
  input.addEventListener("focus", () => input.select());
  box.addEventListener("focusout", (event) => {
    if (!box.contains(event.relatedTarget)) input.value = kept;
  });
  return {
    // Not while a person types: an answer may arrive in the middle of a word.
    setText(text) {
      const typing = document.activeElement === input && input.value !== kept;
      kept = text;
      if (!typing) input.value = text;
    },
  };
}
