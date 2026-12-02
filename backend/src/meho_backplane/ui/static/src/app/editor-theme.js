// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group
//
// The console's look for its CodeMirror 6 editors: the knowledge editor
// (templates/kb/index.html) and the runbook step editor
// (templates/runbooks/editor.html).
//
// CodeMirror has two sets of colours for its own parts -- the caret, the
// line-number gutter, the selection, the active line, the search panel and
// the tooltips -- and uses the light set unless it is told that the page
// is dark (EditorView.darkTheme). Left at that default, an editor on a
// dark page has a black caret, a light gutter, and a light selection
// behind light text.
//
// Usage, in the script that builds an editor:
//
//   var look = window.mehoEditorTheme ? window.mehoEditorTheme(CM) : null;
//   var view = new CM.EditorView({
//     state: CM.EditorState.create({
//       extensions: [...].concat(look ? look.extensions : []),
//     }),
//     parent: holder,
//   });
//   if (look) look.follow(view);
//
// * `extensions` tells CodeMirror whether the page is dark, gives the
//   caret, gutter, active line and selection the console's theme colours,
//   and on a dark page keeps the Markdown syntax readable (see darkSyntax).
//   Those are CSS variables, so they change with the theme by themselves.
//   Whether the page is dark is read from the page's own `color-scheme`:
//   meho-ui sets it to dark for the Dark theme, and for Same as my
//   computer on a dark computer. No theme name is spelled here.
// * `follow(view)` keeps that answer current while the page is open: when
//   the person uses the theme switch in the top bar (data-theme on <html>
//   changes), or when the computer's setting changes.
//
// The script keeps no list of editors. On a theme change it finds the
// editors that are on the page (`.cm-editor`, EditorView.findFromDOM), and
// what it knows about each one sits in a WeakMap keyed by the view. An
// editor that leaves the page -- a removed runbook step, a swapped-out
// dialog -- is not held here, whether or not the theme ever changes.
//
// One plain file, no build. Loaded with `defer` after the vendored bundle.
(function () {
  "use strict";

  // What each followed editor needs for a theme change: {slot, CM, dark}.
  // Weak: an entry never keeps its editor alive.
  var followed = new WeakMap();

  // The CodeMirror bundle, from the first editor: findFromDOM lives on it.
  var cmLibrary = null;

  function pageIsDark() {
    try {
      return window.getComputedStyle(document.documentElement).colorScheme === "dark";
    } catch (e) {
      return false;
    }
  }

  // The console's colours for CodeMirror's own parts. A selector without
  // "&" is scoped to the editor by CodeMirror, and a theme takes precedence
  // over CodeMirror's base theme. The focused-selection selector repeats
  // the base theme's, which is the most specific one it has.
  function consoleTheme(CM) {
    return CM.EditorView.theme({
      ".cm-content": { caretColor: "var(--color-base-content)" },
      ".cm-cursor": { borderLeftColor: "var(--color-base-content)" },
      ".cm-dropCursor": { borderLeftColor: "var(--color-base-content)" },
      ".cm-gutters": {
        backgroundColor: "var(--color-base-200)",
        color: "var(--meho-text-subtle)",
        borderRight: "1px solid color-mix(in oklch, var(--color-base-content) 14%, transparent)",
      },
      ".cm-activeLineGutter": {
        backgroundColor: "color-mix(in oklch, var(--color-primary) 16%, transparent)",
      },
      ".cm-activeLine": {
        backgroundColor: "color-mix(in oklch, var(--color-base-content) 6%, transparent)",
      },
      ".cm-selectionBackground": {
        background: "color-mix(in oklch, var(--color-primary) 30%, transparent)",
      },
      "&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground": {
        background: "color-mix(in oklch, var(--color-primary) 38%, transparent)",
      },
    });
  }

  // Markdown syntax colours on a dark page. basicSetup highlights with
  // CodeMirror's default style, whose colours are made for a light page:
  // on the dark editor the Markdown marks (#, [, *, `) reach 1.7:1, URLs,
  // rules and link labels 1.2:1, link titles 2.2:1 and HTML comments
  // 2.5:1. The bundle has no way in to swap that style, so on a dark page
  // the highlighted text takes the editor's own text colour (10:1). The
  // structure stays visible: headings bold and underlined, links
  // underlined, emphasis in italics. On a light page the default colours
  // pass (6.6:1 and up) and stay.
  //
  // The highlight spans carry only CodeMirror's generated class names.
  // The spans of its named features (cm-specialChar, cm-searchMatch and
  // the like) keep their own colours.
  function darkSyntax(CM) {
    return CM.EditorView.theme({
      '.cm-line span:not([class*="cm-"])': { color: "inherit" },
    });
  }

  // What the slot holds: whether the page is dark, and on a dark page the
  // readable syntax colours.
  function darkParts(CM, dark) {
    var parts = [CM.EditorView.darkTheme.of(dark)];
    if (dark) {
      parts.push(darkSyntax(CM));
    }
    return parts;
  }

  // The editors on the page now. Only an editor that is on the page can
  // be found, so a removed one is never touched.
  function editorsOnPage() {
    var found = [];
    var nodes = document.querySelectorAll(".cm-editor");
    for (var i = 0; i < nodes.length; i++) {
      var view = cmLibrary && cmLibrary.EditorView.findFromDOM(nodes[i]);
      var f = view && followed.get(view);
      if (f) {
        found.push({ view: view, f: f });
      }
    }
    return found;
  }

  function refresh() {
    var dark = pageIsDark();
    editorsOnPage().forEach(function (e) {
      if (e.f.dark !== dark) {
        e.f.dark = dark;
        e.view.dispatch({ effects: e.f.slot.reconfigure(darkParts(e.f.CM, dark)) });
      }
    });
  }

  window.mehoEditorTheme = function (CM) {
    var slot = new CM.Compartment();
    var dark = pageIsDark();
    cmLibrary = cmLibrary || CM;
    return {
      extensions: [consoleTheme(CM), slot.of(darkParts(CM, dark))],
      follow: function (view) {
        followed.set(view, { slot: slot, CM: CM, dark: dark });
        return view;
      },
    };
  };

  // The theme switch sets data-theme on <html>; the computer's setting
  // changes the media query. Either can change color-scheme.
  if (window.MutationObserver) {
    new window.MutationObserver(refresh).observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
  }
  if (window.matchMedia) {
    var query = window.matchMedia("(prefers-color-scheme: dark)");
    if (query.addEventListener) {
      query.addEventListener("change", refresh);
    }
  }
})();
