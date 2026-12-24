# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Build both candidates in a scratch folder and weigh them.

Needs ``node``, ``npm`` and ``uv``. Writes nothing into the repository.
"""

from __future__ import annotations

import gzip
import hashlib
import shutil
import subprocess
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final

CANDIDATES: Final = {"xyflow": "xyflow.jsx", "plain": "plain.js"}
_WEB = Path(__file__).parent / "web"
_BACKEND = Path(__file__).parents[2]
_VENDOR = "backend/src/meho_backplane/ui/static/src/vendor"
_ELKJS = "0.12.2"
_ELKJS_SHA256 = "040103d531c9c2f8565c1f7476c6658040dfaa623e0462fe3dca15c254e086e2"
#: What draws the map today. The new map replaces these files.
CYTOSCAPE: Final = (
    "cytoscape.min.js",
    "layout-base.js",
    "cose-base.js",
    "cytoscape-cose-bilkent.js",
    "cytoscape-dagre.js",
)


def _run(*command: str, cwd: Path) -> None:
    subprocess.run(command, cwd=cwd, check=True, stdout=subprocess.DEVNULL)


def build_candidates(work: Path) -> dict[str, list[Path]]:
    """Bundle each candidate; return the files a browser loads for it."""
    web = work / "web"
    shutil.copytree(_WEB, web, ignore=shutil.ignore_patterns("node_modules"))
    _run("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=web)
    elk = work / "elkjs"
    elk.mkdir()
    _run("npm", "pack", "--silent", f"elkjs@{_ELKJS}", cwd=elk)
    package = elk / f"elkjs-{_ELKJS}.tgz"
    if hashlib.sha256(package.read_bytes()).hexdigest() != _ELKJS_SHA256:
        raise RuntimeError("the elkjs package is not the expected file")
    with tarfile.open(package) as archive:
        archive.extractall(elk, filter="data")
    shared = [elk / "package/lib/elk-api.js", elk / "package/lib/elk-worker.min.js"]

    files = {}
    for name, entry in CANDIDATES.items():
        out = work / "dist" / f"{name}.js"
        _run(
            "node_modules/.bin/esbuild",
            entry,
            "--bundle",
            "--minify",
            "--format=iife",
            "--jsx=automatic",
            "--target=es2022",
            '--define:process.env.NODE_ENV="production"',
            f"--outfile={out}",
            "--log-level=error",
            cwd=web,
        )
        files[name] = [out, out.with_suffix(".css"), *shared]
    return files


def weigh(paths: list[Path]) -> dict[str, dict[str, int]]:
    """Raw and gzip size of each file, and the sum."""
    sizes = {
        p.name: {"raw": p.stat().st_size, "gzip": len(gzip.compress(p.read_bytes(), 9))}
        for p in paths
    }
    total = {key: sum(size[key] for size in sizes.values()) for key in ("raw", "gzip")}
    return {**sizes, "total": total}


def weigh_today() -> dict[str, dict[str, int]]:
    return weigh([_BACKEND.parent / _VENDOR / name for name in CYTOSCAPE])


def weigh_wheels(work: Path, files: dict[str, list[Path]]) -> dict[str, Any]:
    """Build the real wheel of HEAD as it is, and with each candidate in it."""
    source = work / "head.tar"
    _run("git", "archive", f"--output={source}", "HEAD", cwd=_BACKEND.parent)

    def wheel(name: str, add: list[Path], remove: tuple[str, ...]) -> int:
        tree = work / f"wheel-{name}"
        with tarfile.open(source) as archive:
            archive.extractall(tree, filter="data")
        for old in remove:
            (tree / _VENDOR / old).unlink()
        for new in add:
            shutil.copy(new, tree / _VENDOR)
        _run("uv", "build", "--quiet", "--wheel", "--out-dir", "out", cwd=tree / "backend")
        (built,) = (tree / "backend/out").glob("*.whl")
        return built.stat().st_size

    jobs: dict[str, tuple[list[Path], tuple[str, ...]]] = {"today": ([], ())}
    for name, add in files.items():
        jobs[f"{name}, Cytoscape kept"] = (add, ())
        jobs[f"{name}, Cytoscape removed"] = (add, CYTOSCAPE)
    with ThreadPoolExecutor(len(jobs)) as pool:
        sizes = dict(zip(jobs, pool.map(lambda j: wheel(j, *jobs[j]), jobs), strict=True))
    return {name: {"bytes": n, "delta": n - sizes["today"]} for name, n in sizes.items()}
