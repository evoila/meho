// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The top bar's menus in browsers without native popovers.
//
// The shared top bar (meho-ui's ``top_bar``) opens its user menu with a
// ``<button popovertarget>`` and a ``[popover]`` panel. Chrome 114 and
// Safari 17 were the first browsers to support that. The console supports
// Chrome 111 and Safari 16.4 (docs-site/install). In those browsers the
// closed panel is never hidden, and a click on the person's name does
// nothing. This file gives them a working menu. It does nothing in a
// browser with native popovers.
//
// Like the native popover:
//   * a click on a ``[popovertarget]`` button opens its panel, and a second
//     click closes it. Enter and Space on the button are clicks too;
//   * Escape closes the open panel and puts focus back on its button;
//   * a click outside the open panel closes it. Opening one panel closes
//     the other;
//   * the button's ``aria-expanded`` says whether its panel is open.
//
// ``styles.css`` hides closed panels (``html.meho-no-popover``, and before
// this file runs, ``@supports not selector(:popover-open)``) and marks the
// button of the open panel. Loaded with ``defer`` from ``base.html``: it
// needs the bar's buttons in the page. A static file, not an inline
// script, for the console's Content-Security-Policy.

(() => {
  "use strict";

  if (typeof HTMLElement === "undefined" || "popover" in HTMLElement.prototype) {
    return;
  }

  const OPEN = "meho-popover-open";
  let current = null; // { button, panel } of the open panel, or null

  document.documentElement.classList.add("meho-no-popover");
  for (const button of document.querySelectorAll("[popovertarget]")) {
    button.setAttribute("aria-expanded", "false");
  }

  const panelFor = (button) => {
    const id = button.getAttribute("popovertarget");
    return id ? document.getElementById(id) : null;
  };

  const close = (returnFocus) => {
    if (current === null) {
      return;
    }
    const { button, panel } = current;
    current = null;
    panel.classList.remove(OPEN);
    button.setAttribute("aria-expanded", "false");
    if (returnFocus) {
      button.focus();
    }
  };

  const open = (button, panel) => {
    close(false);
    panel.classList.add(OPEN);
    button.setAttribute("aria-expanded", "true");
    current = { button, panel };
  };

  document.addEventListener("click", (event) => {
    const target = event.target;
    const button = target && target.closest ? target.closest("[popovertarget]") : null;
    if (button) {
      const panel = panelFor(button);
      if (!panel) {
        return;
      }
      event.preventDefault();
      if (current !== null && current.panel === panel) {
        close(false);
      } else {
        open(button, panel);
      }
      return;
    }
    if (current !== null && !current.panel.contains(target)) {
      close(false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && current !== null) {
      close(true);
    }
  });
})();
