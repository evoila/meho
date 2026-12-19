# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The scanner image uses the same Python base image as the backend image.

``.oss-scanner/Dockerfile`` builds the image that the open-source security
scanner tests in. It must run the same Python as the production image, so
its ``FROM python:...@sha256:...`` line pins the same tag and digest as
every Python ``FROM`` line of ``backend/Dockerfile``. No CI job builds the
scanner image, so this test is the only place that sees a difference.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "backend" / "Dockerfile"
_SCANNER = _REPO / ".oss-scanner" / "Dockerfile"

#: A ``FROM`` line of the Python base image, with an optional
#: ``--platform=...`` and an optional ``AS name``. The group is the image
#: with its tag and digest.
_PYTHON_FROM = re.compile(
    r"^FROM\s+(?:--platform=\S+\s+)?(python:\S+)(?:\s+AS\s+\S+)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_PINNED = re.compile(r"^python:[^@\s]+@sha256:[0-9a-f]{64}$")


def python_base_image(text: str, name: str) -> str:
    """The one pinned Python base image of a Dockerfile.

    Raises :class:`AssertionError` when the file has no Python ``FROM`` line,
    when a line has no digest, or when two lines pin different images.
    """
    images: set[str] = set(_PYTHON_FROM.findall(text))
    assert images, f"{name} has no FROM line with a python image"
    unpinned = sorted(image for image in images if not _PINNED.match(image))
    assert not unpinned, f"{name} has a python image without a sha256 digest: {unpinned}"
    assert len(images) == 1, f"{name} pins more than one python image: {sorted(images)}"
    return images.pop()


def check_same_base_image(backend: str, scanner: str) -> None:
    """Fail when the scanner image does not pin the backend's Python base image."""
    wanted = python_base_image(backend, "backend/Dockerfile")
    found = python_base_image(scanner, ".oss-scanner/Dockerfile")
    assert found == wanted, (
        f".oss-scanner/Dockerfile pins {found}, but backend/Dockerfile pins {wanted}. "
        "Change the FROM line of .oss-scanner/Dockerfile to the image of backend/Dockerfile."
    )


def test_the_scanner_pins_the_backend_python_image() -> None:
    check_same_base_image(
        _BACKEND.read_text(encoding="utf-8"), _SCANNER.read_text(encoding="utf-8")
    )


_DIGEST_A = "a" * 64
_DIGEST_B = "b" * 64
_BACKEND_TEXT = (
    f"FROM --platform=$BUILDPLATFORM python:3.14-slim@sha256:{_DIGEST_A} AS wheelbuilder\n"
    f"FROM python:3.14-slim@sha256:{_DIGEST_A} AS runtime\n"
)


def test_the_same_pin_passes() -> None:
    check_same_base_image(_BACKEND_TEXT, f"FROM python:3.14-slim@sha256:{_DIGEST_A}\n")


@pytest.mark.parametrize(
    "scanner",
    [
        pytest.param(f"FROM python:3.14-slim@sha256:{_DIGEST_B}\n", id="other digest"),
        pytest.param(f"FROM python:3.13-slim@sha256:{_DIGEST_A}\n", id="other tag"),
    ],
)
def test_a_scanner_pin_changed_alone_fails_and_names_the_file(scanner: str) -> None:
    with pytest.raises(AssertionError, match=r"Change the FROM line of \.oss-scanner/Dockerfile"):
        check_same_base_image(_BACKEND_TEXT, scanner)


def test_a_backend_pin_changed_alone_fails() -> None:
    backend = _BACKEND_TEXT.replace(_DIGEST_A, _DIGEST_B)
    with pytest.raises(AssertionError, match="but backend/Dockerfile pins"):
        check_same_base_image(backend, f"FROM python:3.14-slim@sha256:{_DIGEST_A}\n")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param("", "no FROM line", id="empty file"),
        pytest.param("FROM debian:trixie-slim\n", "no FROM line", id="no python image"),
        pytest.param("FROM python:3.14-slim\n", "without a sha256 digest", id="tag only"),
        pytest.param("FROM python:3.14-slim@sha256:abc\n", "without a sha256 digest", id="short"),
        pytest.param(
            f"FROM python:3.14-slim@sha256:{_DIGEST_A} AS a\n"
            f"FROM python:3.14-slim@sha256:{_DIGEST_B} AS b\n",
            "more than one python image",
            id="two pins in one file",
        ),
    ],
)
def test_a_file_without_one_clear_pin_fails(text: str, message: str) -> None:
    with pytest.raises(AssertionError, match=message):
        python_base_image(text, "a Dockerfile")
