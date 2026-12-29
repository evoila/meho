// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The targets of a service grant (templates/grants/_create.html): each target picked in
// the search field (picker.js) becomes a chip with its name. The form sends the text box
// "target_ids", one id per line, so what the chips show is what goes out. The server
// refuses a list that names a target twice, so the box never keeps an id twice.

import { readJson } from "./topology-estate-read.js";

const MOST_TARGETS = 50; // MAX_GRANT_TARGETS of the server
const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const names = new Map(); // id -> name, for the life of the page

const idsOf = (box) => [...new Set(box.value.toLowerCase().split(/[\s,]+/).filter(Boolean))];

function setIds(root, ids) {
  root.querySelector("[name=target_ids]").value = [...new Set(ids)].join("\n");
  draw(root);
}

function chip(root, id) {
  const item = document.createElement("li");
  item.className = "badge badge-soft h-auto max-w-full gap-1 py-1 wrap-anywhere";
  item.dataset.grantTarget = id;
  item.title = id;
  const name = names.get(id) ?? id;
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "btn btn-ghost btn-square btn-xs shrink-0";
  remove.textContent = "×";
  remove.setAttribute("aria-label", `Remove ${name}`);
  remove.addEventListener("click", () => {
    setIds(root, idsOf(root.querySelector("[name=target_ids]")).filter((other) => other !== id));
    root.querySelector("[data-grant-target-search]").focus();
  });
  item.append(name, remove);
  return item;
}

function draw(root) {
  const ids = idsOf(root.querySelector("[name=target_ids]"));
  const list = root.querySelector("[data-grant-target-list]");
  list.replaceChildren(...ids.map((id) => chip(root, id)));
}

// A form that comes back with an error holds the ids only: read the names again. Text
// that is no id, and ids above the limit, stay in the box: the server says what is wrong.
async function setUp(root) {
  if (root.dataset.ready) return;
  root.dataset.ready = "true";
  const box = root.querySelector("[name=target_ids]");
  box.addEventListener("input", () => draw(root));
  box.addEventListener("change", () => setIds(root, idsOf(box)));
  setIds(root, idsOf(box));
  const known = idsOf(box).filter((id) => UUID.test(id)).slice(0, MOST_TARGETS);
  for (const id of known.filter((one) => !names.has(one))) {
    try {
      const page = await readJson("/ui/pickers/targets", { q: id });
      const found = page?.options.find((option) => option.id === id);
      if (found) names.set(id, found.name);
    } catch {
      break; // the chips keep the ids, which are still right
    }
  }
  draw(root);
}

document.addEventListener("change", (event) => {
  if (!event.target.matches?.("[data-grant-target-search]")) return;
  const search = event.target;
  const root = search.closest("[data-grant-targets]");
  const picked = search.nextElementSibling; // the hidden field of picker.js
  // Typed text that is no pick stays in the field.
  if (!picked?.matches("[data-picker-id]") || !UUID.test(picked.value.toLowerCase())) return;
  const id = picked.value.toLowerCase();
  names.set(id, search.value);
  setIds(root, [...idsOf(root.querySelector("[name=target_ids]")), id]);
  search.value = picked.value = "";
  picked.nextElementSibling.textContent = "";
});

document.addEventListener("htmx:afterSwap", () =>
  document.querySelectorAll("[data-grant-targets]").forEach(setUp),
);
