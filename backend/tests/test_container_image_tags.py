# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The image name helpers of the container tests, and the k3s node image warning. Need no Docker."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.integration._image_tags import image_without_registry, major_of_image


@pytest.mark.parametrize(
    ("image", "major"),
    [
        ("postgres:17-alpine", "17"),
        ("mongo:8", "8"),
        ("registry.example:5000/postgres:18-alpine", "18"),
        ("registry.example:5000/library/mongo:7.0.14", "7"),
        ("mongo:8@sha256:0123abcd", "8"),
        ("registry.example:5000/mongo", None),
        ("registry.example:5000/mongo@sha256:0123abcd", None),
        ("postgres:latest", None),
        ("postgres", None),
    ],
)
def test_major_of_image(image: str, major: str | None) -> None:
    assert major_of_image(image) == major


@pytest.mark.parametrize(
    ("image", "name"),
    [
        ("registry.example:5000/library/mongo:7", "mongo:7"),
        ("mongo:7", "mongo:7"),
        ("registry.example:5000/mongo@sha256:0123abcd", "mongo@sha256:0123abcd"),
    ],
)
def test_image_without_registry(image: str, name: str) -> None:
    assert image_without_registry(image) == name


class _ImportResult:
    exit_code = 1
    output = (
        b"ctr: failed to resolve registry.example.invalid/rancher/mirrored-pause:3.6: "
        b"registry.example.invalid: no such host\n"
    )


class _Node:
    def put_archive(self, path: str, data: bytes) -> None:
        pass

    def exec_run(self, cmd: list[str]) -> _ImportResult:
        return _ImportResult()


class _Images:
    def pull(self, image: str) -> None:
        pass


class _Api:
    def get_image(self, image: str) -> list[bytes]:
        return [b"saved image"]


class _Client:
    images = _Images()
    api = _Api()


class _K3sNode:
    def get_docker_client(self) -> SimpleNamespace:
        return SimpleNamespace(client=_Client())

    def get_wrapped_container(self) -> _Node:
        return _Node()


def test_the_k3s_import_warning_gives_the_short_image_name_and_the_exit_code() -> None:
    from tests.integration._k3s_node_images import load_into_node

    with pytest.warns(UserWarning) as record:
        load_into_node(_K3sNode(), ["registry.example.invalid/rancher/mirrored-pause:3.6"])

    messages = [str(w.message) for w in record]
    assert messages == ["k3s node image import failed: mirrored-pause:3.6 (exit code 1)"]
