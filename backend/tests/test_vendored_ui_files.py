# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The third-party files in ``static/src/vendor/`` and the checks around them.

* Each file has one row in ``VENDOR.md``, matches its SHA256 and has a licence
  we allow. A file under EPL-2.0 also has its licence text and source links.
* The checks in ``backend/Dockerfile`` (vendored files, compiled CSS) stop the
  image build for bad files. The tests run the real shell lines.
* ``elk-worker.min.js`` lays out a graph and answers bad input with an error.
* The build script takes only the pinned packages.
* Nothing is left of Cytoscape.js, which drew the topology map before, and a
  page asks only for scripts and styles that are there.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from scripts import build_elk_worker

from meho_backplane.ui.paths import static_src_dir, templates_dir
from tests.test_ui_static_assets import _CSS_MIN_BYTES, _REQUIRED_CSS_SELECTORS

_VENDOR = static_src_dir() / "vendor"
_BACKEND = Path(__file__).parents[1]
_DOCKERFILE = (_BACKEND / "Dockerfile").read_text(encoding="utf-8")
_ALLOWED_LICENSES = {"0BSD", "MIT", "EPL-2.0"}
_ROW = re.compile(
    r"\| `(?P<file>[^`]+)` \| [^|]+ \| [^|]+ \| (?P<license>[^|]*) "
    r"\| `(?P<sha>[0-9a-f]{64})` \| .+ \|"
)


def _problems(folder: Path) -> list[str]:
    """What is wrong with the vendored files in *folder*. Empty: nothing."""
    problems = []
    rows: dict[str, re.Match[str]] = {}
    for line in (folder / "VENDOR.md").read_text(encoding="utf-8").splitlines():
        if not line.startswith("| `"):
            continue
        row = _ROW.fullmatch(line)
        if row is None:
            problems.append(f"cannot read the row: {line[:40]}")
        elif row["file"] in rows:
            problems.append(f"{row['file']}: two rows")
        else:
            rows[row["file"]] = row
    files = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
    problems += [f"{name}: no row" for name in sorted(files - {"VENDOR.md"} - rows.keys())]
    for name, row in rows.items():
        if name not in files:
            problems.append(f"{name}: no file")
            continue
        content = (folder / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != row["sha"]:
            problems.append(f"{name}: wrong SHA256")
        if row["license"] not in _ALLOWED_LICENSES:
            problems.append(f"{name}: license not allowed")
        if row["license"] == "EPL-2.0" and name.endswith(".js"):
            if name.split(".")[0] + ".LICENSE.txt" not in files:
                problems.append(f"{name}: no licence text")
            notice = content[:1000].decode()
            if "SPDX-License-Identifier: EPL-2.0" not in notice or "Source code" not in notice:
                problems.append(f"{name}: no licence notice")
    return problems


@pytest.fixture
def vendor_copy(tmp_path: Path) -> Path:
    return shutil.copytree(_VENDOR, tmp_path / "ui/static/src/vendor")


def _append(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as file:
        file.write(text)


def _edit_manifest(folder: Path, old: str, new: str) -> None:
    text = (folder / "VENDOR.md").read_text(encoding="utf-8")
    assert old in text
    (folder / "VENDOR.md").write_text(text.replace(old, new, 1), encoding="utf-8")


def test_every_vendored_file_matches_its_row() -> None:
    assert _problems(_VENDOR) == []
    assert "| `elk-worker.min.js` |" in (_VENDOR / "VENDOR.md").read_text(encoding="utf-8")


def test_each_kind_of_bad_file_or_row_is_found(vendor_copy: Path) -> None:
    _append(vendor_copy / "htmx.min.js", " ")
    (vendor_copy / "sse.min.js").unlink()
    (vendor_copy / "new.js").write_text("1")
    (vendor_copy / "elk-worker.LICENSE.txt").unlink()
    _edit_manifest(vendor_copy, "| 3.15.12 | MIT |", "| 3.15.12 |  |")
    _edit_manifest(vendor_copy, "| 5.5.20 | MIT |", "| 5.5.20 | AGPL-3.0-only |")
    _append(vendor_copy / "VENDOR.md", "\n| `short.js` | no hash |\n")
    assert sorted(_problems(vendor_copy)) == [
        "alpine.min.js: license not allowed",
        "cannot read the row: | `short.js` | no hash |",
        "daisyui.js: license not allowed",
        "elk-worker.LICENSE.txt: no file",
        "elk-worker.min.js: no licence text",
        "htmx.min.js: wrong SHA256",
        "new.js: no row",
        "sse.min.js: no file",
    ]


def test_no_react_or_react_flow_is_vendored() -> None:
    for path in _VENDOR.rglob("*.js"):
        text = path.read_text(encoding="utf-8").lower()
        found = [
            word for word in ("xyflow", "react-flow", "react-dom", "react.element") if word in text
        ]
        assert not found, f"{path.name} holds {found}"


#: Files, libraries and names of the old map. Also a comment about one of them is
#: out of date.
_OLD_MAP = re.compile(
    r"cytoscape|cose-?(base|bilkent)|layout-?base|dagre|__mehoCy|id=\"cy\"|--meho-graph-"
    r"|topology-graph(\.js|-data)|topology/(_graph_|graph\.html)|topology\.graph\b",
    re.IGNORECASE,
)


def _shipped_texts() -> dict[Path, str]:
    """Every text file of the package, and what is made from it or builds it."""
    package = _BACKEND / "src" / "meho_backplane"
    api = _BACKEND.parent / "cli"
    paths = [p for p in package.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    paths += [_BACKEND / "Dockerfile", _BACKEND.parent / "NOTICE"]
    paths += [api / "api" / "openapi.json", api / "internal" / "api" / "client.gen.go"]
    texts = {}
    for path in paths:
        try:
            texts[path] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:  # a font or a picture
            continue
    return texts


def test_nothing_is_left_of_the_old_topology_map() -> None:
    texts = _shipped_texts()
    for part in ("templates/topology/estate.html", "src/app/topology-estate.js", "VENDOR.md"):
        assert any(path.as_posix().endswith(part) for path in texts), f"{part} was not checked"
    found = [
        f"{path.relative_to(_BACKEND.parent)}: {match[0]}"
        for path, text in texts.items()
        for match in [_OLD_MAP.search(f"{path.name}\n{text}")]
        if match
    ]
    assert found == []


@pytest.mark.parametrize(
    "line",
    [
        '<script src="/ui/static/src/vendor/cytoscape.min.js" defer></script>',
        "layout-base.js",
        "coseBase",
        'cy.layout({name: "dagre"})',
        '<script src="/ui/static/src/app/topology-graph.js" defer></script>',
        'get_template("topology/graph.html")',
        "color: var(--meho-graph-vm)",
    ],
)
def test_the_check_for_the_old_map_can_fail(line: str) -> None:
    assert _OLD_MAP.search(line)
    # The connector for the graph of assets has a similar name. It stays.
    assert not _OLD_MAP.search("topology-graph-1.x")


def test_every_script_and_style_that_a_template_names_is_there() -> None:
    named = {
        name: path.name
        for path in templates_dir().rglob("*.html")
        for name in re.findall(
            r"""['"]/ui/static/src/([^'"{}?]+)['"]""", path.read_text(encoding="utf-8")
        )
    }
    assert {"app/topology-estate.js", "vendor/htmx.min.js"} <= named.keys()
    missing = {
        name: page for name, page in named.items() if not (static_src_dir() / name).is_file()
    }
    assert missing == {}


# --- The checks in the Dockerfile ---------------------------------------------


def _dockerfile_part(start: str, end: str) -> str:
    assert _DOCKERFILE.count(start) == 1
    return start + _DOCKERFILE.split(start)[1].split(end)[0] + end


_VENDOR_CHECK = _dockerfile_part("# Vendored files: each one", "\n)\n")
_CSS_CHECK = _dockerfile_part('CSS="${UI_SP}/static/dist/tailwind.css"', "\ndone\n")


def _run_check(script: str, ui: Path) -> subprocess.CompletedProcess[str]:
    # The build works in /tmp. Give each test its own folder instead.
    script = script.replace("/tmp/", f"{ui.parent}/")
    env = {**os.environ, "UI_SP": str(ui), "LC_ALL": "C"}
    return subprocess.run(
        ["sh", "-eu", "-c", script], env=env, capture_output=True, text=True, timeout=30
    )


def test_image_build_takes_the_committed_vendored_files(vendor_copy: Path) -> None:
    result = _run_check(_VENDOR_CHECK, vendor_copy.parents[2])
    assert result.returncode == 0, result.stderr
    assert "elk-worker.min.js: OK" in result.stdout


@pytest.mark.parametrize("case", ["changed", "missing", "no row", "no rows at all", "no manifest"])
def test_image_build_stops_on_a_bad_vendored_file(vendor_copy: Path, case: str) -> None:
    if case == "changed":
        _append(vendor_copy / "elk-worker.min.js", " ")
    elif case == "missing":
        (vendor_copy / "elk-worker.min.js").unlink()
    elif case == "no row":
        (vendor_copy / "new.js").write_text("1")
    elif case == "no rows at all":
        (vendor_copy / "VENDOR.md").write_text("# nothing\n")
    else:
        (vendor_copy / "VENDOR.md").unlink()
    assert _run_check(_VENDOR_CHECK, vendor_copy.parents[2]).returncode != 0


def _write_css(tmp_path: Path, selectors: tuple[str, ...], size: int) -> Path:
    css = tmp_path / "ui/static/dist/tailwind.css"
    css.parent.mkdir(parents=True)
    css.write_text(" ".join(selectors).ljust(size))
    return tmp_path / "ui"


def test_image_build_takes_css_with_every_selector_the_tests_name(tmp_path: Path) -> None:
    ui = _write_css(tmp_path, _REQUIRED_CSS_SELECTORS, _CSS_MIN_BYTES)
    result = _run_check(_CSS_CHECK, ui)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("left_out", _REQUIRED_CSS_SELECTORS)
def test_image_build_stops_when_a_css_selector_is_missing(tmp_path: Path, left_out: str) -> None:
    kept = tuple(s for s in _REQUIRED_CSS_SELECTORS if s != left_out)
    result = _run_check(_CSS_CHECK, _write_css(tmp_path, kept, _CSS_MIN_BYTES))
    assert result.returncode == 1
    assert "missing selector" in result.stderr


@pytest.mark.parametrize("size", [0, _CSS_MIN_BYTES - 1])
def test_image_build_stops_when_the_css_is_empty_or_too_small(tmp_path: Path, size: int) -> None:
    selectors = _REQUIRED_CSS_SELECTORS if size else ()
    assert _run_check(_CSS_CHECK, _write_css(tmp_path, selectors, size)).returncode == 1


# --- The layout worker --------------------------------------------------------

# Loads the worker the way a browser does: only ``self`` and ``postMessage``,
# no ``document``. Sends each message of argv[2], prints each answer.
_WORKER_DRIVER = r"""
const answers = [];
globalThis.self = globalThis;
globalThis.postMessage = (m) => answers.push(
  m.error ? { id: m.id, error: String(m.error.message ?? m.error) } : m);
(0, eval)(require("fs").readFileSync(process.argv[1], "utf8"));
for (const data of JSON.parse(process.argv[2])) self.onmessage({ data });
console.log(JSON.stringify(answers));
"""


def _ask_worker(*graphs: Any) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"id": 0, "cmd": "register", "algorithms": ["layered"]}]
    for number, graph in enumerate(graphs, start=1):
        messages.append(
            {"id": number, "cmd": "layout", "graph": graph, "layoutOptions": {}, "options": {}}
        )
    worker = str(_VENDOR / "elk-worker.min.js")
    result = subprocess.run(
        ["node", "-e", _WORKER_DRIVER, worker, json.dumps(messages)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    answers: list[dict[str, Any]] = json.loads(result.stdout)
    assert answers[0] == {"id": 0}
    return answers[1:]


def _graph(prefix: str) -> dict[str, Any]:
    return {
        "id": f"{prefix}-root",
        "layoutOptions": {"elk.algorithm": "layered"},
        "children": [{"id": f"{prefix}-{n}", "width": 200, "height": 52} for n in "ab"],
        "edges": [{"id": f"{prefix}-e", "sources": [f"{prefix}-a"], "targets": [f"{prefix}-b"]}],
    }


requires_node = pytest.mark.skipif(
    shutil.which("node") is None and os.environ.get("MEHO_REQUIRE_NODE") != "1",
    reason="node not on PATH (set MEHO_REQUIRE_NODE=1 to force)",
)


@requires_node
def test_worker_lays_out_a_graph_and_keeps_nothing_for_the_next_one() -> None:
    first, second = _ask_worker(_graph("tenant-one"), _graph("tenant-two"))
    left, right = first["data"]["children"]
    assert left["x"] + left["width"] <= right["x"]
    assert first["data"]["edges"][0]["sections"]
    assert "tenant-one" not in json.dumps(second)
    assert second["data"]["children"][1]["x"] == right["x"]


@requires_node
def test_worker_answers_bad_input_with_an_error_and_goes_on() -> None:
    missing_node = _graph("x")
    missing_node["edges"][0]["targets"] = ["not-there"]
    *bad, good = _ask_worker(None, {"children": 3}, missing_node, _graph("ok"))
    assert [sorted(answer) for answer in bad] == [["error", "id"]] * 3
    assert "not-there" in bad[2]["error"]
    assert good["data"]["width"] > 400


# --- The build script ---------------------------------------------------------


def test_build_pins_are_exact_and_the_same_everywhere() -> None:
    pins = json.loads((build_elk_worker.ESBUILD_PINS / "package.json").read_text())
    lock = json.loads((build_elk_worker.ESBUILD_PINS / "package-lock.json").read_text())
    assert set(pins["devDependencies"]) == {"esbuild"} and "dependencies" not in pins
    version = pins["devDependencies"]["esbuild"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    packages = {name: entry for name, entry in lock["packages"].items() if name}
    assert all("esbuild" in name and entry["integrity"] for name, entry in packages.items())
    assert {entry["version"] for entry in packages.values()} == {version}
    manifest = (_VENDOR / "VENDOR.md").read_text(encoding="utf-8")
    assert f"| elkjs (layout worker) | {build_elk_worker.ELKJS_VERSION} | EPL-2.0 |" in manifest
    assert f"esbuild {version} from the npm package" in manifest
    assert (_VENDOR / "elk-worker.min.js").read_text().startswith(build_elk_worker.NOTICE + "\n")


def test_a_changed_elkjs_package_stops_the_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran: list[str] = []

    def fake_run(*command: str, cwd: Path) -> None:
        ran.append(command[1])
        if command[1] == "pack":
            package = cwd / f"elkjs-{build_elk_worker.ELKJS_VERSION}.tgz"
            package.write_bytes(b"not the package we checked")

    monkeypatch.setattr(build_elk_worker, "_run", fake_run)
    with pytest.raises(RuntimeError, match="not the expected file"):
        build_elk_worker.build(tmp_path)
    assert ran == ["ci", "pack"]  # Nothing was unpacked or built.


@pytest.mark.parametrize(("committed", "code"), [(b"same", 0), (b"other", 1), (None, 1)])
def test_check_compares_and_never_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, committed: bytes | None, code: int
) -> None:
    worker = tmp_path / "elk-worker.min.js"
    if committed is not None:
        worker.write_bytes(committed)
    monkeypatch.setattr(build_elk_worker, "WORKER", worker)
    monkeypatch.setattr(build_elk_worker, "build", lambda work: b"same")
    assert build_elk_worker.main(["--check"]) == code
    assert (worker.read_bytes() if worker.exists() else None) == committed
