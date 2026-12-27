// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Turns a map of the estate page into a PNG: the map as it is on the screen at
// the normal zoom, and under it a footer that says what the map is about
// (topology-estate-export.js has the words).
//
// The browser has laid the map out already. This script reads where each box,
// each line of text and each SVG shape is and in which colour, and draws them
// again on a canvas. So the picture has the theme of the page, and:
//
//   * it has only what a person can see. It reads no attribute, no id, no title
//     and no text that is there for a screen reader only;
//   * it asks the server for nothing, and puts no HTML and no SVG into an image.
//     Such an image can stop the browser from giving the canvas back.

import { asOnTheMap } from "./topology-estate-draw.js";

const SCALE = 2;
// A larger picture can end the tab, or come back empty: browsers have different
// limits, and each pixel takes four bytes of memory.
const MAX_SIDE = 16384;
const MAX_PIXELS = 40_000_000;
// Below this nobody can read the cards any more.
const MIN_SCALE = 0.5;
const MIN_WIDTH = 760; // of the footer, also when the map is narrower
const FOOTER = { padding: 24, label: 96, size: 14, line: 20, small: 12, gap: 12 };

export class TooLarge extends Error {}

// ---- reading the map --------------------------------------------------------

const SIDES = ["Top", "Right", "Bottom", "Left"];
const isClear = (colour) =>
  colour === "none" || colour === "transparent" || colour === "rgba(0, 0, 0, 0)";
const fontOf = (style) =>
  `${style.fontStyle} ${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;

// A node of this tree is a stacking context: `parts` in the order of the page,
// then `above`, the ones with a z-index.
const layer = (z) => ({ z, parts: [], above: [] });

// The lines of a text node as the browser broke them. White space counts as in
// HTML.
function linesOf(node) {
  const { data } = node;
  const start = data.search(/\S/);
  if (start < 0) return [];
  const end = data.trimEnd().length;
  const range = document.createRange();
  const rectsOf = (from, to) => {
    range.setStart(node, from);
    range.setEnd(node, to);
    return [...range.getClientRects()];
  };
  const whole = rectsOf(start, end);
  if (!whole.length) return [];
  if (whole.length === 1) return [{ start, end, rect: whole[0] }];
  const lines = [];
  let at = start;
  for (const character of data.slice(start, end)) {
    const from = at;
    at += character.length;
    if (!character.trim()) continue;
    const [rect] = rectsOf(from, at);
    if (!rect) continue;
    const line = lines.at(-1);
    if (line && Math.abs(rect.top - line.rect.top) < rect.height / 2) line.end = at;
    else lines.push({ start: from, end: at });
    // The rectangle of what is on this line until now.
    const now = lines.at(-1);
    [now.rect] = rectsOf(now.start, now.end);
  }
  return lines;
}

function shapeOf(element) {
  const number = (name) => Number(element.getAttribute(name)) || 0;
  const path = new Path2D(element.localName === "path" ? element.getAttribute("d") : undefined);
  switch (element.localName) {
    case "path":
      return path;
    case "circle":
      path.arc(number("cx"), number("cy"), number("r"), 0, 2 * Math.PI);
      return path;
    case "ellipse":
      path.ellipse(number("cx"), number("cy"), number("rx"), number("ry"), 0, 0, 2 * Math.PI);
      return path;
    case "rect":
      path.roundRect(number("x"), number("y"), number("width"), number("height"), number("rx"));
      return path;
    case "polyline":
      for (const { x, y } of element.points) path.lineTo(x, y);
      return path;
    default:
      return null;
  }
}

// Reads everything on `canvas`, the element with the cards and the lines of one
// map. Nothing is painted in between, so a person sees no change.
export function readMap(canvas) {
  const root = layer(0);
  // These titles move when the map scrolls. In the picture they are at the top.
  const titles = [...canvas.querySelectorAll(".estate-focus__column-title")];
  for (const title of titles) title.style.position = "relative";
  try {
    asOnTheMap(canvas, () => {
      const outer = canvas.getBoundingClientRect();
      const zoom = outer.width / canvas.offsetWidth;
      const place = (rect) => ({
        x: (rect.left - outer.left) / zoom,
        y: (rect.top - outer.top) / zoom,
        width: rect.width / zoom,
        height: rect.height / zoom,
      });
      for (const child of canvas.children) readElement(child, root, place);
    });
  } finally {
    for (const title of titles) title.style.removeProperty("position");
  }
  return { width: canvas.offsetWidth, height: canvas.offsetHeight, root };
}

function readElement(element, parent, place) {
  const style = getComputedStyle(element);
  if (style.display === "none" || style.visibility !== "visible" || style.opacity === "0") return;
  // Words for a screen reader. A person does not see them.
  if (style.clipPath !== "none") return;
  let own = parent;
  const drawing = element.localName === "svg";
  const z = style.position === "static" ? "auto" : style.zIndex;
  if (z !== "auto" || (drawing && style.position !== "static")) {
    own = layer(Number(z) || 0);
    parent.above.push(own);
  }
  if (drawing) return readDrawing(element, style, own, place);
  // An element with "contents" has no box, but what is in it has.
  if (style.display !== "contents") readBox(element, style, own, place);
  readSign(element, style, own, place);
  for (const child of element.childNodes) {
    if (child.nodeType === Node.ELEMENT_NODE) readElement(child, own, place);
    if (child.nodeType !== Node.TEXT_NODE) continue;
    for (const { start, end, rect } of linesOf(child)) {
      own.parts.push({
        ...textPart(child.data.slice(start, end).replace(/\s+/g, " "), style),
        ...place(rect),
      });
    }
  }
}

const textPart = (text, style) => ({
  text,
  font: fontOf(style),
  colour: style.color,
  underline: style.textDecorationLine.includes("underline"),
});

function readBox(element, style, own, place) {
  const box = {
    ...place(element.getBoundingClientRect()),
    radius: parseFloat(style.borderTopLeftRadius) || 0,
    fill: style.backgroundColor,
    borders: SIDES.map((side) => ({
      width: style[`border${side}Style`] === "none" ? 0 : parseFloat(style[`border${side}Width`]),
      dashed: style[`border${side}Style`] === "dashed",
      colour: style[`border${side}Color`],
    })),
    outline: style.outlineStyle === "none" ? 0 : parseFloat(style.outlineWidth),
    outlineColour: style.outlineColor,
    outlineOffset: parseFloat(style.outlineOffset) || 0,
  };
  if (isClear(box.fill) && !box.outline && !box.borders.some(({ width }) => width)) return;
  own.parts.push({ box });
}

// The sign in front of a badge ("+", "~"): the styles have it, not the page.
function readSign(element, style, own, place) {
  const content = getComputedStyle(element, "::before").content;
  const sign = /^"([^"\\]+)"/.exec(content)?.[1].trim();
  if (!sign) return;
  const range = document.createRange();
  range.selectNodeContents(element);
  const text = place(range.getBoundingClientRect());
  const box = place(element.getBoundingClientRect());
  const inside = parseFloat(style.borderLeftWidth) + parseFloat(style.paddingLeft);
  own.parts.push({ ...textPart(sign, style), ...text, x: box.x + inside });
}

function readDrawing(svg, style, own, place) {
  const at = place(svg.getBoundingClientRect());
  const { width } = svg.viewBox.baseVal;
  const scale = width ? at.width / width : 1;
  const turned = parseFloat(style.rotate) || 0; // "none" gives 0
  const shapes = [];
  for (const element of svg.querySelectorAll("path, circle, ellipse, rect, polyline")) {
    const { fill, stroke, strokeWidth, strokeLinecap, strokeLinejoin } = getComputedStyle(element);
    if (isClear(fill) && isClear(stroke)) continue;
    const path = shapeOf(element);
    shapes.push({
      path,
      fill,
      stroke,
      width: parseFloat(strokeWidth),
      cap: strokeLinecap,
      join: strokeLinejoin,
    });
  }
  own.parts.push({ ...at, scale, turned, shapes });
}

// ---- drawing ------------------------------------------------------------------

function draw(pen, { parts, above }) {
  for (const part of parts) {
    if (part.box) drawBox(pen, part.box);
    else if (part.shapes) drawShapes(pen, part);
    else drawText(pen, part);
  }
  // The same z-index: the order of the page. `sort` keeps it.
  for (const next of [...above].sort((a, b) => a.z - b.z)) draw(pen, next);
}

function drawText(pen, { text, x, y, width, font, colour, underline }) {
  pen.font = font;
  pen.fillStyle = colour;
  const base = y + pen.measureText(text).fontBoundingBoxAscent;
  pen.fillText(text, x, base);
  if (underline) pen.fillRect(x, base + 2, width, 1);
}

function round(x, y, width, height, radius) {
  const path = new Path2D();
  const most = Math.max(0, Math.min(radius, width / 2, height / 2));
  path.roundRect(x, y, Math.max(0, width), Math.max(0, height), most);
  return path;
}

// A frame whose outer edge is this rectangle.
function drawFrame(pen, { x, y, width, height }, radius, { width: line, colour, dashed }) {
  pen.strokeStyle = colour;
  pen.lineWidth = line;
  pen.setLineDash(dashed ? [Math.max(3, line * 2), Math.max(3, line * 2)] : []);
  pen.stroke(round(x + line / 2, y + line / 2, width - line, height - line, radius - line / 2));
  pen.setLineDash([]);
}

function drawBox(pen, box) {
  const { x, y, width, height, radius, fill, borders, outline, outlineOffset: offset } = box;
  if (!isClear(fill)) {
    pen.fillStyle = fill;
    pen.fill(round(x, y, width, height, radius));
  }
  const [top, right, bottom, left] = borders;
  const same = borders.every((side) => side.width === top.width && side.colour === top.colour);
  if (same) {
    if (top.width) drawFrame(pen, box, radius, top);
  } else {
    // Each side has its own part of the ring between the two edges.
    const [x2, y2] = [x + width, y + height];
    const [inX, inY] = [x + left.width, y + top.width];
    const [inX2, inY2] = [x2 - right.width, y2 - bottom.width];
    const ring = round(x, y, width, height, radius);
    ring.addPath(round(inX, inY, inX2 - inX, inY2 - inY, radius - top.width));
    // The corners belong to the wide side as far as the round part goes.
    const cut = (outer, inner) => outer + Math.sign(inner - outer) * radius;
    const corners = {
      left: [[x, y], [cut(x, x2), cut(y, y2)], [cut(x, x2), cut(y2, y)], [x, y2]],
      right: [[x2, y], [cut(x2, x), cut(y, y2)], [cut(x2, x), cut(y2, y)], [x2, y2]],
      top: [[x, y], [cut(x, x2), cut(y, y2)], [cut(x2, x), cut(y, y2)], [x2, y]],
      bottom: [[x, y2], [cut(x, x2), cut(y2, y)], [cut(x2, x), cut(y2, y)], [x2, y2]],
    };
    for (const [name, side] of Object.entries({ top, right, bottom, left })) {
      if (!side.width) continue;
      const part = new Path2D();
      for (const [cornerX, cornerY] of corners[name]) part.lineTo(cornerX, cornerY);
      part.closePath();
      pen.save();
      pen.clip(part);
      pen.fillStyle = side.colour;
      pen.fill(ring, "evenodd");
      pen.restore();
    }
  }
  if (outline) {
    const more = offset + outline;
    const around = { x: x - more, y: y - more, width: width + 2 * more, height: height + 2 * more };
    drawFrame(pen, around, radius + more, { width: outline, colour: box.outlineColour });
  }
}

function drawShapes(pen, { x, y, width, height, scale, turned, shapes }) {
  pen.save();
  pen.translate(x, y);
  if (turned) {
    pen.translate(width / 2, height / 2);
    pen.rotate((turned * Math.PI) / 180);
    pen.translate(-width / 2, -height / 2);
  }
  pen.scale(scale, scale);
  for (const { path, fill, stroke, width: line, cap, join } of shapes) {
    if (!isClear(fill)) {
      pen.fillStyle = fill;
      pen.fill(path);
    }
    if (isClear(stroke) || !line) continue;
    pen.strokeStyle = stroke;
    pen.lineWidth = line;
    pen.lineCap = cap;
    pen.lineJoin = join;
    pen.stroke(path);
  }
  pen.restore();
}

// ---- the footer ---------------------------------------------------------------

const TOKENS = {
  page: "--color-base-200",
  card: "--color-base-100",
  edge: "--color-base-300",
  text: "--color-base-content",
  primary: "--color-primary",
  muted: "--meho-text-muted",
  subtle: "--meho-text-subtle",
  healthy: "--meho-success-text",
  warning: "--meho-warning-text",
  critical: "--meho-error-text",
};

// The colours of the theme that the person sees now.
function readColours(pen) {
  const style = getComputedStyle(document.documentElement);
  return Object.fromEntries(
    Object.entries(TOKENS).map(([name, token]) => {
      const value = style.getPropertyValue(token).trim();
      // A canvas keeps its old colour when it does not know the new one.
      if (!CSS.supports("color", value)) throw new Error(`the theme has no ${token}`);
      pen.fillStyle = value;
      return [name, pen.fillStyle];
    }),
  );
}

// Breaks a text into lines. A word that is too long is broken anywhere.
function wrap(pen, text, width) {
  const fits = (words) => pen.measureText(words).width <= width;
  const lines = [""];
  for (const word of text.split(/\s+/).filter(Boolean)) {
    const longer = lines.at(-1) ? `${lines.at(-1)} ${word}` : word;
    if (fits(longer)) {
      lines[lines.length - 1] = longer;
      continue;
    }
    if (lines.at(-1)) lines.push("");
    for (const character of word) {
      if (lines.at(-1) && !fits(lines.at(-1) + character)) lines.push("");
      lines[lines.length - 1] += character;
    }
  }
  return lines;
}

// The signs of the legend, in a box of 24 x 14 whose corner is at 0, 0.
function drawSign(pen, { sign, colour }, colours) {
  const ink = colours[colour];
  const box = { x: 0, y: 0, width: 24, height: 14 };
  if (sign === "line" || sign === "arrow") {
    pen.fillStyle = ink;
    pen.fillRect(0, 6, 24, 2);
    if (sign === "line") return;
    pen.beginPath();
    for (const [x, y] of [[24, 7], [14, 2], [14, 12]]) pen.lineTo(x, y);
    pen.fill();
  } else if (sign === "dot") {
    pen.fillStyle = ink;
    pen.beginPath();
    pen.arc(16, 7, 5, 0, 2 * Math.PI);
    pen.fill();
  } else if (sign === "pill" || sign === "dashed") {
    drawFrame(pen, box, sign === "pill" ? 7 : 3, { width: 1.5, colour: ink, dashed: true });
  } else if (sign === "frame") {
    drawFrame(pen, box, 3, { width: 3, colour: ink });
  } else {
    pen.fillStyle = ink; // the sign is a letter
    pen.fillText(sign, 12, 11);
  }
}

// Draws the footer with its corner at 0, 0 and gives its height. Without
// `colours` it only measures.
function drawFooter(pen, { title, rows, gaps, whole, legend }, width, family, colours) {
  const { padding, label, size, line, small, gap } = FOOTER;
  const font = (weight, pixels) => `${weight} ${pixels}px ${family}`;
  const right = width - padding;
  let y = padding;

  const write = (text, x, weight, colour) => {
    pen.font = font(weight, size);
    for (const words of wrap(pen, text, right - x)) {
      if (colours) {
        pen.fillStyle = colours[colour];
        pen.fillText(words, x, y + 15);
      }
      y += line;
    }
  };

  write(title, padding, 600, "text");
  y += gap / 2;
  for (const [name, text] of rows) {
    const top = y;
    write(name, padding, 400, "muted");
    y = top;
    write(text, padding + label, 400, "text");
  }

  y += gap;
  if (gaps.length) {
    const top = y;
    y += gap / 2;
    write("This map is not complete:", padding + gap, 600, "warning");
    for (const text of gaps) {
      const first = y;
      write("-", padding + gap, 400, "warning");
      y = first;
      write(text, padding + gap + 12, 400, "warning");
    }
    y += gap / 2;
    if (colours) {
      pen.fillStyle = colours.warning;
      pen.fillRect(padding, top, 3, y - top);
    }
  } else {
    write(whole, padding, 400, "muted");
  }

  y += gap;
  pen.font = font(400, small);
  let x = padding;
  for (const item of legend) {
    const room = 32 + pen.measureText(item.text).width;
    if (x > padding && x + room > right) {
      x = padding;
      y += line;
    }
    if (colours) {
      pen.save();
      pen.translate(x, y + 3);
      pen.textAlign = "center";
      pen.font = font(600, size);
      drawSign(pen, item, colours);
      pen.restore();
      pen.font = font(400, small);
      pen.fillStyle = colours.text;
      pen.fillText(item.text, x + 32, y + 14);
    }
    x += room + 20;
  }
  return y + line + padding;
}

// ---- the picture -----------------------------------------------------------------

// The largest scale at which the picture keeps the limits. The footer always has
// the full one: a map that is made smaller must not hide what it says.
function measure(pen, map, about, family) {
  for (let scale = SCALE; scale >= MIN_SCALE; scale -= 0.05) {
    const width = Math.ceil(Math.max(map.width * scale, MIN_WIDTH * SCALE));
    const text = about(scale / SCALE);
    const footer = Math.ceil(drawFooter(pen, text, width / SCALE, family) * SCALE);
    const mapHeight = Math.ceil(map.height * scale);
    const height = mapHeight + footer;
    if (width > MAX_SIDE || height > MAX_SIDE || width * height > MAX_PIXELS) continue;
    return { scale, width, height, mapHeight, text };
  }
  throw new TooLarge();
}

// Gives the PNG of a map that `readMap` has read. `about(size)` gives the words of
// the footer; `size` is 1, or less when the map had to be made smaller. Throws
// when there is no picture, and never gives an empty one.
export async function makePicture(map, about) {
  const canvas = document.createElement("canvas");
  try {
    // In the normal memory: it is read once as a whole, and the memory of the
    // graphics card has lower limits.
    const pen = canvas.getContext("2d", { willReadFrequently: true });
    if (!pen) throw new Error("the browser gives no canvas");
    const family = getComputedStyle(document.body).fontFamily;
    const { scale, width, height, mapHeight, text } = measure(pen, map, about, family);
    [canvas.width, canvas.height] = [width, height];
    const colours = readColours(pen);

    pen.fillStyle = colours.page;
    pen.fillRect(0, 0, width, height);
    pen.save();
    pen.translate((width - map.width * scale) / 2, 0);
    pen.scale(scale, scale);
    draw(pen, map.root);
    pen.restore();

    pen.fillStyle = colours.card;
    pen.fillRect(0, mapHeight, width, height - mapHeight);
    pen.fillStyle = colours.subtle;
    pen.fillRect(0, mapHeight, width, SCALE);
    pen.save();
    pen.translate(0, mapHeight);
    pen.scale(SCALE, SCALE);
    drawFooter(pen, text, width / SCALE, family, colours);
    pen.restore();

    // A canvas over the limit of the browser takes everything and stays empty.
    if (pen.getImageData(width - 1, height - 1, 1, 1).data[3] !== 255) {
      throw new Error("the canvas is empty");
    }
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
    if (!blob?.size) throw new Error("the browser gives no PNG");
    return blob;
  } finally {
    canvas.width = canvas.height = 0; // gives the memory back at once
  }
}
