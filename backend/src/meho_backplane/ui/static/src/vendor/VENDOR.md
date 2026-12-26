# Vendored UI dependencies — pinned SHA256 manifest

This directory contains the **vendored** JavaScript and CSS-plugin
dependencies the MEHO Operator Console (Initiative #337, Task #863)
serves verbatim from `/ui/static/src/vendor/*`.

Per [locked-decisions.md #9 + #10](../../../../../../../docs/decisions/locked-decisions.md):
the UI ships with **zero `node_modules`**, **no `npm` in CI**, and **no
runtime CDN fetches**. Every browser-bound asset is committed to this
repo and its content is pinned by SHA256 below. The image build
([`backend/Dockerfile`](../../../../../Dockerfile)) and
`backend/tests/test_vendored_ui_files.py` stop when a file and its row do
not match, or when a file has no row. `License` is the SPDX name of the
licence we use the file under.

Tailwind 4 is **not** in this directory because Tailwind 4 itself is a
build-time-only dependency (the standalone CLI binary, pinned by
SHA256 in [`backend/Dockerfile`](../../../../../Dockerfile), produces
`static/dist/tailwind.css` at image build). Only DaisyUI 5 ships as a
loaded plugin (`@plugin "./vendor/daisyui.js"` in
[`../styles.css`](../styles.css)).

## Pinned assets

| File | Library | Version | License | SHA256 | Source |
| ---- | ------- | ------- | ------- | ------ | ------ |
| `htmx.min.js` | HTMX | 2.0.9 | 0BSD | `57d9191515339922bd1356d7b2d80b1ee3b29f1b3a2c65a078bb8b2e8fd9ae5f` | https://github.com/bigskysoftware/htmx/releases/download/v2.0.9/htmx.min.js |
| `sse.min.js` | htmx-ext-sse | 2.2.4 | 0BSD | `98a46496de0c3605fbffdce9167ba427bdd9553184f83f149c261891a92c0136` | https://cdn.jsdelivr.net/npm/htmx-ext-sse@2.2.4/dist/sse.min.js |
| `alpine.min.js` | Alpine.js | 3.15.12 | MIT | `57b37d7cae9a27d965fdae4adcc844245dfdc407e655aee85dcfff3a08036a3f` | https://cdn.jsdelivr.net/npm/alpinejs@3.15.12/dist/cdn.min.js |
| `cytoscape.min.js` | Cytoscape.js | 3.33.4 | MIT | `bcd83f0e31eb175026a811db6dc1f24b4326000edffa402a10d0748c5be557b4` | https://cdn.jsdelivr.net/npm/cytoscape@3.33.4/dist/cytoscape.min.js |
| `layout-base.js` | layout-base | 2.0.1 | MIT | `f5c66be21c9cca16c4f25a576bffbd16ed1a48181c1c2dcbb8d905ec822e76b5` | https://cdn.jsdelivr.net/npm/layout-base@2.0.1/layout-base.js |
| `cose-base.js` | cose-base | 2.2.0 | MIT | `7cae9509bd36235a63a85e71c8d9fa2cd0bc1d0c1ecc5b5a737976f39d040ddf` | https://cdn.jsdelivr.net/npm/cose-base@2.2.0/cose-base.js |
| `cytoscape-cose-bilkent.js` | cytoscape-cose-bilkent | 4.1.0 | MIT | `9297c5b4245efd314941c622cb045fb96ffbfde3268985463745311699cae0b2` | https://cdn.jsdelivr.net/npm/cytoscape-cose-bilkent@4.1.0/cytoscape-cose-bilkent.js |
| `cytoscape-dagre.js` | cytoscape-dagre | 3.0.0 | MIT | `1b060e1ffec6355e208d5ec4d49aa573000e8069eafbe01b1719a3bd630da290` | https://cdn.jsdelivr.net/npm/cytoscape-dagre@3.0.0/cytoscape-dagre.js |
| `daisyui.js` | DaisyUI | 5.5.20 | MIT | `a92e663a1f150d6db47920967b0485ee34f87bfe74d0a80045c3a3a73afbc657` | https://github.com/saadeghi/daisyui/releases/download/v5.5.20/daisyui.js |
| `codemirror-bundle.min.js` | CodeMirror 6 (IIFE bundle) | codemirror@6.0.1 + @codemirror/lang-markdown@6.3.2 | MIT | `a411a47cb814ef5b4c22156820a13fce6e6025f8c9afbd235cc334c55679866a` | built locally with esbuild from npm packages (see below) |
| `elk-worker.min.js` | elkjs (layout worker) | 0.12.2 | EPL-2.0 | `55f968a18b36e2cd07cccc76f8b25b255a895c481265e4d4d16d96383852d95e` | built locally with esbuild 0.28.2 from the npm package (see below) |
| `elk-worker.LICENSE.txt` | elkjs (licence text) | 0.12.2 | EPL-2.0 | `637e81f4a1b6b4079535c499fca05e238cf7605c1ff5b76d60d7da7ce96700c9` | `LICENSE.md` of the npm package, unchanged: https://registry.npmjs.org/elkjs/-/elkjs-0.12.2.tgz |

## Why these sources

HTMX and DaisyUI publish browser-ready minified bundles as **GitHub
release assets** — preferred per the Initiative #337 work-item 1 brief
("GitHub release tarballs"). Alpine.js, Cytoscape.js, and the
`htmx-ext-sse` extension do not publish minified bundles as GitHub
release assets (their GitHub releases ship source tarballs only); their
canonical `dist/*.min.js` artifacts are published to npm and mirrored
byte-for-byte through jsDelivr at the pinned `@<version>` path. The
`htmx-ext-sse` byte sequence was cross-checked identical between
jsDelivr and unpkg before pinning. The SHA256 below covers the same
byte sequence either way — vendoring + pinning is the actual security
boundary, not the URL scheme.

## CodeMirror 6 bundle (Task #872)

CodeMirror 6 is a modular ES-module library with no official
single-file browser bundle. To comply with the no-`npm`-in-CI, no-CDN
policy, `codemirror-bundle.min.js` is produced once by a local esbuild
invocation and committed as a vendored artifact:

```bash
# Reproduce the bundle (developer machine only — not in CI)
BUILD=$(mktemp -d)
cd "$BUILD"
cat > package.json <<'EOF'
{"name":"cm6-build","version":"1.0.0","private":true}
EOF
npm install --save-exact \
  codemirror@6.0.1 \
  @codemirror/lang-markdown@6.3.2 \
  esbuild
cat > entry.js <<'EOF'
import { EditorView, lineNumbers, highlightActiveLine, keymap, drawSelection } from "@codemirror/view";
import { EditorState, Compartment } from "@codemirror/state";
import { history, defaultKeymap, historyKeymap, indentWithTab } from "@codemirror/commands";
import { markdown } from "@codemirror/lang-markdown";
import { basicSetup, minimalSetup } from "codemirror";
export { EditorView, EditorState, Compartment, markdown, basicSetup, minimalSetup, defaultKeymap, historyKeymap, indentWithTab, keymap, history, drawSelection, lineNumbers, highlightActiveLine };
EOF
./node_modules/.bin/esbuild entry.js \
  --bundle --format=iife --global-name=CM --minify \
  --outfile=codemirror-bundle.min.js
sha256sum codemirror-bundle.min.js
cp codemirror-bundle.min.js \
  <repo>/backend/src/meho_backplane/ui/static/src/vendor/
```

The resulting IIFE exposes the `CM` global with: `CM.EditorView`,
`CM.EditorState`, `CM.basicSetup`, `CM.markdown`, `CM.keymap`,
`CM.defaultKeymap`, `CM.historyKeymap`, `CM.indentWithTab`.

The SHA256 above (`a411a47c…`) was computed against the committed
LF-ending blob (same convention as the other entries in this table).

## elkjs layout worker (EPL-2.0)

`elk-worker.min.js` works out where the nodes and links of the topology map
go. It runs in a Web Worker, so the page does not freeze. The estate
overview (`app/topology-estate.js`) uses it
([decision](../../../../../../../docs/decisions/2026-12-22-topology-canvas-island.md)).
Only the worker is here. We do not ship `elk-api.js`, React or React Flow.

**Build it again.** On a developer machine with `node` and `npm`, not in CI:

```bash
cd backend
uv run python -m scripts.build_elk_worker --check   # is the committed file the same?
uv run python -m scripts.build_elk_worker           # write the file
```

[`build_elk_worker.py`](../../../../../../scripts/build_elk_worker.py) pins
elkjs by version and by the SHA256 of its npm package. `package-lock.json` in
`backend/scripts/elk_worker/` pins esbuild. The script takes the package's
`lib/elk-worker.min.js`, makes it smaller with esbuild and puts the licence
notice on top. It changes nothing else.

**Licence notice.** elkjs is Copyright (c) Kiel University and others. Its
package says `EPL-2.0 OR GPL-3.0-or-later`; we use it under
[EPL-2.0](https://www.eclipse.org/legal/epl-2.0/) and not under the GPL. The
full text is in [`elk-worker.LICENSE.txt`](elk-worker.LICENSE.txt). MEHO's own
licence (Apache-2.0) does not cover this file and adds no terms to it. As
EPL-2.0 says, it comes without any warranty, and its authors are not liable
for damages.

**Source code**, available under EPL-2.0:

- elkjs: https://github.com/kieler/elkjs/tree/0.12.2
  (commit `4ef2a1def157aab8a5ba6ae0807f888c982f8f7d`)
- ELK, the Java code the worker is compiled from:
  https://github.com/eclipse-elk/elk/tree/v0.12.2
  (commit `cd287dc28adc79628ebaaee93d4e47b9e54f4622`)

**A new version** needs a matching tag in both repositories. Change the
version and the package hash in the script, run it, then update the two rows
above, the links here, `NOTICE` and
`deploy/linux-server/packaging/image-sources.txt`.

## Cytoscape layout plugins (Task #881)

The graph view (`/ui/topology?view=graph`) needs two non-built-in
layouts: `cose-bilkent` (default, organic) and `dagre` (DAG-tidy).
Cytoscape.js extensions are UMD bundles that register themselves via
`cytoscape.use(extensionFn)` at load. Browser globals chain as:

* `cytoscape-cose-bilkent@4.1.0` factory requires `coseBase` global.
* `cose-base@2.2.0` factory requires `layoutBase` global.
* `layout-base@2.0.1` is self-contained.
* `cytoscape-dagre@3.0.0` bundles dagre internally (the 2.x line
  required a separate `dagre` vendored file; 3.0.0 inlines it).

Load order in `topology/graph.html`'s `{% block scripts %}` is
load-bearing — `layout-base.js` → `cose-base.js` →
`cytoscape-cose-bilkent.js` → `cytoscape-dagre.js` → app init. The
`defer` attribute preserves document order while letting the browser
fetch in parallel; the registration runs inside the app init script
once all four globals are present.

`sse.min.js` is the SSE extension HTMX 2 split out of core (HTMX 1
bundled it; HTMX 2 ships it as a separate `hx-ext="sse"` plugin). It is
co-required by the dashboard recent-activity snippet (G10.0) and the
broadcast live feed (G10.1) — without it both `sse-connect` wrappers are
inert. The `2.2.x` line targets HTMX `2.0.x`.

## Verification

To re-verify any pinned file against this manifest:

```bash
cd backend/src/meho_backplane/ui/static/src/vendor/
sed -nE 's/^\| `([^`]+)` \|.*\| `([0-9a-f]{64})` \|.*/\2  \1/p' VENDOR.md \
  | sha256sum -c --strict
```

**Line endings.** SHA256 values above are computed against the **committed
git-blob bytes** (LF endings), which is what a fresh CI checkout on Linux
sees and what the supply-chain audit trail tracks. The upstream npm
tarball for `layout-base@2.0.1` ships CRLF endings, so on a developer's
machine with `core.autocrlf=input` the working-tree checkout may have
CRLFs restored; in that case the local `sha256sum -c` would diff against
the recorded value despite the committed blob being correct. To re-verify
against the committed bytes specifically:

```bash
git cat-file -p HEAD:backend/src/meho_backplane/ui/static/src/vendor/layout-base.js \
  | sha256sum
```

CI verifies committed blobs (which is the boundary that matters); the
working-tree recipe above is the human-friendly path that works as-is
for the other three layout files (they ship LF-only upstream).

## Refresh procedure

When a vendored library needs a version bump (security fix, feature
the UI now depends on), file a dedicated PR titled
`chore(ui): bump <library> to <version>` containing:

1. The new minified file replacing the current one in this directory.
2. The updated row in the table above (version, license, SHA256, source URL).
3. The smoke-test note in the PR body confirming
   `python -m pytest backend/tests/test_ui_templates.py` still passes.

Never bump a vendored library in a feature PR — the supply-chain
audit trail wants every input movement on its own commit, mirroring
the `chore(backend): bump python:3.12-slim base digest to <new>`
discipline `backend/Dockerfile` already follows.

## Embedded icon artwork (not a vendored file)

The console's inline-SVG icon macro
([`../../../templates/_icons.html`](../../../templates/_icons.html))
embeds path data copied from **Lucide** (https://lucide.dev),
ISC License, Copyright (c) Lucide Contributors (fork of Feather Icons,
MIT). The artwork lives as string constants inside the Jinja template —
there is no served vendor *file*, so no SHA256 row in the table above;
this section is the license record. Refreshing or adding icons follows
the normal template-change path (the ISC notice in the macro header
travels with the artwork).

Webfonts have their own manifest: see
[`../fonts/FONTS.md`](../fonts/FONTS.md).
