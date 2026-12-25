# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""History of a knowledge entry over REST: list, show, compare and restore.

* ``GET /api/v1/kb/{slug}/revisions`` -- the revisions, newest first, paged.
* ``GET /api/v1/kb/{slug}/revisions/{revision_id}`` -- one revision.
* ``GET /api/v1/kb/{slug}/revisions/{revision_id}/diff`` -- what changed from
  this revision to another one (default: the current one).
* ``POST /api/v1/kb/{slug}/restore`` -- write an old revision as a new one.

Reading needs ``operator``; a restore needs a person with
``tenant_admin``, like the other kb writes. The tenant comes from the login.
Another tenant's entry answers 404, also when it is a shared one: only the
owner sees the history (:mod:`meho_backplane.kb.history`).
"""

from __future__ import annotations

import uuid
from typing import Final

import structlog
from fastapi import APIRouter, HTTPException, Query
from fastapi import status as http_status
from pydantic import BaseModel, ConfigDict, Field

from meho_backplane.api.v1.kb import _require_admin, _require_operator
from meho_backplane.auth.operator import Operator
from meho_backplane.kb.history import (
    DEFAULT_REVISION_PAGE,
    MAX_REVISION_NUMBER,
    MAX_REVISION_PAGE,
    KbNothingToRestoreError,
    KbRevisionDiff,
    KbRevisionPage,
    compare_revisions,
    list_revisions,
    read_revision,
    restore_revision,
)
from meho_backplane.kb.schemas import (
    KbEntry,
    KbEntryRevision,
    KbSharedNotAllowedError,
    KbSharedSlugError,
)
from meho_backplane.kb.secret_check import (
    KbSecretDetectedError,
    audit_kb_secret_refusal,
    safe_kb_refusal_label,
)
from meho_backplane.kb.stale_revision import KbStaleRevisionError
from meho_backplane.lesson_header import LessonHeaderError

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/kb", tags=["knowledge"])

_OP_HISTORY: Final[str] = "kb.history"
_OP_SHOW_REVISION: Final[str] = "kb.show_revision"
_OP_COMPARE: Final[str] = "kb.compare"
_OP_RESTORE: Final[str] = "kb.restore"


class KbRestoreRequest(BaseModel):
    """POST body for ``/api/v1/kb/{slug}/restore``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision_id: uuid.UUID = Field(description="The old revision to restore.")
    expected_revision: uuid.UUID = Field(
        description=(
            "The current `revision_id` as you read it. When the entry changed "
            "since, nothing is written and the answer is 409 stale_revision."
        ),
    )


def _bind_audit(op_id: str, op_class: str, slug: str) -> None:
    """Name the call in its audit row; a slug that looks like a secret is hidden."""
    structlog.contextvars.bind_contextvars(
        audit_op_id=op_id,
        audit_op_class=op_class,
        row_is_audit_query=False,
        audit_slug=safe_kb_refusal_label(slug),
    )


def _not_found(detail: str = "revision_not_found") -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=detail)


@router.get("/{slug}/revisions", response_model=KbRevisionPage)
async def list_kb_revisions(
    slug: str,
    limit: int = Query(default=DEFAULT_REVISION_PAGE, ge=1, le=MAX_REVISION_PAGE),
    before: int | None = Query(
        default=None,
        ge=1,
        le=MAX_REVISION_NUMBER,
        description="List only revisions older than this number: `next_before` of the last page.",
    ),
    operator: Operator = _require_operator,
) -> KbRevisionPage:
    """List the revisions of one entry, newest first. 404 ``slug_not_found``."""
    _bind_audit(_OP_HISTORY, "read", slug)
    page = await list_revisions(operator.tenant_id, slug=slug, limit=limit, before=before)
    if page is None:
        raise _not_found("slug_not_found")
    return page


@router.get("/{slug}/revisions/{revision_id}", response_model=KbEntryRevision)
async def show_kb_revision(
    slug: str,
    revision_id: uuid.UUID,
    operator: Operator = _require_operator,
) -> KbEntryRevision:
    """Return one revision: its text and, where it was kept, its header."""
    _bind_audit(_OP_SHOW_REVISION, "read", slug)
    revision = await read_revision(operator.tenant_id, slug, revision_id)
    if revision is None:
        raise _not_found()
    return revision


@router.get("/{slug}/revisions/{revision_id}/diff", response_model=KbRevisionDiff)
async def compare_kb_revisions(
    slug: str,
    revision_id: uuid.UUID,
    against: uuid.UUID | None = Query(
        default=None, description="The revision to compare with. Default: the current one."
    ),
    operator: Operator = _require_operator,
) -> KbRevisionDiff:
    """Return what changed from this revision to ``against``."""
    _bind_audit(_OP_COMPARE, "read", slug)
    diff = await compare_revisions(operator.tenant_id, slug, revision_id, against)
    if diff is None:
        raise _not_found()
    return diff


@router.post(
    "/{slug}/restore",
    response_model=KbEntry,
    responses={
        http_status.HTTP_409_CONFLICT: {
            "description": (
                "Nothing was written. `detail.error` is `stale_revision` when the entry "
                "changed after `expected_revision`, else `detail` says that the entry "
                "already holds this revision's text and header."
            ),
        },
    },
)
async def restore_kb_revision(
    slug: str,
    body: KbRestoreRequest,
    operator: Operator = _require_admin,
) -> KbEntry:
    """Write an old revision's text and header as a new revision.

    Every older revision stays. The answer is the entry with its new
    ``revision_id``; ``provenance.restored_from`` names the old revision. A
    revision stored without a header restores the text and keeps the
    current header. The checks of a normal write run too, so an old text
    that holds a secret is refused with 422.
    """
    _bind_audit(_OP_RESTORE, "write", slug)
    structlog.contextvars.bind_contextvars(audit_restored_from=str(body.revision_id))
    try:
        entry = await restore_revision(
            operator.tenant_id,
            slug,
            body.revision_id,
            expected_revision=body.expected_revision,
            actor_sub=operator.sub,
        )
    except KbSecretDetectedError as exc:
        await audit_kb_secret_refusal(
            tenant_id=operator.tenant_id,
            actor_sub=operator.sub,
            op_id=_OP_RESTORE,
            slug=slug,
            error=exc,
            surface="rest",
            method="POST",
        )
        raise HTTPException(http_status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except LessonHeaderError as exc:
        raise HTTPException(http_status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except KbStaleRevisionError as exc:
        raise HTTPException(http_status.HTTP_409_CONFLICT, exc.detail.to_payload()) from exc
    except KbNothingToRestoreError as exc:
        raise HTTPException(http_status.HTTP_409_CONFLICT, str(exc)) from exc
    except (KbSharedNotAllowedError, KbSharedSlugError) as exc:
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, str(exc)) from exc
    if entry is None:
        raise _not_found()
    return entry
