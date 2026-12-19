# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hand-coded Harbor REST path templates — the reconcile-lane surface.

Every request path the harbor connector dispatches is declared here as a
module-level ``_*_PATH`` template constant, and every handler builds its
concrete path from one of these templates via :func:`fill_path` (or uses
a placeholder-free constant directly) — never from an inline f-string.
Placeholder names are byte-for-byte the pinned spec's own path-parameter
names (``docs/harbor-2.12/`` on the operator's spec shelf): the
project-detail and ``/summary`` endpoints take Harbor's name-or-id
segment ``{project_name_or_id}``, while the repository sub-tree uses
``{project_name}`` / ``{repository_name}`` / ``{reference}`` and the
robot-delete uses ``{robot_id}``. This lets the spec-reconcile lane
(:mod:`tests.test_connectors_harbor_spec_reconcile`, #2990) introspect
these live constants and assert each declared ``METHOD:/path`` is served
by the pinned spec — the #2944 introspect-live-constants pattern (never a
hardcoded mirror that can drift). Before #2990 the paths lived as inline
f-strings across :mod:`~meho_backplane.connectors.harbor.connector` and
:mod:`~meho_backplane.connectors.harbor.typed_reads`; hoisting them here
is what makes the lane's enumeration introspectable.

All templates are the folded ``/api/v2.0`` form the connector's pooled
per-target client dispatches. The pinned Swagger 2.0 document declares
its path keys relative to ``basePath: /api/v2.0``, which the lane
prepends before comparing.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from meho_backplane.connectors._shared.url_safety import (
    MAX_SEGMENT_LENGTH,
    UnsafePathSegmentError,
    vendor_segment,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["encode_segment", "fill_path"]

# -- templates reconciled against the pinned Harbor 2.12 spec ---------------

_SYSTEMINFO_PATH = "/api/v2.0/systeminfo"
_HEALTH_PATH = "/api/v2.0/health"
_PROJECTS_PATH = "/api/v2.0/projects"
_PROJECT_PATH = "/api/v2.0/projects/{project_name_or_id}"
_PROJECT_SUMMARY_PATH = "/api/v2.0/projects/{project_name_or_id}/summary"
_PROJECT_REPOSITORIES_PATH = "/api/v2.0/projects/{project_name}/repositories"
_REPOSITORY_PATH = "/api/v2.0/projects/{project_name}/repositories/{repository_name}"
_ARTIFACTS_PATH = "/api/v2.0/projects/{project_name}/repositories/{repository_name}/artifacts"
_ARTIFACT_PATH = (
    "/api/v2.0/projects/{project_name}/repositories/{repository_name}/artifacts/{reference}"
)
_ARTIFACT_VULNERABILITIES_PATH = (
    "/api/v2.0/projects/{project_name}/repositories/{repository_name}"
    "/artifacts/{reference}/additions/vulnerabilities"
)
_ROBOTS_PATH = "/api/v2.0/robots"
_ROBOT_PATH = "/api/v2.0/robots/{robot_id}"
_QUOTAS_PATH = "/api/v2.0/quotas"


_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

# Characters ``encode_segment`` always encodes; :func:`fill_path` refuses them.
_UNENCODED_SEPARATORS = frozenset("/\\?#;")


def encode_segment(value: object, *, nested: bool = False) -> str:
    """Check, then percent-encode one URL path segment (OpenAPI ``style: simple``).

    The shared :func:`~meho_backplane.connectors._shared.url_safety.vendor_segment`
    check refuses a value that is not one safe path part (empty, ``.``,
    ``..``, ``/``, ``\\``, ``%``, a control character, ...) with
    :class:`~meho_backplane.connectors._shared.url_safety.UnsafePathSegmentError`
    before anything is sent. Percent-encoding alone leaves dots as they
    are, and the HTTP client resolves a ``..`` part: a ``project_name`` of
    ``..`` would turn one project's repository list into
    ``GET /api/v2.0/repositories``, the list across all projects.

    Pass ``nested=True`` for a ``repository_name``, the only value that may
    hold ``/``: the whole value is held to the same length limit, each part
    between the ``/`` is checked on its own, and the separator stays encoded
    (``team/nginx`` -> ``team%2Fnginx``). A
    ``sha256:`` digest ``reference`` has its ``:`` encoded to ``%3A``. The
    single encoder both :mod:`~meho_backplane.connectors.harbor.connector`
    and :mod:`~meho_backplane.connectors.harbor.typed_reads` share (was the
    duplicated ``_encode_segment`` / ``_seg`` before #2990); matches the
    retired generic dispatcher's ``_substitute_path`` RFC6570 expansion.
    """
    if nested and isinstance(value, str):
        # Check the whole length first: many short parts must not add up to
        # a value longer than one part may be.
        if len(value) > MAX_SEGMENT_LENGTH:
            raise UnsafePathSegmentError("too_long") from None
        return "%2F".join(vendor_segment(part) for part in value.split("/"))
    return vendor_segment(value)


def fill_path(template: str, values: Mapping[str, str]) -> str:
    """Substitute *values* into *template*'s ``{placeholder}`` segments.

    Fail-loud contract, both directions: every placeholder in *template*
    must have a value and every provided key must name a placeholder — a
    typo'd key or a missing segment raises :exc:`ValueError` at the call
    site instead of dispatching a malformed URL. An empty, ``.`` or ``..``
    value, or one that holds ``/``, ``\\``, ``?``, ``#``, ``;``, a space or a
    control character, raises :class:`UnsafePathSegmentError`. Values are inserted
    verbatim; callers pre-encode caller-controlled segments with
    :func:`encode_segment` exactly as the pre-#2990 f-strings did.
    """
    for value in values.values():
        # The HTTP client resolves a '.' or '..' part before it sends, so
        # 'projects/../summary' would reach '/api/v2.0/summary'.
        if value in ("", ".", ".."):
            raise UnsafePathSegmentError("empty" if value == "" else "dot_segment") from None
        # An encoded value never holds these, so one here was not encoded.
        for char in value:
            if char in _UNENCODED_SEPARATORS:
                raise UnsafePathSegmentError("separator") from None
            if not char.isprintable() or char.isspace():
                raise UnsafePathSegmentError("whitespace_or_control") from None
    placeholders = set(_PLACEHOLDER_RE.findall(template))
    provided = set(values)
    if placeholders != provided:
        raise ValueError(
            f"fill_path template {template!r} declares placeholders "
            f"{sorted(placeholders)} but got values for {sorted(provided)}"
        )
    return _PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], template)
