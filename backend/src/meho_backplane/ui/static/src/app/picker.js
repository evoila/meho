// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Search instead of copy and paste: a text field with `data-picker="<kind>"` offers
// the records of that kind (GET /ui/pickers/<kind>). templates/_picker.html writes
// the attributes:
//
//   data-picker            targets, operations, connectors, agents, principals,
//                          people, sensors, dashboards or timezones
//   data-picker-writes     "name", or "id": the form sends the id, the field shows the name
//   data-picker-connector  the form field with the connector whose operations are offered
//   data-picker-off        "true" while the field offers nothing
//
// The field stays a text field. What a person types is sent as it is, so a pattern, a
// "*" or a pasted id still works, and the server decides. After a pick, any change of
// the text drops the picked id, so a form never sends another record than it shows.
//
// Click, type or press an arrow key to open the list. The arrow keys and Enter pick,
// Escape closes the list only. Names come from outside systems, so they go into the
// page as text only.

import { readJson } from "./topology-estate-read.js";

const WAIT_MS = 200;
const GAP = 4;
const MAX_HEIGHT = 320;
const MIN_WIDTH = 440;
// Older browsers have no top layer: there the fixed place and the z-index do the work.
const HAS_POPOVER = "popover" in HTMLElement.prototype;
const FAILED = "MEHO could not read the list. You can still type the value.";

const known = new WeakSet();
let popup = null; // one list for the page, in the dialog of the field that uses it
let current = null; // the field that has the list open
let count = 0;

function element(tag, className, text = "") {
  const made = document.createElement(tag);
  made.className = className;
  made.textContent = text;
  return made;
}

function makePopup() {
  const box = element("div", "picker-popup");
  if (HAS_POPOVER) box.popover = "manual";
  box.hidden = true;
  const list = element("ul", "picker-popup__list");
  list.id = "picker-options";
  list.setAttribute("role", "listbox");
  const status = element("p", "picker-popup__status");
  status.setAttribute("role", "status");
  box.append(list, status);
  // The field keeps the focus, so the list does not close before the click.
  box.addEventListener("mousedown", (event) => event.preventDefault());
  return { box, list, status };
}

// Under the field, or above it when there is more room.
function place(input) {
  const field = input.getBoundingClientRect();
  const below = window.innerHeight - field.bottom - 2 * GAP;
  const above = field.top - 2 * GAP;
  const up = below < 200 && above > below;
  const width = Math.min(Math.max(field.width, MIN_WIDTH), window.innerWidth - 2 * GAP);
  const { style } = popup.box;
  style.width = `${width}px`;
  style.left = `${Math.max(GAP, Math.min(field.left, window.innerWidth - GAP - width))}px`;
  style.maxHeight = `${Math.min(MAX_HEIGHT, up ? above : below)}px`;
  style.top = up ? "auto" : `${field.bottom + GAP}px`;
  style.bottom = up ? `${window.innerHeight - field.top + GAP}px` : "auto";
}

// The hidden field that sends the id, and the line that says which record it is.
function sendTheId(input) {
  // Both come right after the field. A page from the browser history has them already.
  let hidden = input.nextElementSibling;
  let note = hidden?.nextElementSibling;
  if (!hidden?.matches("input[data-picker-id]")) {
    hidden = element("input", "");
    hidden.type = "hidden";
    hidden.name = input.name;
    hidden.value = input.value;
    hidden.dataset.pickerId = "";
    note = element("span", "picker-note");
    note.dataset.pickerNote = "";
    note.id = `picker-note-${(count += 1)}`;
    input.after(hidden, note);
    input.removeAttribute("name");
    const described = [input.getAttribute("aria-describedby"), note.id];
    input.setAttribute("aria-describedby", described.filter(Boolean).join(" "));
  }
  return {
    pick({ id, detail }) {
      hidden.value = id;
      note.textContent = [detail, id].filter(Boolean).join(" · ");
    },
    type(text) {
      hidden.value = text;
      note.textContent = "";
    },
    get: () => hidden.value,
  };
}

function setUp(input) {
  if (known.has(input)) return;
  known.add(input);

  const kind = input.dataset.picker;
  const sent = input.dataset.pickerWrites === "id" ? sendTheId(input) : null;
  let options = [];
  let active = -1;
  let timer = 0;
  let newest = 0; // an answer to an older text is thrown away
  let running = null; // the request that is on its way
  let choosing = false;

  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");

  const isOpen = () => current?.input === input;

  function forget() {
    newest += 1;
    window.clearTimeout(timer);
    running?.abort();
    options = [];
    popup?.list.replaceChildren();
    setActive(-1);
  }

  function show(text) {
    popup.status.textContent = text;
    input.setAttribute("aria-expanded", String(options.length > 0));
    place(input);
  }

  function open() {
    if (isOpen()) return;
    current?.close();
    popup ??= makePopup();
    // A dialog makes the rest of the page inert, so the list goes into it.
    const host = input.closest("dialog") ?? document.body;
    document.querySelectorAll(".picker-popup").forEach((old) => old.remove());
    host.append(popup.box);
    const label = input.getAttribute("aria-label") || kind;
    popup.list.setAttribute("aria-label", label);
    input.setAttribute("aria-controls", popup.list.id);
    popup.box.hidden = false;
    if (HAS_POPOVER) popup.box.showPopover();
    current = { input, close };
  }

  function close() {
    if (!isOpen()) return;
    forget();
    current = null;
    if (HAS_POPOVER && popup.box.matches(":popover-open")) popup.box.hidePopover();
    popup.box.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-controls");
  }

  function setActive(index) {
    active = index;
    const rows = isOpen() ? [...popup.list.children] : [];
    rows.forEach((row, i) => row.setAttribute("aria-selected", String(i === index)));
    if (rows[index]) {
      input.setAttribute("aria-activedescendant", rows[index].id);
      rows[index].scrollIntoView({ block: "nearest" });
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  }

  function choose(option) {
    input.value = option.name;
    sent?.pick(option);
    close();
    // htmx, Alpine and the preview check listen to the field.
    choosing = true;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    choosing = false;
  }

  function makeRow(option, index) {
    const row = element("li", "picker-option");
    row.id = `picker-option-${index}`;
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", "false");
    row.append(element("span", "picker-option__name", option.name));
    if (option.detail) row.append(element("span", "picker-option__detail", option.detail));
    row.addEventListener("click", () => choose(option));
    return row;
  }

  function read(text, signal) {
    const query = { q: text.slice(0, 200) };
    const field = input.dataset.pickerConnector;
    const connector = field && input.form?.elements.namedItem(field)?.value.trim();
    if (connector) query.connector_id = connector;
    return readJson(`/ui/pickers/${encodeURIComponent(kind)}`, query, signal);
  }

  async function search() {
    const mine = newest;
    running = new AbortController();
    // An operation field may hold a pattern; its fixed parts are searched.
    const text = kind === "operations" ? input.value.replace(/[*?]+/g, " ") : input.value;
    try {
      const page = await read(text.trim(), running.signal);
      if (mine !== newest || !isOpen() || !page) return;
      const rows = page.options.map(makeRow);
      options = page.options;
      popup.list.replaceChildren(...rows);
      if (!rows.length) show("Nothing matches. What you typed stays in the field.");
      else if (page.complete === true) show(`${rows.length} found.`);
      else show(`The first ${rows.length}. Type more to find fewer.`);
    } catch {
      if (mine !== newest || !isOpen()) return;
      options = [];
      popup.list.replaceChildren();
      show(FAILED);
    }
  }

  function start(wait) {
    if (input.dataset.pickerOff === "true" || input.readOnly) {
      close();
      return;
    }
    open();
    forget();
    show("Searching…");
    timer = window.setTimeout(search, wait);
  }

  input.addEventListener("input", () => {
    if (choosing) return;
    sent?.type(input.value.trim());
    start(WAIT_MS);
  });
  input.addEventListener("click", () => {
    if (!isOpen()) start(0);
  });
  input.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!isOpen()) start(0);
      if (!options.length) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      const from = active < 0 && step < 0 ? 0 : active;
      setActive((from + step + options.length) % options.length);
    } else if (event.key === "Enter" && isOpen()) {
      // Without a marked row Enter does what it does in any field.
      if (!options[active]) return close();
      event.preventDefault();
      choose(options[active]);
    } else if (event.key === "Escape" && isOpen()) {
      // The list closes, not the dialog around it.
      event.preventDefault();
      event.stopPropagation();
      close();
    }
  });
  input.addEventListener("focusout", () => {
    // A name typed in full counts as picked: the form needs its id.
    const text = input.value.trim();
    const same = sent && options.find(({ name }) => name === text);
    if (same && sent.get() !== same.id) choose(same);
    else close();
  });

  // A form that comes back with an error holds the id: show the name again.
  const id = sent?.get();
  if (id) {
    read(id)
      .then((page) => {
        const found = page?.options.find((option) => option.id === id);
        if (!found || sent.get() !== id) return;
        input.value = found.name;
        sent.pick(found);
      })
      .catch(() => {}); // the field keeps the id, which is still right
  }
}

function setUpAll() {
  document.querySelectorAll("input[data-picker]").forEach(setUp);
  if (current && !current.input.isConnected) current.close();
}

setUpAll();
// Right after the swap, before a person can type. htmx:load comes later, and also
// for a page from the browser history.
document.addEventListener("htmx:afterSwap", setUpAll);
document.addEventListener("htmx:load", setUpAll);
// The list is fixed on the screen: it follows its field.
const follow = (event) => {
  if (current && !popup.box.contains(event.target)) place(current.input);
};
document.addEventListener("scroll", follow, { capture: true, passive: true });
window.addEventListener("resize", () => current && place(current.input));
