# `ui/` — conventions for developers and coding agents

> The rules for working on the operator console. Short on purpose:
> [`ui.md`](./ui.md) is the reference for how the chassis works, this is
> the list of things not to get wrong. Read this first; reach for `ui.md`
> when you need the mechanism.

The console is the server-rendered surface under
`backend/src/meho_backplane/ui/` — Jinja templates, HTMX and Alpine,
styled with Tailwind 4 and DaisyUI 5. **Pages are built on the server.
There is no single-page app here and we are not adding one** — if you
find a decision record that still says otherwise, it is out of date.

## Four rules

**1. Use the shared pieces; do not write new raw markup.** A button, a
badge, an alert or a dialog should come from a template macro. If you are
typing `class="btn btn-sm btn-ghost"` from memory, look for the macro
first.

`_icons.html` is the example that worked: **61 templates import its
`icon()` macro, and the only `<svg>` anywhere in the template tree is the
one inside that macro.** No template hand-rolls an icon.
The rest of the set is being assembled in a shared UI package that the
three MEHO web interfaces will install. Until a piece exists there, copy
the closest existing template
rather than inventing a new shape — and prefer extending a macro over
adding a seventh spelling of the same thing.

**The console's own pieces are in `_ui_kit.html`.** They hold the layout
and data rules, so a page that uses them keeps those rules without extra
work:

| Macro | Use it for |
|---|---|
| `timestamp(at, relative=false)` | Any time: `2026-12-22 14:45 UTC`, or `3 min ago`, with the seconds in the hint. Takes a `datetime` or ISO text, with or without a zone. |
| `value(content)` | Any stored value: `—` for none, `true` / `false`, a list as JSON. |
| `copy_id(id, name="request id")` | An id, SHA or digest: 12 characters and a button that copies all of it. `keep=none, wrap=true` shows all of it, on more lines. Never a secret. |
| `notice(message, tone, title)` | A message in the page, readable in both themes. |
| `empty_state(title, body, action)` | A list without rows. |
| `facts([(name, value), …])` | Names and values of one thing. |
| `drawer(id, title, actions)` | A side drawer that scrolls inside and is never taller than the window. |
| `page_header(title, intro, badge)` | The title and the actions of a page. |

```html
{% from "_ui_kit.html" import copy_id, timestamp %}
<td>{{ copy_id(row.request_id, name="request id") }}</td>
<td>{{ timestamp(row.created_at, class="whitespace-nowrap") }}</td>
```

In a narrow box a time breaks between the day and the time of day. In a
table cell give it `class="whitespace-nowrap"`, so it stays on one line.

The risk level of an operation is `safety_badge(level, size)` from
`operations/_safety_badge.html`. Only `safe` is quiet; a level MEHO does not
know is red.

Buttons, badges, dialogs and pagers come from meho-ui's
`_components.html`; the kit does not repeat them. Without a macro, use the
filters of `ui/formatters.py`: `format_utc`, `format_ago`, `short_id`,
`display_value`. A value that should be a time and is not one reads
"unknown". For a long name without spaces use `wrap-anywhere`, not
`break-words`: with `break-words` a grid or flex box still grows to the
whole length of the name and pushes the page wide.

`tests/browser/ui_kit_page.html` shows every macro with difficult values.
Add a new macro there: `tests/browser/ui_kit_browser.py` then checks it in
both themes.

Measured on `main`, 2026-11-02: `btn` appears 1219 times across 156
templates in 15 variants, `badge` 900 times in 15 variants. Four of those
variants (`btn-accent`, `btn-secondary`, `btn-active`, `btn-circle`)
appear once or twice each. That is what drift looks like.

**2. No JavaScript inside a template.** No `onclick="..."`, no `<script>`
block carrying logic. Put it in a file under `static/src/app/` and load
it.

This is not style. The console is moving to a Content Security Policy
that blocks scripts written inline, and anything written that way will
stop working when it lands.

**3. evoila colours only.** Do not introduce a colour by writing a hex
value into a template. Use the theme. If the colour you need does not
exist, that is a decision for the team, not something to route around in
one page.

**4. The two evoila themes, light and dark, from meho-ui, and a switch.**
Every page is rendered with `data-theme="evoila-system"`: `base.html`
sets it through the shared page frame's `theme` block, and the pages with
their own `<html>` tag (session ended, the two tenant pages, the broadcast
wall, the web error page and the offline page) set it too. That theme
follows the computer's light or dark setting with CSS alone (an
`@media (prefers-color-scheme: dark)` rule in meho-ui).

A person can pick Light, Dark or Same as my computer in the top bar's
user menu (`top_bar(..., theme_switch=True)` in `base.html`). meho-ui's
`meho-theme.js` saves the choice in the browser and sets
`data-theme="evoila"` or `"evoila-dark"` on `<html>` before the page
draws. The console serves it from the installed package at
`/ui/static/shell/js/` and loads it as the first line of
`_head_assets.html`, ahead of every stylesheet, and the offline page loads
it itself.

- Define no theme here. The DaisyUI colours come from meho-ui.
- Do not defer the theme script and do not move it below a stylesheet: a
  person who picked Dark would see a white flash on every page load. A
  new standalone page includes `_head_assets.html` and so gets it.
  `tests/test_ui_brand_theme.py` checks both.
- Never render `evoila` or `evoila-dark` from the server. The rendered
  theme is always `evoila-system`; only the script applies a person's
  choice.
- Anything a script draws takes its colours from CSS variables, as the
  lines of the topology map do. Then a change of the theme needs no
  script. A canvas cannot do that: it must redraw when the computer's
  setting changes, and when `data-theme` changes on `<html>`.
- A CodeMirror editor takes the console's look from
  `static/src/app/editor-theme.js`: load it after the CodeMirror bundle,
  add `window.mehoEditorTheme(CM).extensions` to the editor and call
  `.follow(view)`. Without it CodeMirror keeps its light caret, gutter,
  selection and search panel on a dark page, and its Markdown colours
  fall to 1.2–2.5:1 there. `tests/test_ui_editor_theme_js.py` checks
  that every page with the bundle does this.
- Never write a colour that works in only one of the two themes. Use the
  theme variables (`bg-base-100`, `text-base-content`, …), which have both.
- Code blocks get their highlighting colours from `ui/code_theme.py`, a
  light and a dark set. Do not embed a pygments style of your own.
- Check text and lines in both themes before a change goes in.
- **Muted text is a solid colour, never faded.** Use `text-muted`
  (descriptions, nav, table cells) or `text-subtle` (metadata, hashes,
  labels), not `opacity-*` or `text-base-content/<n>`: faded text falls
  below 4.5:1 on the light theme. Leave icons as they are. Inside a solid
  alert, badge, button or `bg-<colour>` fill both classes inherit that
  surface's own text colour. `tests/test_ui_text_contrast.py` enforces
  this.

The same view in both themes, from #6823: highlighted code in a knowledge
and a memory entry, and the text of a solid error and warning alert.

| Light | Dark |
|---|---|
| ![Code blocks and alerts, light theme](ui-screenshots/code-light.png) | ![Code blocks and alerts, dark theme](ui-screenshots/code-dark.png) |

## Two things that cost an afternoon

### The dev server can serve new templates against old Python

**If you started it without `--reload`.** The documented commands in
`dev/devserver.py` and [`ui.md`](./ui.md) do pass it, and with it this
does not happen — but reload thrashes when new files appear under
`dev/`, so it does get turned off.

Without it: Jinja re-reads a template from disk on every render, while
Python modules are imported once, at startup. Switch branches while the
server is running and you get the new templates against the old Python.

What it looks like: a 500 naming a variable the template expects, on a
branch that reads correctly — because the branch *is* correct. Restart
the server. **A 500 naming a template variable right after a branch
change is almost always a stale process, not broken code.**

A second, related failure: the dev database (`backend/dev/meho-dev.db`)
drifting behind `main`. The symptom is an `OperationalError` naming a
column that exists in the models and not in the database.
`backend/dev/run.sh` migrates the database on every start, so restart it
after you pull; see
[Run the web console](../../backend/README.md#after-you-pull-or-switch-branches).
If you start the server by hand instead, run `uv run alembic upgrade head`
in `backend/` first.

### Six DaisyUI classes compile to nothing

DaisyUI 5 removed these. They produce **zero CSS rules** — verified
against the built `static/dist/tailwind.css`, where each yields no rule
at all while a live class such as `btn-ghost` yields four:

| Class | Uses on `main` (2026-11-02) |
|---|---|
| `input-bordered` | 138 across 56 templates |
| `form-control` | 96 across 39 |
| `label-text` | 98 across 39 |
| `select-bordered` | 47 across 32 |
| `textarea-bordered` | 34 across 28 |
| `label-text-alt` | 14 across 4 |
| **Total** | **427 across 65 distinct templates** |

Count `label-text` and `label-text-alt` separately — a naive
`grep label-text` matches both and overstates the first by the second.

They spread by copying an existing template, which is why they are listed
here rather than left to be discovered.

The three `-bordered` classes are straight deletions — DaisyUI 5 draws
those borders by default. For the other three, the shape settled by the
earlier migration rounds is:

```html
<label class="flex flex-col gap-1">
  <span class="text-sm font-medium">Name</span>
  <input name="name" class="input input-sm w-full" />
  <span class="text-xs opacity-60">Help text.</span>
  <span class="text-xs text-error">Error text.</span>
</label>
```

Two details that are easy to get wrong:

- Put `w-full` on the control. Every form migrated so far does — see
  `agents/_agent_form_fields.html`, `agents/grants/_grant_form_fields.html`
  and `connectors/_target_form_fields.html` — and a field without it does
  not fill its column.
- A checkbox row stays inline. `.label` is **still live** in v5 — it sets
  `display:inline-flex` and puts the box beside its text — so do not wrap
  one in the column layout above.

One trap for whoever clears the remainder:
`tests/test_ui_corpus_collections_table.py:619-620` asserts the dead
classes are *present*. That test changes in the same pull request, or CI
fails.

## Layout, data hygiene and the visual feedback loop

DOM assertions alone (`expect(locator).to_contain_text(...)`) cannot catch
clipped buttons, text overflowing a card border, an unbounded drawer
pushing the page down, a raw microsecond timestamp, or a dense map
crushed into unreadable tiles. Every console page must hold these six
layout and data rules:

1. **No clipped controls or container overflow.** Every table action
   column, drawer row, card and modal must fit cleanly at both laptop
   (`1280×800`) and desktop (`1440×900`) viewports. Put `min-w-0` and
   `truncate` (or `break-words`, with the full value in `title`) on
   dynamic strings such as paths, edge names, UUIDs and SHAs. Never put
   `min-w-max` on a wide table beside a fixed sidebar.
2. **Bounded drawers and clean headers.** Side drawers must never
   stretch the page into empty whitespace. Cap height and scroll
   internally (`lg:sticky lg:top-4 lg:max-h-[calc(100vh-8rem)]
   lg:overflow-y-auto`), keep the drawer title on its own line above
   action buttons, and do not reserve an empty sidebar column before a
   row is selected.
3. **Avoid DaisyUI flex-column text splits.** `.card-body` uses
   `display: flex; flex-direction: column;`. Wrap any inline prose that
   mixes text with `<strong>`, `<a>` or `<code>` inside a `<p>` so one
   sentence does not break into stacked lines.
4. **Formatted values everywhere.** Never render raw microsecond ISO
   timestamps (`2026-12-22T14:45:26.844448+00:00`), raw Python
   `None`/`True`/`False` literals in table cells, or raw 40-character
   commit SHAs without truncation. Pass database times through `as_utc`
   and print `YYYY-MM-DD HH:MM UTC` inside `<time datetime title>`, use
   `—` for empty cells, lowercase `true`/`false` for booleans, and
   12-character prefixes with a full `title` for SHAs.
5. **Readable dark-mode alerts and collapsed repeats.** Use `alert-soft`
   with a subtle border (`alert alert-soft alert-error border
   border-error/40`) instead of a solid red block in dark mode.
   Deduplicate repeated warnings and collapse lists longer than two
   items cleanly.
6. **Keep dense views legible.** In graph and map surfaces, separate
   unmapped or empty items from mapped, connected entities by default so
   empty inventory does not force the layout into unreadable zoom.

### Mandatory Render → Screenshot → Critique → Iterate loop

Every pull request that changes `backend/src/meho_backplane/ui/` must:

1. Run `./scripts/ui-visual-check.sh` against realistic dense data (not
   2-row toy fixtures) at `1280×800` and `1440×900` in **both light and
   dark themes**, covering default, drawer-open and modal-open states.
2. Inspect every rendered PNG screenshot written to `.ui-snapshots/`
   (both human authors and vision-capable coding/reviewing agents).
3. Iterate until there is zero clipping, zero border overflow, clean
   alignment and hierarchy, readable contrast, and zero raw data leaks.
4. Add or update realistic stress fixtures in
   `backend/tests/browser/visual_hygiene_browser.py` whenever adding a
   new page, drawer, table or modal.

Reviewers must verify rendered screenshots (not just green unit tests)
before approving any UI pull request.

## Search fields: nobody copies an id

A field for a target, an operation, a connector, an agent or an agent principal
lets the person search for the record. Turn it on for a text field:

```html
{% from "_picker.html" import picker %}

<input type="text" name="target" class="input input-sm w-full" {{ picker("targets") }} />
<input type="text" name="target_scope" class="input input-sm w-full"
       {{ picker("targets", writes="id") }} />
<input type="text" name="op_id" class="input input-sm w-full"
       {{ picker("operations", connector_field="connector_id") }} />
```

| Kind | Offers | The form sends |
|---|---|---|
| `targets` | targets that are not deleted | the name, or with `writes="id"` the id |
| `operations` | operations that a call can find now, with `connector_field` those of one connector | the operation id |
| `connectors` | connectors with such an operation | the connector id |
| `agents` | agent definitions, also those that are off | the name, or with `writes="id"` the id |
| `principals` | agent principals that are not revoked | the client id, `agent:<name>` |
| `people` | the people in the role groups of the tenant, read from Keycloak; only for an Admin who is a person | the name, or with `writes="id"` the login id |
| `sensors` | the sensors of the tenant | the name, or with `writes="id"` the id |
| `dashboards` | the check dashboards of the tenant | the name, or with `writes="id"` the id |
| `timezones` | the time zones that the server knows, with the offset of now | the name, for example `Europe/Vienna` |

- **The server still decides.** The field stays a text field: a pattern, `*` or a
  pasted id is sent as typed. Check it on the server as before.
- **With `writes="id"`** the person sees the name, and below it the id that goes out.
  Any change of the text drops the picked id.
- **Who sees what.** `GET /ui/pickers/{kind}` (`ui/routes/pickers.py`) needs the
  `operator` role and reads the tenant of the session only. A service login gets the
  targets of its read scope only. An option has an id, a name and one line of detail:
  never add a host, a secret path or a prompt.
- **At most 50 options.** With more, `complete` is `false` and the list says so.
- **When the database cannot answer** the route says 503 and the list says that it
  could not be read. It never shows an empty list instead.
- `data-picker-off="true"` on the field stops the search, for example while a form
  asks for a service login, which MEHO has no list of.

## Before opening a pull request

- Run `./scripts/ui-visual-check.sh` and inspect the dark and light
  screenshots at `1280×800` and `1440×900`; attach before/after
  screenshots for any visible change.
- A pull request that only moves code must not change how a page looks.
  One that does change the look says so in its title.
- A bug fix ships with a test that fails before and passes after.
- A time read from the database goes through `as_utc` from
  `meho_backplane.db.timestamps` before date arithmetic or a printed
  "UTC". SQLite returns it without a time zone. Do not write another
  helper, and do not import one from another page's module.
- Accessibility is not a follow-up: real `<button>` and `<a>`, a label on
  every field, a title on every dialog, visible focus, and keyboard
  access to everything the mouse can reach.

## Where the rest lives

| | |
|---|---|
| [`ui.md`](./ui.md) | How the chassis works — module layout, build pipeline, session storage, login flow, CSRF |
| [`ui-agent-run-console.md`](./ui-agent-run-console.md) | The agent-run surface |
| [`ui-keycloak-console.md`](./ui-keycloak-console.md) | The Keycloak surface |
