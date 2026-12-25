# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The data and the pinned download of the topology map benchmark.

The benchmark itself (:mod:`scripts.topology_canvas`) needs npm and a browser
and runs by hand. These tests need neither.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from scripts.topology_canvas import build
from scripts.topology_canvas.scenes import SCENES, Scene, build_scene

from tests.fixtures.topology_estate_10k import Estate, build_estate


@pytest.fixture(scope="module")
def estate() -> Estate:
    return build_estate(uuid.UUID("11111111-1111-1111-1111-111111111111"))


@pytest.fixture(scope="module")
def second_estate() -> Estate:
    return build_estate(uuid.UUID("22222222-2222-2222-2222-222222222222"))


def _depth(scene: Scene) -> int:
    parent = {n["id"]: n["parent"] for n in scene["nodes"]}

    def boxes(node_id: str) -> int:
        above = parent[node_id]
        return 1 + (boxes(above) if above else 0)

    return max(map(boxes, parent))


@pytest.mark.parametrize(
    ("name", "nodes", "edges", "depth"),
    [("flat", 150, 138, 1), ("dense", 200, 1900, 1), ("nested", 250, 588, 5)],
)
def test_scene_has_the_size_the_report_names(
    estate: Estate, name: str, nodes: int, edges: int, depth: int
) -> None:
    scene = build_scene(estate, name)
    assert (len(scene["nodes"]), len(scene["edges"]), _depth(scene)) == (nodes, edges, depth)


@pytest.mark.parametrize("name", SCENES)
def test_scene_is_closed_and_holds_only_the_listed_fields(estate: Estate, name: str) -> None:
    scene = build_scene(estate, name)
    ids = {n["id"] for n in scene["nodes"]}
    assert len(ids) == len(scene["nodes"])
    assert {end for e in scene["edges"] for end in (e["from"], e["to"])} <= ids
    assert {n["parent"] for n in scene["nodes"]} <= ids | {None}
    assert {key for n in scene["nodes"] for key in n} == {"id", "name", "kind", "health", "parent"}
    assert {key for e in scene["edges"] for key in e} == {"id", "from", "to", "kind"}


@pytest.mark.parametrize("name", SCENES)
def test_second_tenant_gets_the_same_picture_with_none_of_the_first_ones_rows(
    estate: Estate, second_estate: Estate, name: str
) -> None:
    ours, theirs = build_scene(estate, name), build_scene(second_estate, name)
    assert sorted(n["name"] for n in ours["nodes"]) == sorted(n["name"] for n in theirs["nodes"])
    for part in ("nodes", "edges"):
        assert not {row["id"] for row in ours[part]} & {row["id"] for row in theirs[part]}


def test_unknown_scene_raises_and_an_empty_estate_is_empty(estate: Estate) -> None:
    with pytest.raises(KeyError):
        build_scene(estate, "everything")
    empty = Estate(uuid.UUID("33333333-3333-3333-3333-333333333333"))
    assert build_scene(empty, "dense")["nodes"] == []


def test_a_changed_elkjs_package_stops_the_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran: list[str] = []

    def fake_run(*command: str, cwd: Path) -> None:
        ran.append(command[1])
        if command[1] == "pack":
            (cwd / "elkjs-0.12.2.tgz").write_bytes(b"not the package we checked")

    monkeypatch.setattr(build, "_run", fake_run)
    with pytest.raises(RuntimeError, match="not the expected file"):
        build.build_candidates(tmp_path)
    assert ran == ["ci", "pack"]  # Nothing was unpacked or built.
