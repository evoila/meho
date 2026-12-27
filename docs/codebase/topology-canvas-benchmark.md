# Topology map: React Flow against plain HTML and SVG (benchmark)

**Measured:** 2026-12-24. **Decision (2026-12-24):** plain HTML and SVG with elkjs. No React Flow. See [Go or No-Go](#go-or-no-go). **Done (2026-12-27):** the new map is live and Cytoscape.js is gone. The numbers below are from before that.

The [decision of 2026-12-22](../decisions/2026-12-22-topology-canvas-island.md) first allowed React Flow (XYFlow) and elkjs on the topology map. Before we replace Cytoscape.js, this page compares two ways to draw that map:

| Name here | Draws with | Libraries in the browser |
| --------- | ---------- | ------------------------ |
| **React Flow** | React components | React 19.3.1, React Flow 13.1.0, elkjs 0.12.2 |
| **Plain** | HTML buttons and one SVG for the links | elkjs 0.12.2 |

Both use the same data, the same cards, the same keyboard rules and the same elkjs layout in a Web Worker. Only the drawing differs. The code was a throw-away prototype. It was never in the image or the wheel, and it is [deleted](#what-happened-to-the-prototype).

## The result in short

- **Both work.** Keyboard, themes and all failure cases pass in both.
- **Plain is faster in almost every measurement, and never clearly slower.** Moving the dense map blocks the page for 67 ms with React Flow and for 5 ms with plain. On a page slowed down four times it is 260 ms against 13 ms.
- **Neither always stays under 50 ms.** Changing the theme of the dense map takes 89 ms with React Flow and 58 ms with plain, at full speed.
- **elkjs is most of the download and most of the wait.** It is the same for both. React Flow adds 157 KB (gzip) on top.
- **150 to 250 nodes at once cannot be read, in either one.** Fitted to a window of 1440 by 1000, a card is only 2 to 5 pixels high (flat 4.0, dense 2.1, nested 5.1). At full size it is 52. No library fixes this. The map must open on a part, not on everything.

## The data

Three pictures cut out of the 10,000-node test estate (`backend/tests/fixtures/topology_estate_10k.py`). Groups and parents come from the product's own rules (`topology/grouping.py`).

| Picture | Nodes | Links | What it is |
| ------- | ----- | ----- | ---------- |
| flat | 150 | 138 | No boxes. Things a person added, and what they need. |
| dense | 200 | 1,900 | Ten clusters. In each, every node links to every other node. |
| nested | 250 | 588 | Two targets, with boxes up to five deep. |

## Size

What the browser loads for the map, in bytes:

| | Raw | gzip |
| - | --- | ---- |
| React Flow: script and style | 495,465 | 160,859 |
| Plain: script and style | 7,579 | 3,512 |
| elkjs, the same for both | 1,644,685 | 476,419 |
| **React Flow, total** | **2,140,150** | **637,278** |
| **Plain, total** | **1,652,264** | **479,931** |
| Cytoscape.js and its layouts, today | 775,721 | 216,743 |

MEHO does not compress static files itself, so without a compressing proxy the raw size counts.

The wheel, built from this repository (11,008,306 bytes today):

| | Cytoscape.js still in | Cytoscape.js removed |
| - | --------------------- | -------------------- |
| React Flow | +641,105 | +422,512 (+3.8%) |
| Plain | +483,281 | +264,688 (+2.4%) |

The licence texts that must ship too are not counted.

## Speed

All times are milliseconds: the middle of five runs, then the lowest and highest. The two candidates took turns, so a busy moment on the computer hits both.

### Until the map is there

| Picture | | Layout in the worker | Drawing, all at once | Drawing, 25 per frame | Page open to map ready, all at once |
| - | - | - | - | - | - |
| flat | React Flow | 160 (154–170) | 145 (134–155) | 246 (239–261) | 441 (422–449) |
| flat | Plain | 159 (157–162) | 52 (36–62) | 207 (203–219) | 319 (293–329) |
| dense | React Flow | 3332 (3302–3341) | 277 (263–287) | 1462 (1456–1466) | 3743 (3722–3758) |
| dense | Plain | 3300 (3288–3376) | 94 (69–103) | 1414 (1409–1424) | 3500 (3461–3567) |
| nested | React Flow | 786 (783–815) | 200 (158–212) | 621 (615–627) | 1138 (1075–1163) |
| nested | Plain | 770 (759–792) | 91 (65–96) | 585 (575–588) | 962 (954–988) |

The layout runs in the worker and takes the same time for both. It decides how long a person waits: over 3 seconds for the dense picture. The page stays usable during that time.

### Does the page get stuck?

A browser feels stuck when one task holds the main thread for 50 ms or more. The target is to stay below that. These are the longest tasks (processor time). **Bold** misses the target in most runs. The one 50 that is not bold is rounded up.

At full speed:

| Picture | | Load, all at once | Load, 25 per frame | Move and zoom | Arrow keys | Change the theme |
| - | - | - | - | - | - | - |
| flat | React Flow | **51 (42–53)** | 33 (32–40) | 18 (18–19) | 13 (13–15) | 23 (23–24) |
| flat | Plain | 24 (12–26) | 6 (5–7) | 3 (3–4) | 12 (7–13) | 18 (17–19) |
| dense | React Flow | **157 (147–170)** | 31 (28–35) | **67 (66–75)** | 23 (21–24) | **89 (88–92)** |
| dense | Plain | **59 (39–61)** | 15 (11–17) | 5 (3–6) | 16 (12–16) | **58 (56–60)** |
| nested | React Flow | **88 (83–102)** | 33 (29–36) | 36 (29–37) | 15 (15–15) | **52 (48–55)** |
| nested | Plain | 50 (31–55) | 7 (7–10) | 5 (4–6) | 11 (6–12) | 36 (22–37) |

With the main thread slowed down four times, as a stand-in for an old laptop:

| Picture | | Load, all at once | Load, 25 per frame | Move and zoom | Arrow keys | Change the theme |
| - | - | - | - | - | - | - |
| flat | React Flow | **176 (175–181)** | **143 (140–165)** | 41 (39–46) | 29 (28–31) | **56 (52–58)** |
| flat | Plain | **55 (53–55)** | 27 (26–28) | 9 (8–9) | 30 (28–40) | 43 (40–45) |
| dense | React Flow | **718 (654–739)** | **147 (129–155)** | **260 (253–288)** | **107 (106–112)** | **270 (262–278)** |
| dense | Plain | **167 (163–184)** | 41 (38–61) | 13 (12–16) | 36 (36–39) | **139 (133–148)** |
| nested | React Flow | **371 (365–415)** | **152 (139–165)** | **100 (90–109)** | 35 (34–47) | **124 (122–141)** |
| nested | Plain | **106 (104–116)** | 33 (27–34) | 14 (13–16) | 27 (25–27) | **86 (84–98)** |

What this shows:

- **Drawing 25 items per frame helps.** At full speed both candidates then load without a task over 50 ms. On the slowed-down page only plain does. The price is a later finish: the dense picture takes more than a second longer.
- **Moving the map** is always fine with plain. With React Flow it misses the target for the dense picture, and on the slowed-down page also for the nested one.
- **The arrow keys** are fine in both, except React Flow with the dense picture on the slowed-down page.
- **Changing the theme** recolours every card and link at once. At full speed plain misses the target for the dense picture, and React Flow for the dense and, just, the nested one. On the slowed-down page plain misses it for these two pictures and React Flow for all three.

The server also did other work during some runs. Of the runs in the tables, "25 per frame" on the slowed-down page felt this the most: there the layout of the dense picture took up to 5.3 seconds instead of 3.5. The order of the two candidates did not change.

## Keyboard

Tested with real key presses on all three pictures, zoomed in so that most nodes start outside the visible part. Both candidates pass everything:

- The map is one Tab stop. The arrow keys, Home and End move between nodes.
- Every node can be reached: 150 of 150, 200 of 200, 250 of 250.
- Each focused node has a name for a screen reader (name, kind, health), a visible focus ring, and moves into view.
- Enter opens the details. Escape goes back to the same node.

Two differences:

- React Flow makes every node its own Tab stop by default. The single Tab stop and the arrow keys are our code in both candidates.
- React Flow adds one more Tab stop, the "React Flow" link in the corner. Its makers ask for a paid subscription from those who hide it.

Not tested: a real screen reader.

## Themes

Light, Dark, and System on a light and on a dark computer. Both candidates follow the console's theme without a new layout. The lowest text contrast is 6.3:1 in light and 10.25:1 in dark. The limit is 4.5:1.

React Flow needs our own CSS rules for this. It follows the computer's setting and does not know the console's theme names. Without the rules, a person who chose Light on a dark computer gets a dark map. The benchmark checks for this.

## When something goes wrong

Both candidates pass the same ten cases. With a missing worker, a layout that takes too long, a server error, an answer that is not JSON or has the wrong shape, or a link to a missing node, the page draws nothing, says why, and points to the table. No nodes, a cut-off map, a node linked to itself and HTML in a name also work. The name is shown as text.

The page ran with a strict Content-Security-Policy (`script-src 'self'`, `style-src 'self'`, `worker-src 'self'`). Neither candidate broke it.

## What the numbers do not show

- **Features.** React Flow has touch zoom, a small overview map, selection and more. In the plain version we would write and maintain each one. The two prototypes are about the same length: 99 lines for React Flow and 119 for plain, plus the shared part.
- **Upkeep.** The React Flow bundle holds 17 packages. Nobody scans them for known problems once they are copied in. Its interface also changes: `applyNodeChanges` is no longer exported by `@xyflow/react` 13, although the package's own comments still show it.
- **Tuning.** Neither candidate was tuned beyond drawing in steps. React Flow may have options that make it faster.
- **Other computers.** All runs were on one Linux server without a graphics card, in headless Chromium. Moving and zooming can be faster on a real computer. The slowed-down runs slow the page's main thread; they stand in for an older laptop but are not one.
- **Safari and Firefox** were not tested.
- **Live updates.** Each run draws the map once. Adding nodes to an open map was not measured.

## Recommendation

This is the view of the agent that measured. The owner [agreed](#go-or-no-go).

**elkjs: Go. React Flow: No-Go. Build the map with plain HTML and SVG.** The map only reads, so most of what React Flow offers (dragging nodes, drawing links, editing) stays off. What this map needs and React Flow does not bring, the arrow keys and our themes, we wrote ourselves in both. Plain is also faster and smaller, and needs no second user interface library.

The strongest reason against this: moving, zooming and touch become our own code, for good. The prototype has mouse and wheel only. If touch zoom or an overview map must be there from the first day, React Flow is the safer choice.

Conditions for either choice:

1. The map opens on a readable part. The whole estate is an overview, not a drawing of every node.
2. It draws in steps, not all at once.
3. A view with very many links is cut down before it is drawn. 1,900 links already take over 3 seconds to lay out. The decision of 2026-12-22 allows 2,000.
4. A person tries it on a normal laptop, with a screen reader, and in Safari and Firefox, before Cytoscape.js goes away.

## Go or No-Go

| | |
| - | - |
| Decision | **Go: plain HTML and SVG, with elkjs in a Web Worker. No-Go: React Flow (XYFlow) and React.** |
| Decided by | The project owner |
| Date | 2026-12-24 |
| Licence | elkjs may be copied into this repository under EPL-2.0, with its licence text and source links |
| Conditions | The four conditions under [Recommendation](#recommendation) stand |

The [decision of 2026-12-22](../decisions/2026-12-22-topology-canvas-island.md) is changed to match.

## What happened to the prototype

It is deleted, both ways of drawing included. Commit `b496be599` still has it, in `backend/scripts/topology_canvas/`. Its `python -m scripts.topology_canvas` commands ran the measurements on this page.

What stays is the elkjs worker, `elk-worker.min.js`. [`VENDOR.md`](../../backend/src/meho_backplane/ui/static/src/vendor/VENDOR.md) says how to build it again. It is the same elkjs version as in the benchmark, made 4% smaller with esbuild. All three pictures get exactly the same layout from both files.
