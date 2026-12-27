// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The minimap in the corner of the estate map: a box for each target, and a
// frame around the part that is in view. A click or a drag moves the map there.
//
// It draws what the last layout said and asks the server for nothing. It is for
// the mouse and for touch: with the keyboard, the arrow keys move the map itself.
// So a screen reader gets the button that shows it, and not the drawing.

import { isVisible, motion } from "./topology-estate-draw.js";

const SVG = "http://www.w3.org/2000/svg";
const KEPT = "meho.topology.minimap"; // in this browser, "open" or "closed"

function wasOpen() {
  try {
    return window.localStorage.getItem(KEPT) === "open";
  } catch {
    return false; // the browser keeps nothing for this page
  }
}

function keep(open) {
  try {
    window.localStorage.setItem(KEPT, open ? "open" : "closed");
  } catch {
    // It works without that; the next page starts with it closed.
  }
}

const isLength = (value) => Number.isFinite(value) && value > 0;

// `view` is the box that scrolls, `zoom()` gives how large the map is now.
export function setUpMinimap({ view, zoom }) {
  const toggle = document.getElementById("estate-minimap-toggle");
  const panel = document.getElementById("estate-minimap");
  const drawing = panel.querySelector("svg");
  const cards = drawing.querySelector("g");
  const frame = drawing.querySelector(".estate-minimap__view");
  let open = wasOpen();
  let size = null; // of the map without zoom, once it is drawn

  function place(rect, box) {
    for (const [name, value] of Object.entries(box)) rect.setAttribute(name, String(value));
  }

  // Puts the frame around what is in view.
  function follow() {
    if (panel.hidden || !size) return;
    const scale = zoom();
    if (!isLength(scale)) return;
    const part = (start, length, whole) => {
      // Safari scrolls past the start for a moment, and then `start` is below 0.
      const from = Math.max(0, Math.min(start / scale, whole));
      return [from, Math.min(length / scale, whole - from)];
    };
    const [x, width] = part(view.scrollLeft, view.clientWidth, size.width);
    const [y, height] = part(view.scrollTop, view.clientHeight, size.height);
    place(frame, { x, y, width, height });
  }

  function show() {
    panel.hidden = !open || !size;
    toggle.hidden = !size;
    toggle.setAttribute("aria-expanded", String(open));
    follow();
  }

  function press() {
    open = !open;
    keep(open);
    show();
  }

  // Moves the map so that this point is in the middle.
  function goTo(event, behavior) {
    const ctm = drawing.getScreenCTM();
    if (!ctm || ctm.a === 0 || ctm.d === 0) return; // the drawing has no size on the screen
    const at = new DOMPoint(event.clientX, event.clientY).matrixTransform(ctm.inverse());
    if (!Number.isFinite(at.x) || !Number.isFinite(at.y)) return;
    view.scrollTo({
      left: at.x * zoom() - view.clientWidth / 2,
      top: at.y * zoom() - view.clientHeight / 2,
      behavior,
    });
  }

  toggle.addEventListener("click", press);
  view.addEventListener("scroll", follow, { passive: true });
  new ResizeObserver(follow).observe(view);
  // The focus stays on the card where the person was.
  drawing.addEventListener("mousedown", (event) => event.preventDefault());
  drawing.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    drawing.setPointerCapture(event.pointerId);
    goTo(event, motion());
  });
  drawing.addEventListener("pointermove", (event) => {
    if (drawing.hasPointerCapture(event.pointerId)) goTo(event, "instant");
  });

  return {
    // `laidOut` is the answer of elkjs, or null when there is no map.
    draw(laidOut) {
      const drawn = isLength(laidOut?.width) && isLength(laidOut?.height);
      size = drawn ? { width: laidOut.width, height: laidOut.height } : null;
      if (!size) {
        cards.replaceChildren();
      } else {
        drawing.setAttribute("viewBox", `0 0 ${size.width} ${size.height}`);
        cards.replaceChildren(
          ...laidOut.children.map(({ x, y, width, height }) => {
            const rect = document.createElementNS(SVG, "rect");
            place(rect, { x, y, width, height });
            return rect;
          }),
        );
      }
      show();
    },
    follow,
    // For the key. Gives false when there is no map to show.
    toggle() {
      if (!isVisible(toggle)) return false;
      press();
      return true;
    },
    button: toggle,
  };
}
