# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The test model cache starts as a copy of a filled cache (#7718).

Without the copy, each test worker downloaded the embedding model from
HuggingFace in the setup of its first app test, and on busy CI runners
that download alone ran past the 180 s test limit.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.conftest import _copy_model_cache_seed, _shared_model_cache_dir

_REPO = "models--Qdrant--bge-small-en-v1.5-onnx-Q"


def _hf_style_cache(root: Path) -> None:
    """A cache in the HuggingFace layout: the snapshot links to its blob."""
    blobs = root / _REPO / "blobs"
    snapshot = root / _REPO / "snapshots" / "abc123"
    blobs.mkdir(parents=True)
    snapshot.mkdir(parents=True)
    (blobs / "deadbeef").write_bytes(b"onnx bytes")
    os.symlink("../../blobs/deadbeef", snapshot / "model_optimized.onnx")


def test_copy_keeps_the_model_file_readable_in_the_copy(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    _hf_style_cache(seed)
    copy = tmp_path / "copy"
    copy.mkdir()

    _copy_model_cache_seed(str(seed), copy)

    model = copy / _REPO / "snapshots" / "abc123" / "model_optimized.onnx"
    assert model.is_symlink()
    assert model.read_bytes() == b"onnx bytes"
    # The link points into the copy, so the copy works without the seed.
    assert model.resolve().is_relative_to(copy.resolve())


def test_worker_cache_dir_starts_as_a_copy_of_the_seed(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = tmp_path / "seed"
    _hf_style_cache(seed)
    monkeypatch.setenv("MEHO_TEST_MODEL_CACHE_SEED", str(seed))
    worker_fixture: Callable[[pytest.TempPathFactory], str] = _shared_model_cache_dir.__wrapped__

    cache_dir = Path(worker_fixture(tmp_path_factory))

    model = cache_dir / _REPO / "snapshots" / "abc123" / "model_optimized.onnx"
    assert model.read_bytes() == b"onnx bytes"
    assert cache_dir != seed


@pytest.mark.parametrize("make_seed", [False, True], ids=["missing", "empty"])
def test_seed_that_is_not_a_filled_cache_stops_the_run(tmp_path: Path, make_seed: bool) -> None:
    seed = tmp_path / "seed"
    if make_seed:
        seed.mkdir()
    copy = tmp_path / "copy"
    copy.mkdir()

    with pytest.raises(pytest.fail.Exception, match="is not a filled model cache"):
        _copy_model_cache_seed(str(seed), copy)

    assert not any(copy.iterdir())
