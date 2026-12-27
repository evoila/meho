// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The keys of the estate page. Tab goes from card to card. The lines come after
// the cards they join, and all lines of one drawing are one stop: a map can have
// hundreds of them. On top of that:
//
//   * the arrow keys go to the next card in that direction, or to the next line;
//   * L goes from a card to the lines that end at it, and back;
//   * D goes to the details, Escape closes them;
//   * + and - zoom, 0 makes the map fit, M shows the minimap.
//
// "/" and the keys of the search are in topology-estate-find.js. Enter and Space
// are what the browser does with a button. The person can look all of them up
// under "Keyboard" (#estate-keys).

import { detailsOpen, focusDetails } from "./topology-estate-details.js";
import { isVisible, motion } from "./topology-estate-draw.js";

const CARD = ".estate-card, .estate-node";
const ZOOM = { "+": "in", "=": "in", "-": "out", 0: "fit" };
const ARROWS = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };

// False for a key that belongs to a field, a dialog or the browser.
export function isForPage(event) {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return false;
  if (document.querySelector("dialog[open]")) return false;
  return !event.target.closest?.("input, textarea, select, [contenteditable]");
}

const holderOf = (card) => card.parentElement.closest(CARD);
const nameOf = (card) => card.querySelector("button");

function bringIntoView(element, behavior = motion()) {
  element.scrollIntoView({ block: "nearest", inline: "nearest", behavior });
}

function goToCard(card) {
  nameOf(card).focus({ preventScroll: true });
  // An open card can be larger than the map, so only its name must be there.
  bringIntoView(card.querySelector(CARD) ? nameOf(card) : card);
}

// The nearest card next to this one, in the same open card. One that is straight
// ahead counts as nearer than one to the side.
function nextCard(card, [x, y]) {
  const middle = (element) => {
    const { left, right, top, bottom } = element.getBoundingClientRect();
    return [(left + right) / 2, (top + bottom) / 2];
  };
  const [fromX, fromY] = middle(card);
  let nearest = null;
  let least = Infinity;
  for (const other of card.closest(".estate-canvas").querySelectorAll(CARD)) {
    if (other === card || holderOf(other) !== holderOf(card)) continue;
    const [toX, toY] = middle(other);
    const ahead = (toX - fromX) * x + (toY - fromY) * y;
    const aside = Math.abs((toX - fromX) * y) + Math.abs((toY - fromY) * x);
    if (ahead < 1 || ahead + 2 * aside >= least) continue;
    nearest = other;
    least = ahead + 2 * aside;
  }
  return nearest;
}

// `leave()` closes the details, `isPicked()` says that something is picked, also
// when its details are still on their way, `minimap` is that of the estate map and `say(text)` tells the person something.
export function setUpKeys({ leave, isPicked, minimap, say }) {
  const help = document.getElementById("estate-keys");
  help.hidden = false;
  let from = null; // the card that L was pressed on, and its lines

  function goToLine(line) {
    line.focus({ preventScroll: true });
    bringIntoView(line);
  }

  function goToLinesOf(card) {
    const id = card.dataset.group || card.dataset.node;
    const lines = [...card.closest(".estate-canvas").querySelectorAll(".estate-line")].filter(
      (line) => line.dataset.ends.split(" ").includes(id),
    );
    say(lines.length ? "" : "No line on the map ends at this card.");
    if (!lines.length) return;
    from = { card, lines };
    goToLine(lines[0]);
  }

  // Gives false when the person did not come from a card.
  function goBackFrom(line) {
    if (!from?.lines.includes(line) || !from.card.isConnected) return false;
    const { card } = from;
    from = null;
    goToCard(card);
    return true;
  }

  function nextLine(line, [x, y]) {
    const lines = from?.lines.includes(line) ? from.lines : [...line.parentElement.children];
    return lines[(lines.indexOf(line) + x + y + lines.length) % lines.length];
  }

  // Gives false when there is no map to zoom.
  function zoom(way) {
    const pressed = [...document.querySelectorAll(`[data-zoom="${way}"]`)].find(isVisible);
    if (!pressed) return false;
    const focused = document.activeElement;
    pressed.click();
    if (!focused?.closest?.(".estate-canvas")) return true;
    // A small card has no other button than its name.
    const card = focused.closest(CARD);
    if (!isVisible(focused) && card) nameOf(card).focus({ preventScroll: true });
    bringIntoView(document.activeElement, "instant");
    return true;
  }

  function escape(target) {
    if (help.open) {
      help.open = false;
      if (help.contains(target)) help.querySelector("summary").focus();
      return true;
    }
    if (detailsOpen() || isPicked()) {
      leave();
      return true;
    }
    const line = target.closest(".estate-line");
    return line !== null && goBackFrom(line);
  }

  // Gives true when the key did something.
  function press({ key, shiftKey, target }) {
    if (Object.hasOwn(ZOOM, key)) return zoom(ZOOM[key]);
    if (shiftKey) return false;
    const line = target.closest(".estate-canvas .estate-line");
    const card = !line && target.closest(".estate-canvas :is(.estate-card, .estate-node)");
    if (Object.hasOwn(ARROWS, key)) {
      if (line) goToLine(nextLine(line, ARROWS[key]));
      const next = card && nextCard(card, ARROWS[key]);
      if (next) goToCard(next);
      return Boolean(line || next); // else the browser scrolls the map
    }
    switch (key.toLowerCase()) {
      case "l":
        if (card) goToLinesOf(card);
        return card ? true : line !== null && goBackFrom(line);
      case "d":
        return detailsOpen() && (focusDetails(), true);
      case "m":
        return minimap.toggle();
      case "escape":
        return escape(target);
      default:
        return false;
    }
  }

  document.addEventListener("keydown", (event) => {
    // Escape in a menu of the console is for that menu.
    const { target } = event;
    if (target !== document.body && !target.closest?.(".estate-page")) return;
    if (isForPage(event) && press(event)) event.preventDefault();
  });

  document.addEventListener("focusin", ({ target }) => {
    // The person left the lines of the card. The details of a line lead back to it.
    if (from && !from.lines.includes(target) && !target.closest?.("#node-drawer")) from = null;
    // Tab comes back to the line where the person was.
    if (!target.matches?.(".estate-line")) return;
    for (const line of target.parentElement.children) {
      line.setAttribute("tabindex", line === target ? "0" : "-1");
    }
  });
}
