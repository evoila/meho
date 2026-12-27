# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Capability labels: words that help to find an operation, and nothing else.

A connector author may give an operation labels such as ``infra.vm.list``.
Operations of different vendors that do the same job carry the same label, so
the same search finds each of them.

**A label never grants anything.** No decision, no grant, no approval rule and
no check at a call reads it. The test
``tests/cross/test_capability_labels_authorize_nothing.py`` fails when another
module starts to read the labels. Why:
``docs/decisions/2026-12-27-discovery-only-capability-labels.md``.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._lookup import (
    enabled_for_tenant_clause,
    installed_owner_clause,
    visible_scope_clause,
)
from meho_backplane.operations._search_typed_first import TYPED_KINDS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from meho_backplane.operations.meta_tools import OperationSearchHit

__all__ = [
    "CAPABILITY_LABELS_MAX",
    "CAPABILITY_LABEL_MAX_CHARS",
    "label_match_is_clear",
    "labelled_operation_ids",
    "stored_capability_labels",
    "validate_capability_labels",
]

#: The most labels one operation may carry, and the most characters of one label.
CAPABILITY_LABELS_MAX: Final[int] = 8
CAPABILITY_LABEL_MAX_CHARS: Final[int] = 64

#: Two to six parts joined by dots. Each part starts with a lowercase ASCII letter.
_PARTS_MIN: Final[int] = 2
_PARTS_MAX: Final[int] = 6
_FIRST_CHARS: Final = frozenset("abcdefghijklmnopqrstuvwxyz")
_PART_CHARS: Final = _FIRST_CHARS | frozenset("0123456789_")


def _is_label(value: object) -> bool:
    """Has *value* the form of a label? No regex: a search text of a user comes here too."""
    if not isinstance(value, str) or len(value) > CAPABILITY_LABEL_MAX_CHARS:
        return False
    parts = value.split(".")
    return _PARTS_MIN <= len(parts) <= _PARTS_MAX and all(
        part and part[0] in _FIRST_CHARS and _PART_CHARS.issuperset(part) for part in parts
    )


def validate_capability_labels(op_id: str, labels: object) -> list[str]:
    """Return *labels* sorted, or raise :class:`ValueError` when one is wrong.

    The message names the operation and the place of the label, never its
    text: a refused text may be hostile, or a secret pasted by mistake.
    """
    if not isinstance(labels, (list, tuple)):
        raise ValueError(f"op {op_id!r}: capability_labels must be a list or a tuple of texts")
    if len(labels) > CAPABILITY_LABELS_MAX:
        raise ValueError(
            f"op {op_id!r}: at most {CAPABILITY_LABELS_MAX} capability_labels "
            f"(received {len(labels)})"
        )
    for place, label in enumerate(labels):
        if not _is_label(label):
            raise ValueError(
                f"op {op_id!r}: capability_labels[{place}] must be lowercase words joined by "
                f"dots, such as infra.vm.list, with at most {CAPABILITY_LABEL_MAX_CHARS} characters"
            )
    if len(set(labels)) != len(labels):
        raise ValueError(f"op {op_id!r}: capability_labels holds the same label twice")
    return sorted(labels)


def stored_capability_labels(stored: object) -> list[str]:
    """The labels of a stored column value; none when it is NULL or breaks a rule."""
    try:
        return validate_capability_labels("stored", stored)
    except ValueError:
        return []


def _labels_in(query: str) -> set[str]:
    """The words of *query* that have the form of a label. Capital letters do not matter."""
    return {word for word in query.lower().split() if _is_label(word)}


async def labelled_operation_ids(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    product: str,
    version: str,
    impl_id: str,
    group_id: uuid.UUID | None,
    query: str,
    typed_only: bool,
) -> list[uuid.UUID]:
    """The operations of the connector that carry a label named in *query*.

    The same tenant, enabled and installed rules as the rest of the search
    apply, so a label never shows an operation the caller could not find.
    """
    wanted = _labels_in(query)
    if not wanted:
        return []
    stmt = (
        select(EndpointDescriptor.id, EndpointDescriptor.capability_labels)
        .where(
            visible_scope_clause(
                EndpointDescriptor,
                tenant_id=tenant_id,
                product=product,
                version=version,
                impl_id=impl_id,
            ),
            EndpointDescriptor.product == product,
            EndpointDescriptor.version == version,
            EndpointDescriptor.impl_id == impl_id,
            EndpointDescriptor.capability_labels.is_not(None),
            enabled_for_tenant_clause(tenant_id=tenant_id),
            installed_owner_clause(),
        )
        .order_by(EndpointDescriptor.op_id)
    )
    if group_id is not None:
        stmt = stmt.where(EndpointDescriptor.group_id == group_id)
    if typed_only:
        stmt = stmt.where(EndpointDescriptor.source_kind.in_(TYPED_KINDS))
    rows: Sequence[Any] = (await session.execute(stmt)).all()
    return [
        row.id
        for row in rows
        if wanted.intersection(stored_capability_labels(row.capability_labels))
    ]


def label_match_is_clear(hits: Sequence[OperationSearchHit], query: str) -> bool | None:
    """``True``: one hit carries a label of *query*. ``False``: more do. ``None``: none does."""
    wanted = _labels_in(query)
    count = sum(1 for hit in hits if wanted.intersection(hit.capability_labels))
    return None if count == 0 else count == 1
