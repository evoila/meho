// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// Runs the command palette (``templates/_command_palette.html``). Cmd+K or
// Ctrl+K opens and closes it on every console page, and so does the Search
// button in the top bar.
//
// The pages are already in the dialog; this script hides the ones that do not
// match. For the records it lets htmx ask ``GET /ui/palette/search``, so the
// request has the tenant of the page and a session that ended shows the usual
// banner. Three rules:
//
//   * Only the answer to the text in the field counts. An older one is dropped.
//   * Enter never opens a record that was found for an older text. It waits for
//     the answer and then opens the first match.
//   * A search that failed says so. It never looks like "nothing matches".

(function () {
  "use strict";

  var DELAY_MS = 150;
  var OPTION = '[role="option"]';

  var dialog = document.getElementById("meho-palette");
  if (!dialog) return; // a page without a session
  var input = document.getElementById("meho-palette-text");
  var list = document.getElementById("meho-palette-list");
  var records = document.getElementById("meho-palette-records");
  var pages = dialog.querySelector("[data-palette-pages]");
  var note = dialog.querySelector("[data-palette-note]");
  var busy = dialog.querySelector("[data-palette-busy]");

  var picked = null; // the line that Enter opens
  var timer = 0;
  var request = null; // the one request whose answer counts
  var waiting = false; // the answer for the text in the field is still to come
  var openWhenFound = false; // Enter was pressed while waiting
  var pagesOnly = false; // the role of the person finds no records
  var ids = 0;

  function shown(root) {
    return Array.from(root.querySelectorAll(OPTION)).filter(function (option) {
      return !option.closest("[hidden]");
    });
  }

  function pick(option) {
    if (picked) picked.setAttribute("aria-selected", "false");
    picked = option || null;
    if (!picked) {
      input.removeAttribute("aria-activedescendant");
      return;
    }
    picked.id = picked.id || "meho-palette-option-" + ++ids;
    picked.setAttribute("aria-selected", "true");
    input.setAttribute("aria-activedescendant", picked.id);
    picked.scrollIntoView({ block: "nearest" });
  }

  function move(step) {
    var options = shown(list);
    if (!options.length) return;
    var at = options.indexOf(picked);
    pick(at < 0 ? options[step > 0 ? 0 : options.length - 1]
      : options[(at + step + options.length) % options.length]);
  }

  function say(text) {
    note.textContent = text;
  }

  function wait(on) {
    waiting = on;
    busy.classList.toggle("invisible", !on);
  }

  function filterPages(text) {
    var wanted = text.toLowerCase();
    pages.querySelectorAll(OPTION).forEach(function (option) {
      var label = option.querySelector("[data-palette-label]").textContent;
      option.hidden = !label.toLowerCase().includes(wanted);
    });
    pages.hidden = false;
    pages.hidden = !shown(pages).length;
  }

  function whyNot(status) {
    if (status === 403) {
      return "Your role finds pages only. Targets, approvals, agents and runbooks need the Operator role.";
    }
    if (status === 401 || status === 409) {
      return "The search needs a fresh page. Close this window and reload the page.";
    }
    return "The search for targets, approvals, agents and runbooks failed, so matches can be missing. Pages still work.";
  }

  function forgetRequest() {
    window.clearTimeout(timer);
    openWhenFound = false;
    request = null;
    window.htmx.trigger(input, "htmx:abort");
  }

  function finish(text) {
    if (picked && !picked.isConnected) pick(null);
    if (!picked) pick(shown(list)[0]);
    if (!picked && !note.textContent) say("Nothing matches “" + text + "”.");
  }

  function onText() {
    var text = input.value.trim();
    forgetRequest();
    say("");
    filterPages(text);
    list.parentElement.scrollTop = 0;
    pick(shown(pages)[0]);
    if (!text || pagesOnly) {
      wait(false);
      records.replaceChildren();
      if (text) say(whyNot(403));
      return;
    }
    wait(true);
    timer = window.setTimeout(function () {
      window.htmx.trigger(input, "meho:palette-search");
    }, DELAY_MS);
  }

  function open() {
    if (dialog.open) return;
    dialog.showModal();
    input.focus();
    onText();
  }

  input.addEventListener("input", onText);

  input.addEventListener("htmx:beforeSend", function (event) {
    request = event.detail.xhr;
  });

  dialog.addEventListener("htmx:beforeSwap", function (event) {
    if (event.detail.xhr !== request) event.detail.shouldSwap = false;
  });

  input.addEventListener("htmx:afterRequest", function (event) {
    if (!request || event.detail.xhr !== request) return;
    var openNow = openWhenFound;
    openWhenFound = false;
    request = null;
    wait(false);
    if (!event.detail.successful) {
      records.replaceChildren();
      pagesOnly = event.detail.xhr.status === 403;
      say(whyNot(event.detail.xhr.status));
      openNow = false;
    }
    finish(input.value.trim());
    if (openNow && picked) picked.click();
  });

  input.addEventListener("keydown", function (event) {
    if (event.isComposing) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      move(event.key === "ArrowDown" ? 1 : -1);
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (picked) picked.click();
      else openWhenFound = waiting;
    }
  });

  // The page the browser goes back to has no open palette on it.
  list.addEventListener("click", function (event) {
    if (event.target.closest(OPTION) && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      dialog.close();
    }
  });

  dialog.addEventListener("close", function () {
    forgetRequest();
    wait(false);
    input.value = "";
    records.replaceChildren();
  });

  // An editor on the page that uses the keys itself keeps them.
  document.addEventListener("keydown", function (event) {
    if (event.defaultPrevented || event.altKey || event.shiftKey) return;
    if (event.ctrlKey === event.metaKey || String(event.key).toLowerCase() !== "k") return;
    event.preventDefault(); // the browser's own search field
    if (event.repeat) return;
    if (dialog.open) dialog.close();
    else open();
  });

  document.addEventListener("click", function (event) {
    if (event.target instanceof Element && event.target.closest("[data-palette-open]")) open();
  });

  if (/Mac|iPhone|iPad/.test(navigator.platform)) {
    document.querySelectorAll("[data-palette-keys]").forEach(function (keys) {
      keys.textContent = "⌘K";
    });
  }
})();
