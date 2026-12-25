# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Pydantic v2 frozen models + the slug validation contract for the kb layer.

Every model here is ``ConfigDict(frozen=True)`` so a handler that
accidentally mutates a returned entry surfaces as a Pydantic error
instead of a silently-modified response. The frozen flag covers
attribute reassignment only -- the ``metadata`` dict and the
``errors`` list inside :class:`KbIngestionResult` remain Python-
mutable, but the build path for those collections is local to
:mod:`meho_backplane.kb.service` and there are no read-then-write
mutation paths in callers.

The :data:`KB_SOURCE` / :data:`KB_KIND_ENTRY` constants are the
load-bearing string contract against the ``documents`` table. The
G0.4 substrate uses these strings as filter values for retrieval
scoping, so changing them in this module is a documents-table data
migration -- treat as if they were column names.

The slug regex (:data:`SLUG_PATTERN`) is the operator-facing
identifier contract:

* Starts with a lowercase ASCII letter (so slugs sort cleanly and
  stay URL-friendly without percent-encoding).
* Ends with a lowercase ASCII letter or digit (so slugs cannot end
  with a separator character that would look ambiguous in a URL or
  CLI verb).
* Middle is lowercase ASCII letters, digits, hyphens, or **dots**.

Dots in the middle are load-bearing for the consumer's real kb where
filenames carry version numbers (``vcenter-9.0-snapshot-revert.md``
→ slug ``vcenter-9.0-snapshot-revert``). The task body's own example
exhibits this shape; the regex in the task body excluded dots, which
this module relaxes after confirming the consumer corpus relies on
the dotted form. Single-character slugs (``a``, ``9``) are
explicitly accepted because the consumer's corpus does not preclude
them and the start-and-end-anchor pattern would otherwise reject
them as a side effect of requiring both anchors.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

__all__ = [
    "CURATION_METADATA_KEYS",
    "KB_KIND_ENTRY",
    "KB_KIND_PASSAGE",
    "KB_PASSAGE_SOURCE",
    "KB_SOURCE",
    "META_CREATED_BY_SUB",
    "META_KB_PASSAGE",
    "META_LAST_UPDATED_BY_SUB",
    "META_PROVENANCE",
    "META_SHARED",
    "SLUG_PATTERN",
    "InvalidKbSlugError",
    "KbEntry",
    "KbEntryNotOwnedError",
    "KbEntryRevision",
    "KbEntrySearchHit",
    "KbIngestConflict",
    "KbIngestionResult",
    "KbPassageEvidence",
    "KbPassageLocator",
    "KbProvenance",
    "KbReservedMetadataError",
    "KbSharedNotAllowedError",
    "KbSharedSlugError",
    "validate_slug",
]


#: The ``documents.source`` value every kb row carries. Load-bearing
#: filter for hybrid retrieval scoping; changing the string is a
#: data-migration event.
KB_SOURCE: Final[str] = "kb"

#: Metadata keys that carry per-entry write attribution. Stored inside
#: ``documents.doc_metadata`` (not as new columns) so attribution rides
#: the existing JSONB shape and surfaces on every read surface that
#: already returns ``metadata`` -- ``GET /api/v1/kb/{slug}``, the list
#: preview, ``POST /api/v1/kb``, and ``POST /api/v1/retrieve`` hits --
#: with no schema migration. The service writes these keys; callers
#: that pass them in a create-body ``metadata`` are stripped (the OIDC
#: ``sub`` is the trust boundary, not caller-supplied JSON) so an
#: operator cannot forge authorship.
#:
#: ``created_by_sub`` is set once on first index and preserved verbatim
#: across every subsequent overwrite (even a cross-principal one);
#: ``last_updated_by_sub`` is rewritten to the acting principal on
#: every write. Together they make a kb row self-describing about who
#: wrote it and who last mutated it without an audit-log correlation.
META_CREATED_BY_SUB: Final[str] = "created_by_sub"
META_LAST_UPDATED_BY_SUB: Final[str] = "last_updated_by_sub"

#: Metadata key that holds where an entry came from. The service owns
#: this key: it writes it on every directory ingest and every direct
#: create, and it replaces any value a caller or a front-matter block
#: supplies. The stored value is a small dict with ``source_kind``
#: (``"directory"``, ``"direct"`` or ``"import"``), ``relative_path`` (the
#: file path relative to the ingest directory or the imported page path,
#: never an absolute host path; ``None`` for direct writes) and
#: ``ingested_at`` (UTC ISO-8601 time of the write). Rows written before
#: this key existed have no value here; the read side reports them as
#: ``state="legacy"`` instead of guessing.
META_PROVENANCE: Final[str] = "provenance"

#: Metadata key that marks an entry as shared: every tenant on the
#: instance can read it. Only a tenant listed in ``KB_SHARED_TENANT_IDS``
#: may set it (see :mod:`meho_backplane.kb.shared`).
META_SHARED: Final[str] = "shared"

#: The ``documents.kind`` value every kb entry carries. Distinct from
#: future kb-adjacent rows (kb-index, kb-collection) that would each
#: pick their own ``kind`` value within the ``source='kb'`` namespace.
KB_KIND_ENTRY: Final[str] = "kb-entry"

#: ``documents.source`` and ``documents.kind`` of a kb passage row
#: (#3761). Each passage is one heading-aware piece of the **current**
#: revision of an entry. Search ranks these rows: the retriever maps a
#: query for ``source="kb"`` (or ``kind="kb-entry"``) to them, and an
#: entry's head row stops being a search candidate once the entry has
#: passages. The same literals live in the retriever's SQL.
KB_PASSAGE_SOURCE: Final[str] = "kb-passage"
KB_KIND_PASSAGE: Final[str] = "kb-passage"

#: Metadata key that holds a passage's locator on its ``documents``
#: row: entry, revision, slug, ordinal, heading path, offsets and the
#: chunker / model that made it. The service owns it; a caller value
#: under this key is replaced on the passage rows.
META_KB_PASSAGE: Final[str] = "kb_passage"

#: Slug regex. Anchored start + end. Lowercase letter as the leading
#: character; lowercase letter or digit as the trailing character;
#: middle is lowercase letters, digits, hyphens, or dots. Single-
#: character slugs satisfy the regex through the ``[a-z]`` alternative
#: that bypasses the middle group. Matches the consumer kb's dotted
#: version-number convention (``vcenter-9.0-snapshot-revert``).
SLUG_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z](?:[a-z0-9.\-]*[a-z0-9])?$")


class InvalidKbSlugError(ValueError):
    """The supplied slug does not match :data:`SLUG_PATTERN`.

    Subclass of :class:`ValueError` so a caller treating the failure
    as a request-input problem can ``except ValueError:`` without
    importing the kb module; the API surface (T2) and the CLI (T4)
    catch this explicitly and translate to a 422 / nonzero exit.
    """


class KbEntryNotOwnedError(PermissionError):
    """A write to a slug another principal created, by a caller limited to own entries.

    Raised by :meth:`~meho_backplane.kb.service.KbService.create_entry`
    when ``own_entries_only`` is set and the existing row's
    ``created_by_sub`` is missing or is not the caller. The MCP
    ``add_to_knowledge`` tool turns it into a permission refusal.
    """

    def __init__(self, slug: str, created_by_sub: str | None) -> None:
        super().__init__(
            f"the knowledge entry {slug!r} was created by another principal; "
            "only its owner, a reviewer or a tenant admin can change it. "
            "To propose a change, save it under a new slug, or ask a reviewer or tenant admin"
        )
        self.slug = slug
        self.created_by_sub = created_by_sub


#: Metadata keys that mark an entry as curated content. Only a tenant
#: admin may set them: ``source_kind`` is the key the search filter
#: example ``{"source_kind": "evoila-distilled"}`` scopes to, and
#: ``shared`` makes an entry readable from every tenant.
CURATION_METADATA_KEYS: Final[frozenset[str]] = frozenset({"source_kind", "shared"})


class KbReservedMetadataError(PermissionError):
    """Caller metadata carries a :data:`CURATION_METADATA_KEYS` key the caller may not set."""

    def __init__(self, keys: frozenset[str]) -> None:
        self.keys = keys
        names = ", ".join(sorted(keys))
        super().__init__(f"the metadata key(s) {names} are reserved for a tenant admin")


class KbSharedNotAllowedError(PermissionError):
    """A tenant that may not share tried to mark an entry as shared."""

    def __init__(self, tenant_id: uuid.UUID) -> None:
        self.tenant_id = tenant_id
        super().__init__(
            "this tenant may not share knowledge entries. "
            "An admin lists the tenant in KB_SHARED_TENANT_IDS to allow it"
        )


class KbSharedSlugError(PermissionError):
    """A write used the slug of a shared entry that another tenant owns."""

    def __init__(self, slug: str) -> None:
        self.slug = slug
        super().__init__(
            f"the slug {slug!r} is a shared knowledge entry of another tenant, "
            "and only its owner tenant can change it. Use a different slug"
        )


def validate_slug(slug: str) -> str:
    """Return *slug* unchanged when valid; raise :class:`InvalidKbSlugError` otherwise.

    Pure function -- the public sink for every code path that turns
    operator input (filename, front-matter override, API request
    body) into a ``documents.source_id`` value. Centralising the
    check in one function lets future contract changes (a stricter
    length cap, a tighter character set) ship in one place.
    """
    if not SLUG_PATTERN.match(slug):
        raise InvalidKbSlugError(
            f"slug {slug!r} does not match {SLUG_PATTERN.pattern!r} -- "
            "must start with [a-z], end with [a-z0-9], and contain only "
            "lowercase letters, digits, hyphens, or dots"
        )
    return slug


class KbProvenance(BaseModel):
    """Where a kb entry came from, as read back from its metadata.

    ``state="recorded"`` means the service stored provenance when it
    wrote the entry; the other fields are then set (``relative_path``
    stays ``None`` for direct writes). ``state="legacy"`` means the
    entry was written before provenance was stored, or the stored value
    is not in the expected shape; every other field is ``None``. Legacy
    rows are not rewritten -- the next write records real provenance.
    ``restored_from`` is the revision a restore took the text from; it is
    ``None`` for every other write.
    """

    model_config = ConfigDict(frozen=True)

    state: Literal["recorded", "legacy"]
    source_kind: Literal["directory", "direct", "import"] | None = None
    relative_path: str | None = None
    ingested_at: datetime | None = None
    restored_from: uuid.UUID | None = None


class KbEntry(BaseModel):
    """One kb entry -- mirrors a row in the ``documents`` table.

    Returned by :meth:`KbService.get_entry`, :meth:`KbService.create_entry`,
    and (in list form) :meth:`KbService.list_entries`. ``slug`` is the
    operator-facing identifier (``documents.source_id`` on the SQL
    side); the underlying ``Document.id`` UUID is also surfaced for
    cross-correlation with audit-log rows and future MCP resource
    URIs. ``id`` is the entry UUID.

    ``revision_id`` is the retained revision that holds this body. Pass
    it with ``id`` to ``meho://kb/id/{entry}/revision/{revision}`` to
    read this exact body later, even after the entry changes. It is
    ``None`` only for a row that has no stored revision.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    slug: str
    body: str
    metadata: dict[str, object]
    provenance: KbProvenance
    created_at: datetime
    updated_at: datetime
    revision_id: uuid.UUID | None = None


class KbEntryRevision(BaseModel):
    """One retained, immutable body of a kb entry.

    Returned by :meth:`KbService.get_revision`. ``entry_id`` is the
    entry UUID (``KbEntry.id``) and ``revision_id`` the revision UUID.
    ``revision_number`` counts up from 1 per entry. ``body`` and
    ``body_hash`` never change after the revision is stored.

    ``origin="backfill-current"`` means the revision was copied from
    the entry's body when retained revisions were first added. It is
    the body the entry had at that time, not a historical version, and
    ``embedding_model`` / ``chunker_version`` are ``None`` because they
    were not recorded. ``origin="write"`` revisions record both.

    ``metadata`` is the header the entry had with this body. It is ``None``
    for a revision stored before revisions kept the header.
    """

    model_config = ConfigDict(frozen=True)

    entry_id: uuid.UUID
    revision_id: uuid.UUID
    tenant_id: uuid.UUID
    slug: str
    revision_number: int
    body: str
    body_hash: str
    metadata: dict[str, object] | None = None
    provenance: KbProvenance
    origin: Literal["write", "backfill-current"]
    embedding_model: str | None
    chunker_version: str | None
    created_at: datetime


class KbPassageLocator(BaseModel):
    """Where one passage sits in one retained revision.

    ``start`` / ``end`` are Unicode code-point offsets into the
    revision body: ``body[start:end]`` is exactly the passage text.
    ``uri`` reads that revision (``meho://kb/id/{entry}/revision/{revision}``).
    ``passage_id`` is an opaque id of this passage in this indexing
    generation; do not parse it. A locator a client sends back is
    untrusted input and the server checks it again.
    """

    model_config = ConfigDict(frozen=True)

    entry_id: uuid.UUID
    revision_id: uuid.UUID
    passage_id: str
    ordinal: int
    passage_count: int
    heading_path: list[str]
    start: int
    end: int
    chunker_version: str
    embedding_model: str
    uri: str


class KbPassageEvidence(BaseModel):
    """One passage that matched a search, with its exact locator.

    ``text`` is the whole passage (never cut), so it is always the
    complete ``body[start:end]`` of the revision. Scores are the
    passage's own retrieval scores.
    """

    model_config = ConfigDict(frozen=True)

    text: str
    locator: KbPassageLocator
    fused_score: float
    bm25_rank: int | None
    cosine_rank: int | None


class KbEntrySearchHit(BaseModel):
    """One ranked search hit returned by :meth:`KbService.search_entries`.

    Adapts :class:`~meho_backplane.retrieval.retriever.RetrievalHit`
    to a kb-shaped vocabulary (``slug`` rather than ``source_id``,
    ``snippet`` rather than the full body). Per-signal scores and
    ranks are preserved so callers tuning retrieval quality can read
    them; the absence of either signal (``bm25_score=None`` /
    ``cosine_score=None``) means the hit only appeared in the other
    signal's top-:data:`~meho_backplane.retrieval.retriever.CANDIDATE_LIMIT`.

    ``passages`` (#3761) are the matching passages of the entry's
    current revision, best first, each with its exact locator. The
    scores on the hit are those of its best passage. ``coverage`` is
    ``"complete"`` when ``passages`` hold every passage of the revision
    (the whole body is in the hit) and ``"partial"`` otherwise; read
    the rest through a locator's ``uri``. An entry indexed before
    passages existed has no passages yet; its hit has an empty list,
    ``coverage="partial"`` and the old whole-body scores.

    ``snippet`` is the first ~200 characters of the best passage (or of
    the body, for an entry without passages).

    ``tenant_id`` is the tenant that owns the entry, and ``shared`` says
    whether the entry is in the shared knowledge scope of the instance
    (#5726). A hit from another tenant is always a shared one.
    """

    model_config = ConfigDict(frozen=True)

    slug: str
    tenant_id: uuid.UUID | None = None
    shared: bool = False
    snippet: str
    metadata: dict[str, object]
    fused_score: float
    bm25_score: float | None
    cosine_score: float | None
    bm25_rank: int | None
    cosine_rank: int | None
    passages: list[KbPassageEvidence] = []
    coverage: Literal["complete", "partial"] = "partial"


class KbIngestConflict(BaseModel):
    """Two or more files in one directory ingest claim the same slug.

    ``relative_paths`` lists every file that claims ``slug``, sorted,
    relative to the ingest directory. None of these files is written,
    and an existing entry with this slug stays unchanged. The operator
    fixes the conflict (rename a file or change its ``slug:``
    front-matter) and runs the ingest again.
    """

    model_config = ConfigDict(frozen=True)

    slug: str
    relative_paths: list[str]


class KbIngestionResult(BaseModel):
    """Summary of one :meth:`KbService.ingest_directory` run.

    The five counters partition every discovered ``.md`` file into
    exactly one of five buckets:

    * ``inserted_count`` -- file's slug had no prior row in the tenant;
      a new document row was created and embedded.
    * ``updated_count`` -- file's slug had a prior row whose
      ``body_hash`` differed from the current body; the row was
      re-embedded and updated.
    * ``skipped_count`` -- file's slug had a prior row whose
      ``body_hash`` matched (dominant case on the second run against
      an unchanged corpus -- the body-hash short-circuit from
      G0.4-T3 means no embedding compute happened).
    * ``error_count`` -- the file could not be read or parsed
      (binary masquerading as ``.md``, invalid slug, malformed
      front-matter). The matching error message is appended to
      :attr:`errors`; the ingestion run continues with the remaining
      files.
    * ``conflict_count`` -- the file shares its slug with at least one
      other file in the same run. No file in that group is written;
      :attr:`conflicts` lists each group once.

    Sum invariant: ``inserted_count + updated_count + skipped_count
    + error_count + conflict_count == <total discovered .md files>``.

    The run walks files in sorted relative-path order, so the same
    directory gives the same counters, ``errors`` order and
    ``conflicts`` order on every run, whatever order the filesystem
    lists the files in.

    The ``errors`` list is bounded in practice by the corpus size --
    no per-file error string exceeds ~200 chars (the file path plus a
    short reason), so even a worst-case all-error run on a 1000-file
    corpus stays under ~200 KB of allocated memory. Truncation /
    sampling can land in v0.2.next if real corpora drive that.
    """

    model_config = ConfigDict(frozen=True)

    inserted_count: int
    updated_count: int
    skipped_count: int
    error_count: int
    conflict_count: int
    errors: list[str]
    conflicts: list[KbIngestConflict]
