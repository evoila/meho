# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Measure the contrast of the text a person sees on an open page.

The text colour comes from the browser's computed style. The background
comes from a picture of the page with the text made see-through, so a
gradient, a half-transparent layer or a colour under the text counts as it
is drawn. The picture is the reason for not using a rule checker: those
give no answer for text on a gradient, and the console's cards have one.

All text must reach :data:`AA` (WCAG 2.2, 1.4.3). The lower limit for large
text is not used. Text of a switched-off control is left out, as WCAG does.
The graph is a canvas, so :func:`graph_text` asks Cytoscape for its colours.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

from playwright.sync_api import Page

AA = 4.5


@dataclass(frozen=True)
class Measured:
    """One piece of text and its contrast with what is behind it."""

    text: str
    where: str
    ratio: float

    def __str__(self) -> str:
        return f"{self.ratio:.2f}:1 {self.where} {self.text!r}"


def too_low(measured: list[Measured]) -> list[str]:
    return [str(m) for m in measured if m.ratio < AA]


def page_text(page: Page) -> list[Measured]:
    """Measure every visible text of *page*, form fields included."""
    height = page.evaluate("document.documentElement.scrollHeight")
    size = page.viewport_size
    assert size is not None
    if height > size["height"]:  # one picture must hold the whole page
        page.set_viewport_size({"width": size["width"], "height": height})
    page.evaluate("document.fonts.ready")
    texts = page.evaluate(_COLLECT)
    style = page.add_style_tag(content="* , *::placeholder { " + _SEE_THROUGH + " }")
    try:
        picture = base64.b64encode(page.screenshot(animations="disabled")).decode()
    finally:
        style.evaluate("tag => tag.remove()")
    found = page.evaluate(_COLOUR + _MEASURE, [picture, texts])
    return [Measured(**item) for item in found]


def graph_text(page: Page) -> list[Measured]:
    """Measure the labels of the graph, one per different pair of colours."""
    return [Measured(**item) for item in page.evaluate(_COLOUR + _GRAPH)]


#: ``color`` stays as it is: a border or a fill may be made from it.
_SEE_THROUGH = "-webkit-text-fill-color: transparent !important; text-shadow: none !important;"

_COLLECT = """() => {
  const found = [];
  const add = (element, text, colour, rects) => {
    text = text.trim().replace(/\\s+/g, " ").slice(0, 60);
    if (!text || element.closest(":disabled, [aria-disabled=true]")) return;
    if (!element.checkVisibility({opacityProperty: true, visibilityProperty: true})) return;
    // Clipped away completely: only a screen reader gets this text.
    for (let e = element; e; e = e.parentElement) {
      if (getComputedStyle(e).clipPath === "inset(50%)") return;
    }
    let opacity = 1;
    const boxes = [];  // scrolling boxes around the text: it is seen inside them only
    for (let e = element; e; e = e.parentElement) {
      const style = getComputedStyle(e);
      opacity *= Number(style.opacity);
      if (e !== document.body && /auto|scroll|hidden|clip/.test(style.overflowX + style.overflowY)
          && e !== document.documentElement) boxes.push(e.getBoundingClientRect());
    }
    for (const whole of rects) {
      const left = Math.max(whole.left, ...boxes.map(b => b.left + 1));
      const upper = Math.max(whole.top, ...boxes.map(b => b.top + 1));
      const r = new DOMRect(left, upper,
        Math.max(0, Math.min(whole.right, ...boxes.map(b => b.right - 1)) - left),
        Math.max(0, Math.min(whole.bottom, ...boxes.map(b => b.bottom - 1)) - upper));
      if (r.width < 2 || r.height < 2) continue;
      const x = r.x + r.width / 2, y = r.y + r.height / 2;
      // Something else is on top, or a scrolling box cuts the text off.
      const top = document.elementsFromPoint(x, y)
        .find(e => getComputedStyle(e).pointerEvents !== "none");
      if (!top || !(element.contains(top) || top.contains(element))) continue;
      found.push({text, colour, opacity, x: r.x, y: r.y, width: r.width, height: r.height,
                  where: element.tagName.toLowerCase() + "." + element.classList.value});
    }
  };
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const element = walker.currentNode.parentElement;
    if (element.closest("script, style, template, select, textarea")) continue;
    const range = document.createRange();
    range.selectNodeContents(walker.currentNode);
    add(element, walker.currentNode.data, getComputedStyle(element).webkitTextFillColor,
        range.getClientRects());
  }
  const typed = "input:not([type=checkbox], [type=radio], [type=hidden]), textarea, select";
  for (const field of document.querySelectorAll(typed)) {
    const empty = !field.value && field.placeholder;
    const text = empty ? field.placeholder
      : field.tagName === "SELECT" ? field.selectedOptions[0]?.text ?? "" : field.value;
    const style = getComputedStyle(field, empty ? "::placeholder" : null);
    const r = field.getBoundingClientRect();
    // Inside the border, and left of the arrow of a select.
    add(field, text, style.webkitTextFillColor,
        [new DOMRect(r.x + 8, r.y + 4, Math.max(r.width / 2 - 8, 4), r.height - 8)]);
  }
  return found;
}"""

#: Shared colour helpers; each script below is an arrow function after them.
_COLOUR = """(argument) => {
  const pixel = document.createElement("canvas").getContext("2d", {willReadFrequently: true});
  const rgba = css => {  // any CSS colour, oklch() too, as sRGB numbers
    pixel.clearRect(0, 0, 1, 1);
    pixel.fillStyle = css;
    pixel.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = pixel.getImageData(0, 0, 1, 1).data;
    return [r, g, b, a / 255];
  };
  const over = (top, alpha, under) => [0, 1, 2].map(i => top[i] * alpha + under[i] * (1 - alpha));
  const light = c => {
    const [r, g, b] = c.map(v => v / 255)
      .map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const contrast = (a, b) => {
    const [low, high] = [light(a), light(b)].sort((x, y) => x - y);
    return (high + 0.05) / (low + 0.05);
  };
"""

_MEASURE = """
  return (async ([picture, texts]) => {
    const image = new Image();
    image.src = "data:image/png;base64," + picture;
    await image.decode();
    const canvas = document.createElement("canvas");
    canvas.width = image.width;
    canvas.height = image.height;
    const drawing = canvas.getContext("2d", {willReadFrequently: true});
    drawing.drawImage(image, 0, 0);
    return texts.map(({text, where, colour, opacity, x, y, width, height}) => {
      // Whole pixels inside the text only: on a map that is zoomed out, one row
      // more is the border of the badge, and that is a fifth of the text.
      const [left, upper] = [Math.round(x), Math.round(y)];
      const area = drawing.getImageData(left, upper,
        Math.max(1, Math.round(x + width) - left),
        Math.max(1, Math.round(y + height) - upper)).data;
      const [r, g, b, a] = rgba(colour);
      const ratios = [];
      for (let i = 0; i < area.length; i += 4) {
        if (!area[i + 3]) continue;  // outside the picture
        const under = [area[i], area[i + 1], area[i + 2]];
        ratios.push(contrast(over([r, g, b], a * opacity, under), under));
      }
      // The worst 5% are left out: the edge of a badge or an icon can cross the box.
      ratios.sort((p, q) => p - q);
      return {text, where, ratio: ratios[Math.floor(ratios.length * 0.05)] ?? 0};
    });
  })(argument);
}"""

_GRAPH = """
  const cy = window.__mehoCy;
  const page = rgba(getComputedStyle(cy.container()).backgroundColor);
  const found = new Map();
  cy.elements().forEach(e => {
    const text = e.style("label");
    if (!text) return;
    // The label is inside a collapsed target, below any other node, and on
    // its own small background on an edge.
    const [fill, alpha] = e.isEdge()
      ? [e.style("text-background-color"), Number(e.style("text-background-opacity"))]
      : e.hasClass("collapsed-group")
        ? [e.style("background-color"), Number(e.style("background-opacity"))] : ["white", 0];
    const under = over(rgba(fill), alpha, page);
    const where = "graph " + (e.isEdge() ? "edge" : "node") + " on " + under.map(Math.round);
    const key = where + e.style("color");
    if (!found.has(key)) {
      found.set(key, {text, where, ratio: contrast(rgba(e.style("color")).slice(0, 3), under)});
    }
  });
  return [...found.values()];
}"""
