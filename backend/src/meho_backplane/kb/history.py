# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""History of a kb entry: list its revisions, compare two, restore an old one.

Every write that changes an entry keeps a ``kb_revision`` row
(:mod:`meho_backplane.kb.revisions`). REST, MCP, the CLI and the console
read them through this module.

**Only the tenant that owns an entry sees its history.** Another tenant
can read a shared entry, but an older revision can be from the time before
the entry was shared, so its history answers "not found" there.

A restore is a normal update through
:meth:`~meho_backplane.kb.service.KbService.create_entry`: the same checks
run (secrets, lesson header, shared scope), it must name the revision the
caller read, and it adds a **new** revision. No revision is changed or
deleted. The new revision's provenance names the revision it came from
(``restored_from``).
"""

from __future__ import annotations

import asyncio
import difflib
import uuid
from datetime import datetime
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Document, KbRevision
from meho_backplane.kb.provenance import read_provenance
from meho_backplane.kb.revisions import get_revision
from meho_backplane.kb.schemas import (
    KB_SOURCE,
    META_LAST_UPDATED_BY_SUB,
    META_PROVENANCE,
    KbEntry,
    KbEntryRevision,
)
from meho_backplane.kb.service import KbService
from meho_backplane.kb.stale_revision import metadata_changed_keys, refuse_stale_revision

__all__ = [
    "DEFAULT_REVISION_PAGE",
    "MAX_REVISION_NUMBER",
    "MAX_REVISION_PAGE",
    "KbMetadataChange",
    "KbNothingToRestoreError",
    "KbRevisionDiff",
    "KbRevisionPage",
    "KbRevisionSummary",
    "compare_revisions",
    "list_revisions",
    "read_revision",
    "restore_revision",
]

DEFAULT_REVISION_PAGE: Final[int] = 20
MAX_REVISION_PAGE: Final[int] = 100
#: The largest number the ``revision_number`` column holds (a 32-bit integer).
#: PostgreSQL answers a larger one with an error, not with an empty page.
MAX_REVISION_NUMBER: Final[int] = 2_147_483_647

#: A comparison shows at most this many lines and characters of the body.
_MAX_DIFF_LINES: Final[int] = 2000
_MAX_DIFF_CHARS: Final[int] = 200_000


class KbNothingToRestoreError(ValueError):
    """The entry already holds the text and header of the revision to restore."""

    def __init__(self, slug: str) -> None:
        super().__init__(
            f"nothing to restore: the knowledge entry {slug!r} already holds the text "
            "and the header of this revision"
        )


class KbRevisionSummary(BaseModel):
    """One line of an entry's history, without the text.

    ``body_changed`` and ``metadata_changed`` compare with the revision
    before; both are true for the first one. ``metadata_changed`` and
    ``written_by`` are ``None`` when they are not known, because the
    revision was stored before revisions kept the header.
    """

    model_config = ConfigDict(frozen=True)

    revision_id: uuid.UUID
    revision_number: int
    created_at: datetime
    written_by: str | None
    origin: Literal["write", "backfill-current"]
    body_changed: bool
    metadata_changed: bool | None
    restored_from: uuid.UUID | None


class KbRevisionPage(BaseModel):
    """One page of an entry's history, newest first.

    ``next_before`` is the ``before`` value of the next (older) page, or
    ``None`` when this page holds the first revision.
    """

    model_config = ConfigDict(frozen=True)

    slug: str
    entry_id: uuid.UUID
    current_revision_id: uuid.UUID | None
    revisions: list[KbRevisionSummary]
    next_before: int | None


class KbMetadataChange(BaseModel):
    """One header field that differs between two revisions."""

    model_config = ConfigDict(frozen=True)

    key: str
    change: Literal["added", "removed", "changed"]
    before: Any = None
    after: Any = None


class KbRevisionDiff(BaseModel):
    """What changed from one revision to another.

    ``body_diff`` is a line-by-line difference in the unified format. It can
    be empty while ``body_changed`` is true: then only line ends differ.
    ``metadata_changes`` is ``None`` when one of the two revisions was stored
    before revisions kept the header.
    """

    model_config = ConfigDict(frozen=True)

    slug: str
    from_revision_id: uuid.UUID
    from_revision_number: int
    to_revision_id: uuid.UUID
    to_revision_number: int
    body_changed: bool
    body_diff: str
    body_diff_truncated: bool
    metadata_changes: list[KbMetadataChange] | None


async def list_revisions(
    tenant_id: uuid.UUID,
    *,
    slug: str | None = None,
    entry_id: uuid.UUID | None = None,
    limit: int = DEFAULT_REVISION_PAGE,
    before: int | None = None,
) -> KbRevisionPage | None:
    """Return one page of the history of an own entry, named by *slug* or *entry_id*.

    *before* is a revision number: only older revisions are listed. ``None``
    when the tenant has no such entry.
    """
    if not 1 <= limit <= MAX_REVISION_PAGE:
        raise ValueError(f"limit must be between 1 and {MAX_REVISION_PAGE}; got {limit}")
    if before is not None and not 1 <= before <= MAX_REVISION_NUMBER:
        raise ValueError(f"before must be between 1 and {MAX_REVISION_NUMBER}; got {before}")
    if (slug is None) == (entry_id is None):
        raise ValueError("name the entry by slug or by entry_id")
    named = Document.source_id == slug if slug is not None else Document.id == entry_id
    stmt = (
        select(
            KbRevision.id,
            KbRevision.revision_number,
            KbRevision.body_hash,
            KbRevision.entry_metadata,
            KbRevision.provenance,
            KbRevision.origin,
            KbRevision.created_at,
        )
        .order_by(KbRevision.revision_number.desc())
        # One more row: it shows whether an older page exists, and what the
        # last revision of this page changed.
        .limit(limit + 1)
    )
    async with get_sessionmaker()() as session:
        head = (
            await session.execute(
                select(Document.id, Document.source_id).where(
                    Document.tenant_id == tenant_id, Document.source == KB_SOURCE, named
                )
            )
        ).one_or_none()
        if head is None:
            return None
        of_entry = (KbRevision.tenant_id == tenant_id, KbRevision.entry_id == head.id)
        current = await session.scalar(
            select(KbRevision.id)
            .where(*of_entry)
            .order_by(KbRevision.revision_number.desc())
            .limit(1)
        )
        stmt = stmt.where(*of_entry)
        if before is not None:
            stmt = stmt.where(KbRevision.revision_number < before)
        rows = (await session.execute(stmt)).all()
    shown = rows[:limit]
    return KbRevisionPage(
        slug=head.source_id,
        entry_id=head.id,
        current_revision_id=current,
        revisions=[
            _summary(row, rows[place + 1] if place + 1 < len(rows) else None)
            for place, row in enumerate(shown)
        ],
        next_before=shown[-1].revision_number if len(rows) > limit else None,
    )


def _summary(row: Any, older: Any | None) -> KbRevisionSummary:
    """Describe one revision against the *older* one before it (``None``: it is the first)."""
    header = row.entry_metadata
    metadata_changed: bool | None
    if header is None:
        metadata_changed = None
    elif older is None:
        metadata_changed = True
    else:
        keys = metadata_changed_keys(older.entry_metadata, header)
        metadata_changed = None if keys is None else bool(keys)
    writer = (header or {}).get(META_LAST_UPDATED_BY_SUB)
    return KbRevisionSummary(
        revision_id=row.id,
        revision_number=row.revision_number,
        created_at=row.created_at,
        written_by=writer if isinstance(writer, str) else None,
        origin=row.origin,
        body_changed=older is None or older.body_hash != row.body_hash,
        metadata_changed=metadata_changed,
        restored_from=read_provenance({META_PROVENANCE: row.provenance}).restored_from,
    )


async def read_revision(
    tenant_id: uuid.UUID, slug: str, revision_id: uuid.UUID
) -> KbEntryRevision | None:
    """Return one revision of an own entry; ``None`` when the tenant has no such revision."""
    async with get_sessionmaker()() as session:
        entry_id = await session.scalar(
            select(Document.id).where(
                Document.tenant_id == tenant_id,
                Document.source == KB_SOURCE,
                Document.source_id == slug,
            )
        )
    if entry_id is None:
        return None
    return await get_revision(tenant_id, entry_id, revision_id)


async def compare_revisions(
    tenant_id: uuid.UUID,
    slug: str,
    revision_id: uuid.UUID,
    against: uuid.UUID | None = None,
) -> KbRevisionDiff | None:
    """Return what changed from *revision_id* to *against* (``None``: the current revision).

    ``None`` when the tenant has no such entry or no such revision.
    """
    if against is None:
        page = await list_revisions(tenant_id, slug=slug, limit=1)
        against = page.current_revision_id if page is not None else None
        if against is None:
            return None
    before = await read_revision(tenant_id, slug, revision_id)
    after = await read_revision(tenant_id, slug, against)
    if before is None or after is None:
        return None
    # A long text takes a while to compare; do not block other requests.
    diff, truncated = await asyncio.to_thread(_body_diff, before, after)
    return KbRevisionDiff(
        slug=slug,
        from_revision_id=before.revision_id,
        from_revision_number=before.revision_number,
        to_revision_id=after.revision_id,
        to_revision_number=after.revision_number,
        body_changed=before.body_hash != after.body_hash,
        body_diff=diff,
        body_diff_truncated=truncated,
        metadata_changes=_metadata_changes(before.metadata, after.metadata),
    )


def _body_diff(before: KbEntryRevision, after: KbEntryRevision) -> tuple[str, bool]:
    """Return the line-by-line difference and whether it was cut."""
    lines = list(
        difflib.unified_diff(
            before.body.splitlines(),
            after.body.splitlines(),
            f"revision {before.revision_number}",
            f"revision {after.revision_number}",
            lineterm="",
        )
    )
    text = "\n".join(lines[:_MAX_DIFF_LINES])
    return text[:_MAX_DIFF_CHARS], len(lines) > _MAX_DIFF_LINES or len(text) > _MAX_DIFF_CHARS


def _metadata_changes(
    before: dict[str, Any] | None, after: dict[str, Any] | None
) -> list[KbMetadataChange] | None:
    keys = metadata_changed_keys(before, after)
    if keys is None or before is None or after is None:
        return None
    return [
        KbMetadataChange(
            key=key,
            change="added" if key not in before else "removed" if key not in after else "changed",
            before=before.get(key),
            after=after.get(key),
        )
        for key in keys
    ]


async def restore_revision(
    tenant_id: uuid.UUID,
    slug: str,
    revision_id: uuid.UUID,
    *,
    expected_revision: uuid.UUID,
    actor_sub: str,
) -> KbEntry | None:
    """Write the text and header of an old revision as a new revision of an own entry.

    *expected_revision* is the current revision as the caller read it. When
    the entry changed since, nothing is written and
    :class:`~meho_backplane.kb.stale_revision.KbStaleRevisionError` is
    raised; the write checks this again under the row lock. A revision
    stored before revisions kept the header restores the text and keeps the
    current header. The creator of the entry stays.

    Returns ``None`` when the tenant has no such revision. Raises
    :class:`KbNothingToRestoreError` when nothing would change, and every
    error :meth:`~meho_backplane.kb.service.KbService.create_entry` raises.
    The caller checks the role.
    """
    old = await read_revision(tenant_id, slug, revision_id)
    if old is None:
        return None
    await refuse_stale_revision(tenant_id, slug, expected_revision)
    now = await read_revision(tenant_id, slug, expected_revision)
    if (
        now is not None
        and now.body_hash == old.body_hash
        and not metadata_changed_keys(now.metadata, old.metadata)
        and (now.metadata is not None or old.metadata is None)
    ):
        raise KbNothingToRestoreError(slug)
    entry, _ = await KbService().create_entry(
        tenant_id,
        slug,
        old.body,
        old.metadata,
        actor_sub=actor_sub,
        expected_revision=expected_revision,
        restored_from=revision_id,
    )
    return entry
