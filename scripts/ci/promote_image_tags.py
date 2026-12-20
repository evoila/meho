#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Promote a scanned OCI image digest to its release tags, moving ``:main`` forward only.

Used by ``.github/workflows/image.yml`` after the vulnerability scan passes.
Every non-``:main`` tag (``:sha-<commit>``, ``:vX.Y.Z``, ``:vX.Y.Z-rc.N``) is
always promoted to the scanned digest.

When the tag list includes ``<image>:main``, this script reads the commit SHA
currently published under ``<image>:main`` from its OCI image config label
``org.opencontainers.image.revision`` (without pulling any layers, via
``docker buildx imagetools inspect --format '{{json .Image}}'``) and checks git
ancestry:

- If ``<image>:main`` does not exist yet in the registry (not found / manifest
  unknown), ``:main`` is promoted.
- If the currently published commit is an ancestor of (or equal to) ``--commit``,
  ``:main`` moves forward to ``--digest``.
- If ``--commit`` is older than (or not a descendant of) the currently published
  commit, ``:main`` is left untouched and only the remaining tags (such as
  ``:sha-<commit>``) are promoted.
- On any unexpected inspection, parse, or git failure, the script fails closed
  (non-zero exit, no ``:main`` overwrite).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_REVISION_LABEL = "org.opencontainers.image.revision"
_NOT_FOUND_MARKERS = (
    "not found",
    "manifest unknown",
    "name unknown",
    "404",
)


class PromoteError(RuntimeError):
    """Fail-closed error raised when tag promotion cannot proceed safely."""


CommandRunner = Callable[[Sequence[str], Path | None], subprocess.CompletedProcess[str]]


def _default_run(
    cmd: Sequence[str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def extract_revision_from_image_json(raw_json: str) -> str:
    """Return the single 40-char commit SHA from ``imagetools inspect --format '{{json .Image}}'``.

    Supports both a multi-arch platform map (``{"linux/amd64": {"config": {"Labels": ...}}, ...}``)
    and a single-arch image config object (``{"config": {"Labels": ...}}``).
    Fails closed if JSON is malformed, no revision label is present, any platform
    has a missing/invalid revision, or platforms disagree.
    """
    try:
        data: Any = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise PromoteError(f"failed to parse imagetools inspect JSON: {exc}") from exc

    if not isinstance(data, dict) or not data:
        raise PromoteError(
            "imagetools inspect returned an empty or non-object image payload"
        )

    revisions: set[str] = set()
    if "config" in data and isinstance(data["config"], dict):
        candidates: list[tuple[str, Any]] = [("single", data)]
    else:
        candidates = list(data.items())

    for platform_name, entry in candidates:
        if not isinstance(entry, dict):
            raise PromoteError(f"unexpected image entry for platform {platform_name!r}")
        cfg = entry.get("config")
        if not isinstance(cfg, dict):
            raise PromoteError(f"missing config object for platform {platform_name!r}")
        labels = cfg.get("Labels")
        if not isinstance(labels, dict):
            raise PromoteError(f"missing Labels map for platform {platform_name!r}")
        rev = labels.get(_REVISION_LABEL)
        if not isinstance(rev, str) or not _SHA_RE.match(rev):
            raise PromoteError(
                f"invalid or missing {_REVISION_LABEL!r} on platform {platform_name!r}: {rev!r}"
            )
        revisions.add(rev)

    if len(revisions) != 1:
        raise PromoteError(
            f"platforms on :main disagree on {_REVISION_LABEL}: {sorted(revisions)}"
        )
    return next(iter(revisions))


def inspect_published_revision(
    tag_ref: str,
    *,
    run: CommandRunner = _default_run,
) -> str | None:
    """Inspect ``tag_ref`` without pulling blobs; return 40-char SHA or ``None`` if absent."""
    proc = run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            tag_ref,
            "--format",
            "{{json .Image}}",
        ],
        None,
    )
    if proc.returncode != 0:
        combined = f"{proc.stderr}\n{proc.stdout}".lower()
        if any(marker in combined for marker in _NOT_FOUND_MARKERS):
            return None
        raise PromoteError(
            f"failed to inspect existing {tag_ref} (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    return extract_revision_from_image_json(proc.stdout)


def _git_commit_exists(sha: str, repo_dir: Path, run: CommandRunner) -> bool:
    proc = run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], repo_dir)
    return proc.returncode == 0


def is_descendant_commit(
    existing_sha: str,
    candidate_sha: str,
    *,
    repo_dir: Path,
    remote: str = "origin",
    branch: str = "main",
    run: CommandRunner = _default_run,
) -> bool:
    """Return True iff ``existing_sha`` is an ancestor of (or equal to) ``candidate_sha``.

    When ``existing_sha`` is not yet in the local clone (e.g. a newer merge finished
    building after this workflow checked out), fetches ``<remote> <branch>`` once.
    Fails closed if git fetch or merge-base encounters an unexpected error.
    """
    if existing_sha == candidate_sha:
        return True

    if not _git_commit_exists(candidate_sha, repo_dir, run):
        raise PromoteError(
            f"candidate commit {candidate_sha} is not present in local git repo"
        )

    if not _git_commit_exists(existing_sha, repo_dir, run):
        fetch = run(["git", "fetch", "--no-tags", remote, branch], repo_dir)
        if fetch.returncode != 0:
            raise PromoteError(
                f"git fetch {remote} {branch} failed while checking :main ancestry "
                f"(exit {fetch.returncode}): {(fetch.stderr or fetch.stdout).strip()}"
            )
        if not _git_commit_exists(existing_sha, repo_dir, run):
            return False

    proc = run(
        ["git", "merge-base", "--is-ancestor", existing_sha, candidate_sha], repo_dir
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise PromoteError(
        f"git merge-base --is-ancestor failed (exit {proc.returncode}): "
        f"{(proc.stderr or proc.stdout).strip()}"
    )


def select_tags_to_promote(
    *,
    image: str,
    commit: str,
    tags: Sequence[str],
    repo_dir: Path,
    remote: str = "origin",
    branch: str = "main",
    run: CommandRunner = _default_run,
) -> tuple[list[str], str]:
    """Filter ``tags`` so ``<image>:main`` only moves forward.

    Returns ``(selected_tags, reason_message)``.
    """
    if not _SHA_RE.match(commit):
        raise PromoteError(f"invalid 40-char git commit SHA: {commit!r}")

    cleaned = [t.strip() for t in tags if t and t.strip()]
    if not cleaned:
        raise PromoteError("metadata produced no tags to promote")

    main_tag = f"{image}:main"
    if main_tag not in cleaned:
        return cleaned, "no :main alias in tag list; promoting all tags"

    existing_sha = inspect_published_revision(main_tag, run=run)
    if existing_sha is None:
        return cleaned, f"{main_tag} does not exist yet; promoting :main to {commit}"

    if is_descendant_commit(
        existing_sha,
        commit,
        repo_dir=repo_dir,
        remote=remote,
        branch=branch,
        run=run,
    ):
        return (
            cleaned,
            f"moving {main_tag} forward: {existing_sha[:12]} -> {commit[:12]}",
        )

    kept = [t for t in cleaned if t != main_tag]
    if not kept:
        raise PromoteError(
            f"skipping {main_tag} (already at {existing_sha[:12]}, not an ancestor of "
            f"{commit[:12]}) left no tags to promote"
        )
    return (
        kept,
        (
            f"keeping {main_tag} at {existing_sha[:12]} (not an ancestor of {commit[:12]}); "
            f"promoting only {', '.join(kept)}"
        ),
    )


def promote_digest(
    *,
    image: str,
    digest: str,
    commit: str,
    tags: Sequence[str],
    repo_dir: Path,
    remote: str = "origin",
    branch: str = "main",
    run: CommandRunner = _default_run,
) -> list[str]:
    """Promote ``image@digest`` to the safe subset of ``tags`` and return promoted tags."""
    if not _DIGEST_RE.match(digest):
        raise PromoteError(f"invalid sha256 manifest digest: {digest!r}")

    selected, message = select_tags_to_promote(
        image=image,
        commit=commit,
        tags=tags,
        repo_dir=repo_dir,
        remote=remote,
        branch=branch,
        run=run,
    )
    print(message)
    cmd = ["docker", "buildx", "imagetools", "create"]
    for tag in selected:
        cmd.extend(["--tag", tag])
    cmd.append(f"{image}@{digest}")
    print(f"Promoting {image}@{digest} -> {' '.join(selected)}")
    proc = run(cmd, repo_dir)
    if proc.returncode != 0:
        raise PromoteError(
            f"docker buildx imagetools create failed (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    return selected


def parse_tags_json(raw: str) -> list[str]:
    """Parse ``DOCKER_METADATA_OUTPUT_JSON`` and return its non-empty ``tags`` list."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PromoteError(f"invalid DOCKER_METADATA_OUTPUT_JSON: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("tags"), list):
        raise PromoteError("DOCKER_METADATA_OUTPUT_JSON missing 'tags' list")
    tags = [t for t in payload["tags"] if isinstance(t, str) and t.strip()]
    if not tags:
        raise PromoteError("DOCKER_METADATA_OUTPUT_JSON has empty 'tags' list")
    return tags


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--image", required=True, help="Repository name, e.g. ghcr.io/evoila/meho"
    )
    parser.add_argument(
        "--digest", required=True, help="Approved manifest digest (sha256:...)"
    )
    parser.add_argument(
        "--commit", required=True, help="40-char git commit SHA being promoted"
    )
    parser.add_argument(
        "--tags-json",
        required=True,
        help="Raw JSON string from docker/metadata-action (DOCKER_METADATA_OUTPUT_JSON)",
    )
    parser.add_argument(
        "--repo-dir", type=Path, default=Path("."), help="Git repository directory"
    )
    parser.add_argument(
        "--remote", default="origin", help="Git remote for ancestry fetch"
    )
    parser.add_argument(
        "--branch", default="main", help="Git branch for ancestry fetch"
    )
    args = parser.parse_args(argv)

    try:
        tags = parse_tags_json(args.tags_json)
        promote_digest(
            image=args.image,
            digest=args.digest,
            commit=args.commit,
            tags=tags,
            repo_dir=args.repo_dir,
            remote=args.remote,
            branch=args.branch,
        )
    except PromoteError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
