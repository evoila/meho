# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Write the image list of a release, for an install with no internet.

The chart's ``images.txt`` lists every image but MEHO's own, because the
chart is packaged before the digest of the MEHO image is known. This script
adds that image, so one file holds everything a customer copies into their
own registry. The release job (``.github/workflows/security-sheet.yml``)
attaches the result to the GitHub Release as ``meho-images-<tag>.txt``.

Each line is ``<image>@<digest> <path in your registry>:<tag>``, the format
of ``images.txt``.

A line of another form, an empty list, or two lines with the same place in
the registry stops the script with exit code 2, and it writes no file: a
short list would be noticed only on install day, at a site with no internet.

Usage::

    python3 scripts/release/image_list.py --chart-images images.txt \\
        --tag v1.0.0 --digest sha256:... --out meho-images-v1.0.0.txt
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

MEHO_IMAGE = "ghcr.io/evoila/meho"
MEHO_PATH = "evoila/meho"

_TAG = re.compile(r"v\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_LINE = re.compile(
    r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}"
    r" (?P<place>[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})"
)


class InputError(Exception):
    """The input is missing or has the wrong shape; the script exits 2."""


def release_images(chart_images: str, tag: str, digest: str) -> str:
    """The text of the release's list: the chart's images and MEHO's own."""
    if not _TAG.fullmatch(tag):
        raise InputError(f"the tag {tag!r} is not like v1.0.0.")
    if not _DIGEST.fullmatch(digest):
        raise InputError(
            f"the digest of the MEHO image is not a sha256 digest: {digest!r}"
        )
    lines = chart_images.splitlines()
    if not lines:
        raise InputError("the chart's images.txt lists no image.")
    lines.append(f"{MEHO_IMAGE}@{digest} {MEHO_PATH}:{tag}")
    places: set[str] = set()
    for number, line in enumerate(lines, start=1):
        match = _LINE.fullmatch(line)
        if match is None:
            raise InputError(
                f"line {number} is not '<image>@<digest> <path>:<tag>': {line!r}"
            )
        if match["place"] in places:
            raise InputError(
                f"two lines have the same place in the registry: {match['place']}"
            )
        places.add(match["place"])
    return "\n".join(sorted(lines)) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Write the image list of a release.")
    parser.add_argument("--chart-images", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        chart_images = args.chart_images.read_text(encoding="utf-8")
        text = release_images(chart_images, args.tag, args.digest)
    except (InputError, OSError, UnicodeDecodeError) as exc:
        print(f"image_list: {exc}", file=sys.stderr)
        return 2
    args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
