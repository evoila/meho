# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for forward-only :main image tag promotion (scripts/ci/promote_image_tags.py)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "ci" / "promote_image_tags.py"
_IMAGE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "image.yml"
_GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_IMAGE = "ghcr.io/evoila/meho"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("promote_image_tags", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_MOD = _load_module()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=_GIT_ENV, capture_output=True, text=True, check=True
    ).stdout.strip()


def _image_json(rev_amd64: str, rev_arm64: str | None = None) -> str:
    rev2 = rev_amd64 if rev_arm64 is None else rev_arm64
    return json.dumps(
        {
            "linux/amd64": {"config": {"Labels": {"org.opencontainers.image.revision": rev_amd64}}},
            "linux/arm64": {"config": {"Labels": {"org.opencontainers.image.revision": rev2}}},
        }
    )


class _FakeRegistry:
    """In-memory tag->(digest, revision) registry backed by a real git runner."""

    def __init__(
        self,
        *,
        raw_error: tuple[int, str] | None = None,
        config_error: tuple[int, str] | None = None,
    ) -> None:
        self.tags: dict[str, tuple[str, str]] = {}
        self.inspect_calls: list[list[str]] = []
        self.create_calls: list[list[str]] = []
        self.raw_error = raw_error
        self.config_error = config_error
        self.create_error: tuple[int, str] | None = None
        self.digest_revisions: dict[str, str] = {}

    def set_tag(self, tag: str, digest: str, rev: str) -> None:
        self.tags[tag] = (digest, rev)
        self.digest_revisions[digest] = rev

    def run(self, cmd: Sequence[str], cwd: Path | None) -> subprocess.CompletedProcess[str]:
        args = list(cmd)
        if args[:4] == ["docker", "buildx", "imagetools", "inspect"]:
            self.inspect_calls.append(args)
            if "--raw" in args:
                if self.raw_error is not None:
                    rc, err = self.raw_error
                    return subprocess.CompletedProcess(args, rc, "", err)
                ref = args[args.index("--raw") + 1]
                if ref not in self.tags:
                    return subprocess.CompletedProcess(
                        args, 1, "", f"ERROR: {ref}: manifest unknown"
                    )
                return subprocess.CompletedProcess(args, 0, '{"schemaVersion": 2}', "")

            if self.config_error is not None:
                rc, err = self.config_error
                return subprocess.CompletedProcess(args, rc, "", err)
            ref = args[4]
            if ref not in self.tags:
                return subprocess.CompletedProcess(args, 1, "", f"ERROR: {ref}: manifest unknown")
            _, rev = self.tags[ref]
            return subprocess.CompletedProcess(args, 0, _image_json(rev), "")

        if args[:4] == ["docker", "buildx", "imagetools", "create"]:
            self.create_calls.append(args)
            if self.create_error is not None:
                rc, err = self.create_error
                return subprocess.CompletedProcess(args, rc, "", err)
            source = args[-1]
            digest = source.split("@", 1)[1]
            rev = self.digest_revisions[digest]
            for i, tok in enumerate(args):
                if tok == "--tag":
                    self.tags[args[i + 1]] = (digest, rev)
            return subprocess.CompletedProcess(args, 0, "ok\n", "")

        return subprocess.run(args, cwd=cwd, env=_GIT_ENV, capture_output=True, text=True)


@pytest.fixture
def git_repo(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """Create bare origin + checkout with commits a -> b -> c and side branch d."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.name", "test")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "remote", "add", "origin", str(origin))

    shas: dict[str, str] = {}
    for name in ("a", "b", "c"):
        (work / f"{name}.txt").write_text(f"{name}\n")
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", name)
        shas[name] = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", "main")

    # Side branch off commit a (not an ancestor or descendant of b/c).
    _git(work, "checkout", "-q", "-b", "side", shas["a"])
    (work / "d.txt").write_text("d\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "d")
    shas["d"] = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "main")
    return origin, work, shas


def test_out_of_order_runs_keep_main_on_newer_commit(
    git_repo: tuple[Path, Path, dict[str, str]],
) -> None:
    _, work, shas = git_repo
    reg = _FakeRegistry()
    reg.digest_revisions[_DIGEST_A] = shas["a"]
    reg.digest_revisions[_DIGEST_B] = shas["b"]

    # Newer commit b finishes first on an empty registry.
    promoted_b = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_B,
        commit=shas["b"],
        tags=[f"{_IMAGE}:sha-{shas['b']}", f"{_IMAGE}:main"],
        repo_dir=work,
        run=reg.run,
    )
    assert promoted_b == [f"{_IMAGE}:sha-{shas['b']}", f"{_IMAGE}:main"]
    assert reg.tags[f"{_IMAGE}:main"] == (_DIGEST_B, shas["b"])

    # Older commit a finishes second: publishes :sha-a, leaves :main on b.
    promoted_a = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_A,
        commit=shas["a"],
        tags=[f"{_IMAGE}:sha-{shas['a']}", f"{_IMAGE}:main"],
        repo_dir=work,
        run=reg.run,
    )
    assert promoted_a == [f"{_IMAGE}:sha-{shas['a']}"]
    assert reg.tags[f"{_IMAGE}:sha-{shas['a']}"] == (_DIGEST_A, shas["a"])
    assert reg.tags[f"{_IMAGE}:main"] == (_DIGEST_B, shas["b"])


def test_only_main_mode_skips_create_for_older_commit(
    git_repo: tuple[Path, Path, dict[str, str]],
) -> None:
    _, work, shas = git_repo
    reg = _FakeRegistry()
    reg.set_tag(f"{_IMAGE}:main", _DIGEST_B, shas["b"])
    reg.digest_revisions[_DIGEST_A] = shas["a"]

    promoted = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_A,
        commit=shas["a"],
        tags=[f"{_IMAGE}:main"],
        repo_dir=work,
        run=reg.run,
    )
    assert promoted == []
    assert reg.create_calls == []
    assert reg.tags[f"{_IMAGE}:main"] == (_DIGEST_B, shas["b"])


def test_out_of_order_old_clone_fetches_newer_commit_before_deciding(
    tmp_path: Path, git_repo: tuple[Path, Path, dict[str, str]]
) -> None:
    origin, _work, shas = git_repo
    # Simulate an older workflow checkout that only knew commit a at build start.
    old_clone = tmp_path / "old-clone"
    _git(tmp_path, "clone", "-q", "--single-branch", "-b", "main", str(origin), str(old_clone))
    _git(old_clone, "reset", "--hard", "-q", shas["a"])
    _git(old_clone, "update-ref", "refs/remotes/origin/main", shas["a"])
    _git(old_clone, "reflog", "expire", "--expire=now", "--all")
    _git(old_clone, "gc", "--prune=now", "-q")

    reg = _FakeRegistry()
    reg.set_tag(f"{_IMAGE}:main", _DIGEST_B, shas["b"])
    reg.digest_revisions[_DIGEST_A] = shas["a"]

    promoted = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_A,
        commit=shas["a"],
        tags=[f"{_IMAGE}:sha-{shas['a']}", f"{_IMAGE}:main"],
        repo_dir=old_clone,
        run=reg.run,
    )
    assert promoted == [f"{_IMAGE}:sha-{shas['a']}"]
    assert reg.tags[f"{_IMAGE}:main"] == (_DIGEST_B, shas["b"])


def test_shallow_clone_unshallows_for_forward_promotion(
    tmp_path: Path, git_repo: tuple[Path, Path, dict[str, str]]
) -> None:
    origin, _work, shas = git_repo
    shallow_clone = tmp_path / "shallow"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--depth",
        "1",
        "--no-local",
        f"file://{origin}",
        str(shallow_clone),
    )
    assert _git(shallow_clone, "rev-parse", "--is-shallow-repository") == "true"

    reg = _FakeRegistry()
    reg.set_tag(f"{_IMAGE}:main", _DIGEST_A, shas["a"])
    reg.digest_revisions[_DIGEST_B] = shas["c"]

    promoted = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_B,
        commit=shas["c"],
        tags=[f"{_IMAGE}:main"],
        repo_dir=shallow_clone,
        run=reg.run,
    )
    assert promoted == [f"{_IMAGE}:main"]
    assert reg.tags[f"{_IMAGE}:main"] == (_DIGEST_B, shas["c"])


def test_forward_commit_and_idempotent_rerun_move_main(
    git_repo: tuple[Path, Path, dict[str, str]],
) -> None:
    _, work, shas = git_repo
    reg = _FakeRegistry()
    reg.set_tag(f"{_IMAGE}:main", _DIGEST_A, shas["a"])
    reg.digest_revisions[_DIGEST_B] = shas["b"]

    promoted = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_B,
        commit=shas["b"],
        tags=[f"{_IMAGE}:sha-{shas['b']}", f"{_IMAGE}:main"],
        repo_dir=work,
        run=reg.run,
    )
    assert promoted == [f"{_IMAGE}:sha-{shas['b']}", f"{_IMAGE}:main"]
    assert reg.tags[f"{_IMAGE}:main"] == (_DIGEST_B, shas["b"])

    promoted_again = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_B,
        commit=shas["b"],
        tags=[f"{_IMAGE}:sha-{shas['b']}", f"{_IMAGE}:main"],
        repo_dir=work,
        run=reg.run,
    )
    assert promoted_again == [f"{_IMAGE}:sha-{shas['b']}", f"{_IMAGE}:main"]


def test_diverged_commit_does_not_move_main(
    git_repo: tuple[Path, Path, dict[str, str]],
) -> None:
    _, work, shas = git_repo
    reg = _FakeRegistry()
    reg.set_tag(f"{_IMAGE}:main", _DIGEST_B, shas["b"])
    reg.digest_revisions[_DIGEST_A] = shas["d"]

    promoted = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_A,
        commit=shas["d"],
        tags=[f"{_IMAGE}:sha-{shas['d']}", f"{_IMAGE}:main"],
        repo_dir=work,
        run=reg.run,
    )
    assert promoted == [f"{_IMAGE}:sha-{shas['d']}"]
    assert reg.tags[f"{_IMAGE}:main"] == (_DIGEST_B, shas["b"])


def test_release_tag_push_without_main_skips_inspection(
    git_repo: tuple[Path, Path, dict[str, str]],
) -> None:
    _, work, shas = git_repo
    reg = _FakeRegistry(raw_error=(1, "500 internal server error"))
    reg.digest_revisions[_DIGEST_B] = shas["b"]

    promoted = _MOD.promote_digest(
        image=_IMAGE,
        digest=_DIGEST_B,
        commit=shas["b"],
        tags=[f"{_IMAGE}:sha-{shas['b']}", f"{_IMAGE}:v1.0.0"],
        repo_dir=work,
        run=reg.run,
    )
    assert promoted == [f"{_IMAGE}:sha-{shas['b']}", f"{_IMAGE}:v1.0.0"]
    assert reg.inspect_calls == []


def test_fail_closed_on_registry_proxy_404_config_404_or_label_errors(
    git_repo: tuple[Path, Path, dict[str, str]],
) -> None:
    _, work, shas = git_repo

    # 503 during raw manifest check fails closed.
    reg_503 = _FakeRegistry(raw_error=(1, "503 service unavailable"))
    reg_503.digest_revisions[_DIGEST_B] = shas["b"]
    with pytest.raises(_MOD.PromoteError, match="failed to inspect manifest"):
        _MOD.promote_digest(
            image=_IMAGE,
            digest=_DIGEST_B,
            commit=shas["b"],
            tags=[f"{_IMAGE}:main"],
            repo_dir=work,
            run=reg_503.run,
        )
    assert reg_503.create_calls == []

    # Generic intermediary 404 / "not found" without manifest unknown fails closed.
    reg_proxy = _FakeRegistry(raw_error=(1, "HTTP 404 not found from gateway"))
    with pytest.raises(_MOD.PromoteError, match="failed to inspect manifest"):
        _MOD.promote_digest(
            image=_IMAGE,
            digest=_DIGEST_B,
            commit=shas["b"],
            tags=[f"{_IMAGE}:main"],
            repo_dir=work,
            run=reg_proxy.run,
        )
    assert reg_proxy.create_calls == []

    # Manifest exists (--raw succeeds), but config blob fetch returns 404 -> fails closed!
    reg_blob_404 = _FakeRegistry(config_error=(1, "blob sha256:deadbeef: not found (404)"))
    reg_blob_404.set_tag(f"{_IMAGE}:main", _DIGEST_B, shas["b"])
    with pytest.raises(_MOD.PromoteError, match="config inspection failed"):
        _MOD.promote_digest(
            image=_IMAGE,
            digest=_DIGEST_A,
            commit=shas["a"],
            tags=[f"{_IMAGE}:main"],
            repo_dir=work,
            run=reg_blob_404.run,
        )
    assert reg_blob_404.create_calls == []
    assert reg_blob_404.tags[f"{_IMAGE}:main"] == (_DIGEST_B, shas["b"])

    # Platform revision mismatch, missing revision, malformed JSON, bad inputs all fail closed.
    with pytest.raises(_MOD.PromoteError, match="disagree"):
        _MOD.extract_revision_from_image_json(_image_json(shas["a"], shas["b"]))
    with pytest.raises(_MOD.PromoteError, match="invalid or missing"):
        _MOD.extract_revision_from_image_json(
            json.dumps({"linux/amd64": {"config": {"Labels": {}}}})
        )
    with pytest.raises(_MOD.PromoteError, match="failed to parse"):
        _MOD.extract_revision_from_image_json("{not-json")
    with pytest.raises(_MOD.PromoteError, match="invalid sha256"):
        _MOD.promote_digest(
            image=_IMAGE,
            digest="sha256:short",
            commit=shas["b"],
            tags=[f"{_IMAGE}:main"],
            repo_dir=work,
            run=reg_503.run,
        )
    with pytest.raises(_MOD.PromoteError, match="invalid 40-char"):
        _MOD.select_tags_to_promote(
            image=_IMAGE,
            commit="not-a-sha",
            tags=[f"{_IMAGE}:main"],
            repo_dir=work,
            run=reg_503.run,
        )
    with pytest.raises(_MOD.PromoteError, match="empty 'tags'"):
        _MOD.parse_tags_json(json.dumps({"tags": []}))


def test_image_workflow_wires_serialized_promote_main_job() -> None:
    text = _IMAGE_WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/ci/promote_image_tags.py" in text
    assert "--skip-main" in text
    assert "--only-main" in text
    assert "promote-main:" in text
    assert "group: image-promote-main" in text
    assert "cancel-in-progress: false" in text
    assert "fetch-depth: 0" in text
    assert "&& 0 || 1" not in text
