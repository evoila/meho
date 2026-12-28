# The topology map uses plain HTML, SVG and elkjs, inside one page only (decision)

**Status:** Accepted, with the change of 2026-12-24 below.
**Date:** 2026-12-22, changed 2026-12-24
**Changes:** decisions [#9 and #10](locked-decisions.md#9-frontend-stack--htmx-2--jinja2--tailwind-4--daisyui-5--alpinejs--cytoscapejs-island-for-topology) in the locked register. Decision #11 (sign-in) does not change.

## Change of 2026-12-24: no React

After the [benchmark](../codebase/topology-canvas-benchmark.md#go-or-no-go) the project owner decided:

- **Go:** plain HTML and SVG draw the map. elkjs works out the layout in a Web Worker that MEHO serves.
- **No-Go:** React Flow (XYFlow) and React. None of their files comes into this repository.
- **EPL-2.0 is accepted for elkjs**, with its licence text and source links in the vendor folder.

Why: plain is faster and smaller, and it needs no second user interface library. The price: moving, zooming and touch are our own code.

**Done on 2026-12-27.** The new map is at `/ui/topology/estate`. Cytoscape.js, its layout files and the old map at `/ui/topology?view=graph` are gone. That address now leads to the new map ([details](../codebase/ui.md#old-graph-addresses-uitopologyviewgraph)).

**This section wins over the text below it.** The rest is the record as first written, with React Flow. Read it like this:

| Below | Now |
| ----- | --- |
| React, React DOM, XYFlow, their style sheet and licence texts | Gone. Our own script draws the map, with no library. |
| "How the map bundle is built" | Only the elkjs worker is built, with `backend/scripts/build_elk_worker.py`. Our own script needs no build step. |
| elkjs ships as two unchanged files | One file, `elk-worker.min.js`. The page talks to the worker itself, so it does not need `elk-api.js`. esbuild makes the file smaller and puts the licence notice on top, because the original has none. Versions, file hash and steps are pinned, so anyone can build the same bytes. |
| A folder `vendor/elkjs/` with `LICENSE.md` and `SOURCE.md` | `elk-worker.LICENSE.txt` next to the worker. The notice and the source links are in `VENDOR.md`, in `NOTICE` and at the top of the worker. |
| The unit test looks for `LICENSE.md` or `SOURCE.md` | It looks for the licence text file and the notice at the top of the worker. The image build checks the SHA256 values too. |
| Page size of about 2.1 MB | About 1.6 MB. |
| Data, failures, tests, order of work | Unchanged. |

Still open: our own copy of the elkjs and ELK source code (question 3). Someone with release rights has to put the two archives on a GitHub release. Until then we link to the two projects.

## The decision in short

- **One exception, one page.** The map on `/ui/topology?view=graph` may be drawn by XYFlow (its React version, React Flow) with elkjs for the layout. It replaces the Cytoscape.js map there. No other page may use React, XYFlow or elkjs.
- **The rest stays server-built.** HTMX and Jinja2 keep navigation, sign-in, forms, filters and the detail drawer (`#node-drawer`). No React Router, no single-page app, no token in the browser.
- **The map only reads.** It gets its data from a few JSON addresses under `/ui/topology/`. They use the console's session cookie, answer `GET` only, and have a size limit.
- **Everything comes from MEHO.** The files are in this repository, pinned by SHA256. elkjs runs in a Web Worker that MEHO itself serves. No CDN.
- **No npm in the production build.** A developer builds the map bundle and commits it, as we do for CodeMirror today. The image build and CI run no npm for the console.
- **elkjs is used under EPL-2.0.** Its files ship unchanged, next to the licence text and a link to the source code.
- **One new CI job** opens the map in a real browser (Playwright, from Python).

## What the owner decides

Questions 1 and 2 are answered by the change of 2026-12-24. The table shows them as first asked.

| # | Question | Proposed answer |
| - | -------- | --------------- |
| 1 | May React, XYFlow and elkjs run on the topology map, and only there? | Yes |
| 2 | Is EPL-2.0 acceptable for elkjs, with the plan below? This includes section 4 of the licence (see "One point for the legal check"). | Yes, after evoila's legal check |
| 3 | Where do we keep our own copy of the elkjs and ELK source code? | As files on a GitHub release of this repository |
| 4 | May CI get one browser test job, although decision #10 says "No CI changes"? | Yes |
| 5 | Does Cytoscape.js go away when the new map is live? | Yes, in the same pull request that switches the page |

## Why

Today's map draws every node on one canvas picture. This has limits that styling cannot fix:

- A keyboard or a screen reader cannot reach a node. `topology/graph.html` says so and sends people to the table.
- A node can hold only what Cytoscape can paint. It cannot be a normal HTML card with a badge or a button.
- The two layouts we ship (`cose-bilkent` and `dagre`) do not use fixed connection points on a node.

React Flow draws each node as an HTML element. ELK is a layout engine made for layered maps with connection points and groups.

### What we tried before writing this

On 2026-12-22 we loaded a test page in Chromium 159. It had React 19.3.1, React Flow 13.1.0 and the unchanged elkjs 0.12.2 files.

- elkjs laid out 500 nodes and 749 edges in about 0.8 seconds, three runs out of three, in a Web Worker. React Flow then drew all 500.
- The page had a strict Content-Security-Policy: `script-src 'self'; worker-src 'self'; connect-src 'self'`. Neither library needed `unsafe-eval` or a `blob:` worker.
- All requests went to the page's own server.

This was a small page with made-up data on one Linux machine. It shows that the parts fit together. It does not show how a real estate looks or how fast an older laptop is.

| File | Size | Compressed (gzip) |
| ---- | ---- | ----------------- |
| `elk-worker.min.js` (elkjs, unchanged) | 1,635 KB | 474 KB |
| `elk-api.js` (elkjs, unchanged) | 10 KB | not measured |
| Test bundle: React, React DOM and React Flow | 477 KB | 156 KB |
| React Flow style sheet | 18 KB | not measured |
| *For comparison: Cytoscape.js and its four layout files today* | *777 KB* | *not measured* |

MEHO does not compress static files itself, so without a compressing proxy the browser loads the full size. It loads a file again only when the file changed.

## What changes in decisions #9 and #10

| The register says | After this record |
| ----------------- | ----------------- |
| #9: "No SPA framework" | Still true for the console. React is allowed as a drawing library inside the map element only. |
| #9: "no Node toolchain in CI" | Still true for building the console. See "What runs Node today". |
| #9: Cytoscape.js draws the topology map | XYFlow and elkjs draw it, after the switch. |
| #10: "no SPA bundle" | Still true. The map bundle is a script of one page, like `codemirror-bundle.min.js`. It owns no routes. |
| #10: "No `node_modules`, no `npm`, no second image stage" | Unchanged. |
| #10: "No CI changes" | One browser test job is allowed. |

The rejected option "React static bundle served by FastAPI at `/ui/*`" stays rejected. A second page that wants React needs its own decision. This record is not a precedent for it.

## Who owns what on the page

| Part | Owner |
| ---- | ----- |
| Page, menu, view switch, filters, links | Jinja2 and HTMX |
| Sign-in, session, tenant | The server (decision #11) |
| Adding or removing an edge, bulk import, refresh | HTMX forms with the CSRF check |
| Node details | HTMX. The map asks for `/ui/topology/node/<id>` and HTMX puts the answer into `#node-drawer`. |
| Drawing, pan, zoom, selecting a node, layout | The map |

The map must not:

- have its own routes. It may only update `?selected=` in the address, as today's map does;
- write anything, or call an address outside its JSON addresses and MEHO's static files. It opens the drawer through HTMX;
- keep a token, or store map data in the browser's storage;
- put a name from the data into the page as HTML. Names come from outside systems and are shown as text only.

**When something fails.** If the script or the worker cannot start, or a layout takes too long, the page says so and links to the table view. A layout that takes too long is stopped. It is never moved to the page's main thread, because that would freeze the page. The table view needs none of these files and always stays.

## The JSON addresses

The map today gets its data from a block inside the page (`_graph_data_island.html`). The new addresses give the same data. These rules hold for each of them:

1. **Where and how.** Under `/ui/topology/`, `GET` only.
2. **Who.** The same session cookie and the same role check as the page (`require_ui_operator`). The tenant comes from the session. A tenant in the request is never read.
3. **Session ended.** The map sends `HX-Request: true`, so an ended session gets the answer the console already gives: `204` with `HX-Redirect`. The browser then opens the login page. Without this header, `fetch` would silently follow a redirect to the login page.
4. **How much.** At most 500 nodes (`GRAPH_NODE_CAP`, as today) and at most 2,000 edges (new, today there is no edge limit). The answer always says `complete: true` or `complete: false`, and which limit was reached. The page shows this to the person.
5. **Which fields.** Only a fixed list. For a node: id, name, kind, health values, sensor counts, group name, drift. For an edge: id, both ends, kind, stitched, superseded, drift. Never the raw `properties`, a host address or a secret reference. A new field needs a change to the list and its test.
6. **Failures.** An error is an error status with a short reason, never an empty map. Health that cannot be read is `unknown`, not `ok`. The map accepts only status 200 with JSON. After anything else it keeps the last map and says that it is old.
7. **Not kept.** `Cache-Control: no-store`.
8. **Audit.** The requests go through the same audit step as the page does today.
9. **Not a public API.** The addresses belong to this one page and can change in any release. Programs use `/api/v1/topology/*`. The addresses still appear in `cli/api/openapi.json`, like all `/ui` routes, so the pull request that adds them updates that file.

Tests that must exist before the switch: a second tenant sees nothing of the first; no session and an ended session; too many nodes; too many edges; an unknown id; a database error; a `<script>` in a node name.

## The elkjs licence

### Which licence

Up to version 0.11.1, elkjs was EPL-2.0 only. Since 0.12.0 its `package.json` says `EPL-2.0 OR GPL-3.0-or-later`. "OR" means that we choose one.

**We choose EPL-2.0, and do not use the GPL option.** EPL-2.0 covers the EPL files themselves. The GPL would bring conditions for the work they are combined with, and MEHO is Apache-2.0. MEHO already ships one package with the same kind of choice, `asyncssh` (`EPL-2.0 OR GPL-2.0-or-later`).

**elkjs stays separate.** `elk-api.js` and `elk-worker.min.js` ship as the exact files from the npm package. We do not edit them, minify them again or put them into the map bundle. The bundle calls them through the global `ELK`. So it is clear which files are EPL-2.0, and MEHO's own code stays Apache-2.0. If we ever change an elkjs file, we must publish that change under EPL-2.0.

### What EPL-2.0 asks, and what we do

MEHO gives elkjs to others in several ways: this repository, the container image, the Linux download, the appliance, and the browser of each user.

| EPL-2.0 | What we do |
| ------- | ---------- |
| 3.1 a: say that the source code is available under EPL-2.0 and how to get it | An entry in `NOTICE`, and a `SOURCE.md` next to the files, with the links below |
| 3.1 b: our terms for the compiled files must not limit the rights to the source code, and must disclaim warranty and liability for the authors | We add no terms of our own to these files. They stay under EPL-2.0. |
| 3.2 b: a copy of the licence goes with the source code | The package's `LICENSE.md`, unchanged, next to the files. The same text goes with our source copy. |
| 3.3: do not remove notices | The files ship unchanged. `elk-worker.min.js` has no notice inside, so `SOURCE.md` names the authors ("Kiel University and others"). |

**Where the files go.** `backend/src/meho_backplane/ui/static/src/vendor/elkjs/` holds the two scripts, `LICENSE.md` and `SOURCE.md`. This folder is part of the Python package, so the licence text goes into the image and is also served to the browser. This matters because the image build does not copy the repository's `LICENSE` or `NOTICE` today.

**The Linux download** has its own list. `deploy/linux-server/packaging/image-sources.txt` names the licence files and the source of each image. The line for `ghcr.io/evoila/meho` must also name EPL-2.0 and the elkjs source, and `packaging/licenses/` gets the EPL-2.0 text. The pull request that adds elkjs also checks what the appliance shows.

**The source code** for version 0.12.2:

- elkjs: <https://github.com/kieler/elkjs>, tag `0.12.2`, commit `4ef2a1def157aab8a5ba6ae0807f888c982f8f7d`.
- ELK, the Java code that `elk-worker` is compiled from: <https://github.com/eclipse-elk/elk>, tag `v0.12.2`, commit `cd287dc28adc79628ebaaee93d4e47b9e54f4622`.

The elkjs package does not record which ELK commit it was built from. The tag above follows the elkjs release steps, which say to use the matching ELK tag. We have not rebuilt the worker to prove it.

**Our own copy.** A link breaks when the other side deletes a repository, and our duty stays. So we also keep both source archives (question 3) and link to them from `SOURCE.md`.

**Which versions we may use.** Only a version with a matching tag in both repositories. For example, npm also has an elkjs `0.13.0` from October 2026. It is marked as deprecated, and `latest` points to 0.12.2. We do not use it.

### Why the licence check in CI does not cover this

`dependency-license-check.yml` does not see elkjs, for two reasons:

- It starts only when a package list changes (`package.json`, `package-lock.json`, `pyproject.toml`, `uv.lock`). Files copied into `static/src/vendor/` are not in such a list.
- It looks at installed npm packages, not at files in the repository.

If it did see elkjs, it would fail: EPL-2.0 is not on its npm list. **We do not add EPL-2.0 to that list.** That would allow every EPL package, without anyone looking at the duties above.

Instead, a unit test checks the vendor folder. It must fail when:

- a file has no row in `VENDOR.md`, or its SHA256 is different from the row;
- a row has no licence, or a licence that is not on a short list in the test;
- a file with an EPL licence has no `LICENSE.md` or `SOURCE.md` next to it.

This also closes a gap we have today: `VENDOR.md` says that the Dockerfile checks the SHA256 values, but nothing does.

### The other packages

React, React DOM, scheduler, React Flow (`@xyflow/react`, `@xyflow/system`), zustand, classcat and `react-compiler-runtime` are MIT. The d3 packages are ISC, and `d3-ease` is BSD-3-Clause. All three licences ask us to keep the copyright text, and minifying removes most of it. So the build also writes a file with all licence texts, and we commit it next to the bundle.

### One point for the legal check

Section 4 of EPL-2.0 is about commercial products. A company that ships the program in a commercial product must defend the other authors against claims that its own acts caused. evoila sells MEHO, so this can apply. It is a normal part of the licence, but a person with that authority should accept it, not a developer.

This record is an engineering plan and not legal advice.

## How the map bundle is built

- Our source code, `package.json` and `package-lock.json` are in a folder outside the Python package, so they do not go into the image.
- A developer runs `npm ci --ignore-scripts` and esbuild on their own machine, then commits the bundle, its style sheet and the licence texts. `VENDOR.md` gets the rows and the exact steps.
- A reviewer runs the same steps and compares the SHA256 values. This is the check that the bundle comes from the source code we show.
- elkjs is not in `package.json`. Its two files are copied from the npm package.
- We take a version only when it is at least 7 days old, as for the Python packages.
- An update gets its own pull request, as `VENDOR.md` already asks.
- The commit hook refuses files over 500 KB. `elk-worker.min.js` is larger, and the finished bundle may be too. The hook gets an exception for those exact files. The limit for all others stays.

**Security updates are a manual job.** Our scans read `uv.lock` and the image. They do not know the versions inside a copied JavaScript file. This is already so for HTMX, Alpine.js and Cytoscape.js, and this record adds more such code. The person who prepares a release checks the versions in `VENDOR.md` for known problems.

**What runs Node today.** CI already has Node. It runs small tests of the console's own scripts, and the licence check installs its own tool with `npm ci`. Both stay. Neither builds the console, and this record adds no npm step to CI or to the image build.

## Browser tests with Playwright

MEHO has no browser tests today. Unit tests cannot show that a worker starts, that nodes are drawn, or that a click opens the drawer. So the switch needs a small set of browser tests.

- **Tool.** Playwright for Python (`playwright` and `pytest-playwright`, both Apache-2.0). The tests are normal pytest files and need no npm. The `playwright` package brings its own Node program, about 150 MB. We accept this because it is only a test tool.
- **Not shipped.** It goes into its own dependency group in `backend/pyproject.toml`, like `docs` and `fuzz`. A plain `uv sync` and the image build (`--no-dev`) do not install it.
- **Workflow.** One new job in `ci.yml`. It starts through a job-level `if:` on the `changes` job, never through a `paths:` filter, because a skipped workflow would block a required check.
  - It runs on a pull request when the map, its page, its JSON addresses or its tests change. It also runs in the merge queue for those changes.
  - It is not a required check at first. The owner can make it required once it has been stable for two weeks.
- **The browser** comes from a Playwright container image pinned by digest, through the CI image proxy like the other test images. The first pull request must show that the proxy can load it. If it cannot, the job downloads the pinned browser and keeps it in the runner cache.
- **The other jobs** do not change. The unit test groups are already close to their time limit, so browser tests must not run there.
- **Sign-in.** The test makes a session in a test database. No real login service and no real secret.

These cases must pass before the switch:

1. The map draws the nodes, and a click opens the right details in `#node-drawer`.
2. The keyboard can reach a node and open it.
3. A second tenant's nodes do not appear.
4. An ended session opens the login page.
5. An error answer keeps the old map and says that it is old.
6. A stopped or missing worker shows the message with the link to the table.
7. A cut-off map says that it is cut off.
8. The page sends no request to another server.

## Order of work

1. The owner approves this record.
2. The JSON addresses, with their tests. Today's map stays.
3. The files, licence texts, `NOTICE`, `SOURCE.md` and the vendor test.
4. The new map and the browser tests. No page links to it yet.
5. The switch: `?view=graph` uses the new map. The same pull request removes Cytoscape.js and its layout files and updates `docs/codebase/ui.md`.

There is no on/off setting for the new map. To go back, we revert step 5.

## Other options we did not choose

- **Keep Cytoscape.js and add ELK** (`cytoscape-elk`, MIT). This is the smallest change and needs no React. It gives better layouts, but nodes stay painted on a canvas: no keyboard access and no HTML in a node. It also needs elkjs, so the licence work is the same. **If the owner says no to React, this is the option to take**, and the parts on JSON, licence and tests still hold.
- **XYFlow with the `dagre` layout.** All MIT, so no EPL work. But `dagre` has no fixed connection points and is weak with groups inside groups, which a large estate needs.
- **Svelte Flow**, the other version of XYFlow. It has no React, but it brings a second framework and compiler that nobody here uses.
- **Layout on the server.** ELK is Java. It would need a Java program next to MEHO, or our own port.
- **A single-page app for topology or for the whole console.** Withdrawn on 2026-11-05 and still out.
- **Load the files from a CDN.** It breaks installs without internet and gives another company a say over what runs in the console.

## What we accept

- One page has a second way to build user interface code. Someone must know enough React to keep it working.
- The topology page loads about 2.1 MB of script instead of about 0.8 MB, before compression.
- We must keep the elkjs licence texts, links and source copy correct with every update.

## When to look at this again

- Another page wants React.
- elkjs changes its licence, or has no matching source tag.
- The map needs more than 500 nodes at once.
- The map needs to write.

## Sources

Read on 2026-12-22:

- elkjs 0.12.2: <https://registry.npmjs.org/elkjs/0.12.2>, `LICENSE.md` and `README.md` in the package
- EPL-2.0: <https://www.eclipse.org/legal/epl-2.0/>
- React Flow 13.1.0: <https://registry.npmjs.org/@xyflow/react/13.1.0>
- Playwright 1.66.1 and pytest-playwright 0.10.0: <https://pypi.org/project/playwright/>, <https://pypi.org/project/pytest-playwright/>
- In this repository: `docs/codebase/ui.md` ("Topology graph view"), `static/src/vendor/VENDOR.md`, `.github/workflows/dependency-license-check.yml`, `deploy/linux-server/packaging/image-sources.txt`
