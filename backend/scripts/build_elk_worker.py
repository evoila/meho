# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Build ``static/src/vendor/elk-worker.min.js``, the layout worker of the topology map.

The worker is elkjs, made smaller by esbuild, with its licence notice on top.
Both versions are pinned, so every run gives the same bytes::

    cd backend
    uv run python -m scripts.build_elk_worker           # write the file
    uv run python -m scripts.build_elk_worker --check   # only compare, exit 1 when different

Needs ``node`` and ``npm``. A developer runs this by hand; CI and the image
build do not. After a version change, also update ``VENDOR.md`` next to the file.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final

ELKJS_VERSION: Final = "0.12.2"
ELKJS_PACKAGE_SHA256: Final = "040103d531c9c2f8565c1f7476c6658040dfaa623e0462fe3dca15c254e086e2"
#: ``package-lock.json`` here pins esbuild with the hash of each of its files.
ESBUILD_PINS: Final = Path(__file__).parent / "elk_worker"
WORKER: Final = (
    Path(__file__).parents[1] / "src/meho_backplane/ui/static/src/vendor/elk-worker.min.js"
)
NOTICE: Final = f"""\
/*! elkjs {ELKJS_VERSION} (elk-worker). Copyright (c) Kiel University and others.
 * SPDX-License-Identifier: EPL-2.0
 * Licence text: elk-worker.LICENSE.txt, next to this file.
 * Source code, available under EPL-2.0:
 *   https://github.com/kieler/elkjs/tree/{ELKJS_VERSION}
 *   https://github.com/eclipse-elk/elk/tree/v{ELKJS_VERSION}
 * Made smaller with esbuild by backend/scripts/build_elk_worker.py of
 *   https://github.com/evoila/meho
 */"""


def _run(*command: str, cwd: Path) -> None:
    subprocess.run(command, cwd=cwd, check=True, stdout=subprocess.DEVNULL)


def build(work: Path) -> bytes:
    """Build the worker in the empty folder *work* and return its bytes."""
    for name in ("package.json", "package-lock.json"):
        shutil.copy(ESBUILD_PINS / name, work)
    _run("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=work)
    _run("npm", "pack", "--silent", f"elkjs@{ELKJS_VERSION}", cwd=work)
    package = work / f"elkjs-{ELKJS_VERSION}.tgz"
    if hashlib.sha256(package.read_bytes()).hexdigest() != ELKJS_PACKAGE_SHA256:
        raise RuntimeError("the elkjs package is not the expected file")
    with tarfile.open(package) as archive:
        archive.extractall(work / "elkjs", filter="data")
    _run(
        "node_modules/.bin/esbuild",
        "elkjs/package/lib/elk-worker.min.js",
        "--minify",
        "--target=es2022",
        f"--banner:js={NOTICE}",
        "--outfile=elk-worker.min.js",
        "--log-level=error",
        cwd=work,
    )
    return (work / "elk-worker.min.js").read_bytes()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the layout worker of the topology map.")
    parser.add_argument("--check", action="store_true", help="compare only, write nothing")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="elk-worker-") as folder:
        built = build(Path(folder))
    print(f"{hashlib.sha256(built).hexdigest()}  {WORKER.name}")
    if not args.check:
        WORKER.write_bytes(built)
        return 0
    if WORKER.is_file() and WORKER.read_bytes() == built:
        print("The committed file is the same.")
        return 0
    print("The committed file is missing or different.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
