// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The tray above the estate map (#estate-tray). A target without nodes has no
// line and nothing inside. With many of them the map gets so large that nobody
// can read it, so their cards stand in the tray until the person wants them on
// the map.
//
// The card itself moves between the map and the tray; there is never a second
// one. So its health, its details and its mark work the same in both places.
//
//   * The server says which targets have no nodes (data-unmapped).
//   * When no target has nodes, all of them stay on the map: an empty map helps
//     nobody.
//   * A target whose nodes changed in the time of the marks (?drift=) is on the
//     map, or nobody would see that all of its nodes were removed.

// `targets` are the boxes of all targets, in the order of the page.
// `hasChanges(box)` says that the marks of the changes name this target, `all`
// that the person had every target on the map before, and `layOut()` draws the
// map again.
export function setUpTray({ canvas, targets, hasChanges, all, layOut }) {
  const tray = document.getElementById("estate-tray");
  const toggle = document.getElementById("estate-tray-toggle");
  const showAll = document.getElementById("estate-tray-all");
  const body = document.getElementById("estate-tray-body");
  const search = document.getElementById("estate-tray-text");
  const status = document.getElementById("estate-tray-status");
  const list = body.querySelector("ul");
  const cards = canvas.querySelector(".estate-cards");

  const empty = targets.filter((box) => "unmapped" in box.element.dataset);
  const movable = new Set(empty.length < targets.length ? empty : []);
  const onPage = "paged" in canvas.dataset ? " on this page" : "";
  let open = false;

  const isInTray = (box) => box.element.parentElement === list;
  const inTray = () => targets.filter(isInTray);
  const plural = (count) => `${count.toLocaleString("en-US")} target${count === 1 ? "" : "s"}`;

  // Puts every card where it belongs and keeps the order. A card that is there
  // already is not touched, so it keeps the focus.
  function place() {
    const next = new Map(); // list -> the card before which the next one goes
    for (const box of [...targets].reverse()) {
      const waits = movable.has(box) && !showAll.checked && !hasChanges(box);
      const home = waits ? list : cards;
      if (box.element.parentElement !== home) {
        box.element.removeAttribute("style"); // its place on the map
        box.element.hidden = false;
        home.insertBefore(box.element, next.get(home) || null);
      }
      next.set(home, box.element);
    }
    show();
  }

  function show() {
    const count = inTray().length;
    tray.hidden = !movable.size;
    toggle.hidden = !count;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.querySelector("span").textContent =
      `${plural(count)} without nodes${onPage} ${count === 1 ? "is" : "are"} not on the map`;
    body.hidden = !open || !count;
    filter();
  }

  // By the name and the product, as the card shows them.
  function filter() {
    const text = search.value.trim().toLowerCase();
    const boxes = inTray();
    let found = 0;
    for (const { name, element } of boxes) {
      const product = element.querySelector(".estate-card__product").textContent;
      const fits = [name, product].some((words) => words.toLowerCase().includes(text));
      element.hidden = !fits;
      found += fits;
    }
    status.textContent = !text
      ? ""
      : found
        ? `${found.toLocaleString("en-US")} of ${plural(boxes.length)}`
        : "No target here has this name or product.";
  }

  toggle.addEventListener("click", () => {
    open = !open;
    show();
  });
  search.addEventListener("input", filter);
  showAll.addEventListener("change", () => {
    place();
    layOut();
  });
  showAll.checked = all;
  place();

  return {
    place,
    onMap: () => targets.filter((box) => !isInTray(box)),
    // How many targets are not on the map.
    get count() {
      return inTray().length;
    },
    get all() {
      return showAll.checked;
    },
    // Opens the tray when the card of `box` is in it, so that a person sees it.
    reveal(box) {
      if (!isInTray(box)) return;
      open = true;
      if (box.element.hidden) search.value = "";
      show();
    },
    part: tray,
  };
}
