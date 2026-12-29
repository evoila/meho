// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The rule builder of the Policy page (templates/policy/_rule_form.html): says in one
// sentence what the rule does, marks which risk levels run at once, and warns about a
// level above the outer limit. It decides nothing: the server checks the rule.

const LEVELS = ["safe", "caution", "dangerous"];

const list = (words) =>
  words.length < 2 ? words.join("") : `${words.slice(0, -1).join(", ")} or ${words.at(-1)}`;

function sentence({ caller, roles, upTo, connectors, every }) {
  if (!roles.length) return "Choose at least one role.";
  if (!every && !connectors.length) return "Choose at least one connector.";
  const article = /^[AO]/.test(roles[0]) ? "an" : "a";
  const who =
    caller === "personal_agent"
      ? `the personal agent of ${article} ${list(roles)}`
      : `a service agent with the role ${list(roles)}`;
  const where = every ? "any connector" : list(connectors);
  const runs = list(LEVELS.slice(0, LEVELS.indexOf(upTo) + 1));
  return `When ${who} calls ${where}, a ${runs} call can run at once. Every other call waits for a person.`;
}

function update(form) {
  const chosen = (name) => [...form.querySelectorAll(`[name="${name}"]:checked`)];
  const [caller] = chosen("caller");
  const upTo = chosen("up_to")[0]?.value;
  if (!caller || !upTo) return;
  form.querySelector("[data-rule-sentence]").textContent = sentence({
    caller: caller.value,
    roles: chosen("roles").map((box) => box.value),
    upTo,
    connectors: chosen("connectors").map((box) => box.value),
    every: chosen("connector_scope")[0]?.value === "every",
  });
  const rank = (level) => LEVELS.indexOf(level);
  for (const tile of form.querySelectorAll("[data-rule-level]")) {
    const runs = rank(tile.dataset.ruleLevel) <= rank(upTo);
    tile.querySelector("[data-rule-level-says]").textContent = runs
      ? "can run at once"
      : "waits for a person";
  }
  form.querySelector("[data-rule-over-limit]").hidden = rank(upTo) <= rank(caller.dataset.limit);
}

const FORM = "form[data-policy-rule-form]";

document.addEventListener("change", (event) => {
  const form = event.target.closest?.(FORM);
  if (!form) return;
  // Naming a connector means "only these"; the server refuses both at once.
  if (event.target.name === "connectors" && event.target.checked) {
    form.querySelector('[name="connector_scope"][value="named"]').checked = true;
  }
  if (event.target.name === "connector_scope" && event.target.value === "every") {
    for (const box of form.querySelectorAll('[name="connectors"]')) box.checked = false;
  }
  update(form);
});
document.addEventListener("htmx:afterSwap", () => document.querySelectorAll(FORM).forEach(update));
