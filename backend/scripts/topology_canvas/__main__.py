# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Measure two ways to draw the topology map in a real browser. Throw-away code.

``xyflow`` is React Flow, ``plain`` is HTML buttons and one SVG. Both use the
same data, the same elkjs worker, the same cards and the same keyboard rules.

Run it from ``backend/``, with the console CSS built (``scripts/browser-tests.sh``
does that)::

    uv run --group browser python -m scripts.topology_canvas bytes
    uv run --group browser python -m scripts.topology_canvas checks
    uv run --group browser python -m scripts.topology_canvas speed

``bytes`` and ``checks`` can run side by side. ``speed`` is best on a quiet computer and
always measures both candidates, because it compares them.

The result and what it means: ``docs/codebase/topology-canvas-benchmark.md``.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import statistics
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, Page, sync_playwright
from tests.fixtures.topology_estate_10k import build_estate

from meho_backplane.ui.paths import static_asset_path
from scripts.topology_canvas.build import (
    CANDIDATES,
    build_candidates,
    weigh,
    weigh_today,
    weigh_wheels,
)
from scripts.topology_canvas.checks import (
    failure_checks,
    keyboard_check,
    theme_check,
    wait_until_settled,
)
from scripts.topology_canvas.scenes import SCENES, build_scene

_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
}
#: What gives the console its colours in every theme.
_CONSOLE_CSS = (
    "/ui/static/dist/tailwind.css",
    "/ui/static/brand/evoila-daisyui.css",
    "/ui/static/brand/evoila-tokens.css",
)
#: Stricter than the console today: no inline style, no other server.
_POLICY = (
    "default-src 'none'; script-src 'self'; worker-src 'self'; "
    "connect-src 'self'; style-src 'self'; img-src 'self' data:"
)
_OBSERVE = """
window.__refused = [];
document.addEventListener("securitypolicyviolation", e => {
  window.__refused.push(e.violatedDirective);
});
"""
#: A main-thread task of this length makes a page feel stuck.
LONG_TASK_MS = 50


@contextmanager
def serve(pages: dict[str, bytes]) -> Iterator[str]:
    """Serve *pages* (name -> content) on a free port, with a strict policy."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = pages.get(self.path.split("?")[0].lstrip("/"))
            self.send_response(404 if body is None else 200)
            suffix = Path(self.path.split("?")[0]).suffix
            self.send_header("Content-Type", _TYPES.get(suffix, "text/plain"))
            self.send_header("Content-Security-Policy", _POLICY)
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *_: object) -> None:
            """Keep the output for the result."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()


def traced(browser: Browser, page: Page, act: Callable[[], object]) -> dict[str, float]:
    """Do *act* and read every task of the page from Chromium's own trace.

    ``cpu`` is the time a task really worked, without waiting for a free core.
    On a busy computer it still grows, because programs share cores, but much
    less than ``clock``, which is what a person waits.
    """
    browser.start_tracing(page=page, categories=["disabled-by-default-devtools.timeline"])
    try:
        act()
        page.wait_for_timeout(100)
    finally:
        events = json.loads(browser.stop_tracing())["traceEvents"]
    threads = {
        (e["pid"], e["tid"]): e["args"]["name"] for e in events if e["name"] == "thread_name"
    }

    def tasks(thread: str, key: str) -> list[float]:
        found = [e for e in events if e["name"] == "RunTask" and e["ph"] == "X"]
        return [
            e.get(key, 0) / 1000
            for e in found
            if threads.get((e["pid"], e["tid"]), "").startswith(thread)
        ]

    cpu = tasks("CrRendererMain", "tdur")
    if not max(cpu, default=0):
        raise RuntimeError("the trace holds no main-thread task")
    return {
        "longest_cpu_ms": max(cpu),
        "longest_clock_ms": max(tasks("CrRendererMain", "dur")),
        "long_tasks": sum(ms >= LONG_TASK_MS for ms in cpu),
        "worker_cpu_ms": sum(tasks("DedicatedWorker", "tdur")),
    }


def measure(browser: Browser, url: str, slowdown: int) -> dict[str, Any]:
    """Open the map once in a fresh window; load, move it, use the keyboard, change the theme."""
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    try:
        page = context.new_page()
        page.add_init_script(_OBSERVE)
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        if slowdown > 1:
            session = context.new_cdp_session(page)
            session.send("Emulation.setCPUThrottlingRate", {"rate": slowdown})

        def load() -> None:
            page.goto(url)
            if wait_until_settled(page)["state"] != "drawn":
                raise RuntimeError(page.inner_text("#map-status"))

        def move() -> None:
            page.mouse.move(700, 500)
            for step in range(30):
                page.mouse.wheel(0, -100 if step < 15 else 100)
            page.mouse.down()
            page.mouse.move(300, 300, steps=30)
            page.mouse.up()

        def keys() -> None:
            page.focus("#before")
            page.keyboard.press("Tab")
            for _ in range(20):
                page.keyboard.press("ArrowRight")

        def theme() -> None:
            for name in ("evoila", "evoila-dark", "evoila-system"):
                page.evaluate("t => { document.documentElement.dataset.theme = t }", name)
                page.wait_for_timeout(50)

        phases = {act.__name__: traced(browser, page, act) for act in (load, move, keys, theme)}
        bench = page.evaluate("window.__bench")
        problems += page.evaluate("window.__refused")
        if problems:
            raise RuntimeError(f"{url}: {problems}")
        return {
            **phases,
            "worker_start_ms": bench["workerStartMs"],
            "layout_ms": bench["layoutMs"],
            "draw_ms": bench["drawnAt"] - bench["layoutDone"],
            "ready_ms": bench["drawnAt"],
        }
    finally:
        context.close()


def summary(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Each value as ``[middle, lowest, highest]`` of all runs."""

    def spread(values: list[float]) -> list[int]:
        return [round(f(values)) for f in (statistics.median, min, max)]

    out: dict[str, Any] = {"runs": len(runs)}
    for key in ("worker_start_ms", "layout_ms", "draw_ms", "ready_ms"):
        out[key] = spread([run[key] for run in runs])
    out["worker_cpu_ms"] = spread([run["load"]["worker_cpu_ms"] for run in runs])
    for phase in ("load", "move", "keys", "theme"):
        for key in ("longest_cpu_ms", "longest_clock_ms", "long_tasks"):
            out[f"{phase}_{key}"] = spread([run[phase][key] for run in runs])
    return out


def make_pages(files: dict[str, list[Path]]) -> dict[str, bytes]:
    """All that the browser may ask for."""
    pages = {p.name: p.read_bytes() for paths in files.values() for p in paths}
    for url in _CONSOLE_CSS:
        asset = static_asset_path(url)
        if asset is None or not asset.is_file():
            raise RuntimeError(f"{url} is missing: build the CSS with scripts/browser-tests.sh")
        pages[url.lstrip("/")] = asset.read_bytes()
    html = (Path(__file__).parent / "web/page.html").read_text()
    for name in CANDIDATES:
        pages[f"{name}.html"] = html.replace("{{candidate}}", name).encode()
    estate = build_estate(_TENANT)
    for scene in SCENES:
        pages[f"{scene}.json"] = json.dumps(build_scene(estate, scene)).encode()
    return pages


def speed(browser: Browser, base: str, args: argparse.Namespace) -> dict[str, Any]:
    found: dict[str, Any] = {"browser": browser.version, "computer load before": os.getloadavg()}
    for slowdown, scene, batch in itertools.product(args.slowdown, args.scene, args.batch):
        # The candidates take turns, so a busy moment hits both.
        runs: dict[str, list[dict[str, Any]]] = {name: [] for name in CANDIDATES}
        for _ in range(args.runs):
            for name in CANDIDATES:
                url = f"{base}/{name}.html?scene={scene}&batch={batch}"
                runs[name].append(measure(browser, url, slowdown))
        for name in CANDIDATES:
            found[f"{scene} cpu/{slowdown} batch={batch} {name}"] = summary(runs[name])
    found["computer load after"] = os.getloadavg()
    return found


def checks(browser: Browser, base: str, args: argparse.Namespace) -> dict[str, Any]:
    return {
        name: {
            "keyboard": {s: keyboard_check(browser, base, name, s) for s in args.scene},
            "theme": theme_check(browser, base, name),
            "failures": failure_checks(browser, base, name),
        }
        for name in args.candidate
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("part", choices=("bytes", "speed", "checks"))
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--batch", type=int, nargs="+", default=[0, 25], help="0: all at once")
    parser.add_argument("--slowdown", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--scene", nargs="+", choices=SCENES, default=list(SCENES))
    parser.add_argument("--candidate", nargs="+", choices=CANDIDATES, default=list(CANDIDATES))
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="topology-canvas-") as folder:
        work = Path(folder)
        files = build_candidates(work)
        if args.part == "bytes":
            result = {name: weigh(paths) for name, paths in files.items()}
            result["cytoscape today"] = weigh_today()
            result["wheel"] = weigh_wheels(work, files)
        else:
            part = speed if args.part == "speed" else checks
            with serve(make_pages(files)) as base, sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                result = part(browser, base, args)
                browser.close()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
