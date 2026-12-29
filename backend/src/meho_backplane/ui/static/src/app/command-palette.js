// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The command palette of the console (templates/palette/_dialog.html). Cmd+K on
// a Mac, Ctrl+K elsewhere, or the search button in the top bar opens it on any
// page. The server finds the matches (GET /ui/palette); htmx asks for them and
// puts them in. This script opens and closes the dialog and moves through the
// links, while the focus stays in the search field.
//
// A list belongs to the text it was made for. While a newer text waits for its
// answer, Enter does not open a link of the old list: it waits, and then opens
// the first match. A failed search removes the list and says that it failed.
//
// Loaded with ``defer`` from base.html, on every page. Plain first-party JS.

(function () {
  "use strict";

  var dialog = document.getElementById("meho-palette");
  if (!dialog) {
    return; // nobody is signed in
  }
  var input = document.getElementById("meho-palette-input");
  var list = document.getElementById("meho-palette-list");
  var problem = document.getElementById("meho-palette-problem");
  var status = document.getElementById("meho-palette-status");
  var isMac = /Mac|iPhone|iPad/.test(navigator.platform || "");

  var waiting = false; // the list is not the one for the text in the field
  var openFirst = false; // Enter was pressed while waiting
  var active = -1;

  function options() {
    return Array.prototype.slice.call(list.querySelectorAll('[role="option"]'));
  }

  function setActive(index) {
    var rows = options();
    active = rows.length ? index : -1;
    rows.forEach(function (row, i) {
      row.setAttribute("aria-selected", String(i === active));
    });
    if (active < 0) {
      input.removeAttribute("aria-activedescendant");
      return;
    }
    input.setAttribute("aria-activedescendant", rows[active].id);
    // The first one: show the title above it too.
    if (active === 0) {
      list.parentElement.scrollTop = 0;
    } else {
      rows[active].scrollIntoView({ block: "nearest" });
    }
  }

  function startWaiting() {
    waiting = true;
    openFirst = false;
    status.textContent = "Searching…";
  }

  function fail(text) {
    waiting = false;
    openFirst = false;
    list.replaceChildren();
    setActive(-1);
    input.setAttribute("aria-expanded", "false");
    status.textContent = "";
    problem.textContent = text;
    problem.hidden = false;
  }

  function openPalette() {
    if (dialog.open) {
      return;
    }
    input.value = "";
    list.replaceChildren();
    problem.hidden = true;
    setActive(-1);
    startWaiting();
    dialog.showModal();
    input.focus();
    input.dispatchEvent(new CustomEvent("meho:palette-load"));
  }

  function isShortcut(event) {
    if (event.altKey || event.shiftKey || event.isComposing) {
      return false;
    }
    // On a Mac, Ctrl+K deletes to the end of the line in a text field.
    var modifier = isMac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
    return modifier && String(event.key).toLowerCase() === "k";
  }

  // In the capture phase, so that an editor on the page does not take the key.
  document.addEventListener(
    "keydown",
    function (event) {
      if (!isShortcut(event)) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      if (event.repeat) {
        return;
      }
      if (dialog.open) {
        dialog.close();
      } else {
        openPalette();
      }
    },
    true,
  );

  document.querySelectorAll("[data-palette-open]").forEach(function (button) {
    button.addEventListener("click", openPalette);
    var hint = button.querySelector("kbd");
    if (hint && isMac) {
      hint.textContent = "⌘ K";
    }
  });

  dialog.addEventListener("keydown", function (event) {
    // Keys in the palette are not for the page behind it. Escape still closes
    // the dialog: the browser does that.
    event.stopPropagation();
    if (event.target !== input || event.isComposing) {
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      var count = options().length;
      if (count) {
        setActive((active + (event.key === "ArrowDown" ? 1 : -1) + count) % count);
      }
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (waiting) {
        openFirst = true;
      } else if (active >= 0) {
        options()[active].click();
      }
    }
  });

  input.addEventListener("input", startWaiting);

  // The focus stays in the field, so the arrow keys go on after a click.
  list.addEventListener("pointerdown", function (event) {
    event.preventDefault();
  });
  list.addEventListener("pointermove", function (event) {
    var index = options().indexOf(event.target.closest('[role="option"]'));
    if (index >= 0 && index !== active) {
      active = index;
      options().forEach(function (row, i) {
        row.setAttribute("aria-selected", String(i === index));
      });
      input.setAttribute("aria-activedescendant", options()[index].id);
    }
  });
  list.addEventListener("click", function (event) {
    var link = event.target.closest('[role="option"]');
    if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      dialog.close(); // the browser follows the link
    }
  });

  dialog.addEventListener("close", function () {
    openFirst = false;
  });

  function isOurs(event) {
    return event.detail && event.detail.elt === input;
  }

  document.body.addEventListener("htmx:afterSwap", function (event) {
    if (event.detail.target !== list) {
      return;
    }
    // An answer to an older text: the answer to the new one is on its way.
    var asked = new URL(event.detail.xhr.responseURL).searchParams.get("q") || "";
    if (asked !== input.value) {
      return;
    }
    var go = openFirst;
    waiting = false;
    openFirst = false;
    problem.hidden = true;
    setActive(0);
    // All matches, also those that did not fit. The first list is no search.
    var found = 0;
    list.querySelectorAll("[data-palette-total]").forEach(function (group) {
      found += Number(group.dataset.paletteTotal);
    });
    input.setAttribute("aria-expanded", String(found > 0));
    status.textContent = asked.trim() ? (found === 1 ? "1 match" : found + " matches") : "";
    if (go && active === 0 && dialog.open) {
      options()[0].click();
    }
  });

  ["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach(function (name) {
    document.body.addEventListener(name, function (event) {
      if (isOurs(event)) {
        fail("The search did not work, so nothing is shown. Try again in a moment.");
      }
    });
  });

  // An ended session or a changed tenant has its own banner on the page
  // (session-expiry.js, page-tenant.js). It would be behind the dialog.
  document.body.addEventListener("htmx:afterRequest", function (event) {
    var xhr = event.detail && event.detail.xhr;
    if (isOurs(event) && xhr && (xhr.status === 401 || xhr.status === 409)) {
      dialog.close();
    }
  });
})();
