# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The view MEHO keeps of the answer of a background run.

A background run stores its answer on its ``operation_run`` row, and an
approved request keeps a copy on its ``approval_request`` row. Both keep the
answer as a direct call without ``reveal_secret`` returns it
(:func:`stored_view`): every field, each secret value replaced by the fixed
placeholder. This holds for every operation, also for one that makes a
credential. ``extras`` gets the same view by field name. A read of a stored
run answer applies the view again (:func:`stored_run_answer`), so a row
stored before this rule shows no value.

:func:`rewrite_stored_answers` rewrites the stored rows at every start. A
row whose operation MEHO cannot find any more keeps no answer, only one
sentence (:func:`without_answer`). The step is safe to run twice.
"""

from __future__ import annotations

import uuid
from typing import Any, Final, cast

from sqlalchemy import select

from meho_backplane.broadcast.events import scrub_secret_named_values
from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor, OperationRun
from meho_backplane.operations._secret_values import hide_secret_values, plain_fields_of
from meho_backplane.redaction.secret_text import hide_secret_text_leaves

__all__ = [
    "NOTE_KEY",
    "OP_NOT_FOUND_NOTE",
    "rewrite_stored_answers",
    "stored_run_answer",
    "stored_view",
    "without_answer",
]

#: ``extras`` key and sentence of an answer whose operation is not found.
NOTE_KEY: Final[str] = "stored_answer_note"
OP_NOT_FOUND_NOTE: Final[str] = (
    "MEHO cannot find this operation any more, so it does not show the stored answer."
)


def stored_view(op_id: str, envelope: Any) -> Any:
    """Return *envelope* with the default view of its ``result`` and ``extras``."""
    if not isinstance(envelope, dict):
        return envelope
    view = dict(envelope)
    if view.get("result") is not None:
        view["result"] = hide_secret_values(op_id, view["result"])
    if view.get("extras"):
        plain = plain_fields_of(op_id)
        extras, _ = scrub_secret_named_values(view["extras"], hide_numbers=True, plain_names=plain)
        view["extras"] = hide_secret_text_leaves(extras, plain_names=plain)
    return view


def without_answer(envelope: Any) -> Any:
    """Return *envelope* with no answer, only the sentence in ``extras``."""
    if not isinstance(envelope, dict):
        return envelope
    gone = {"result": None, "handle": None, "delivery": None}
    return {**envelope, **gone, "extras": {NOTE_KEY: OP_NOT_FOUND_NOTE}}


def stored_run_answer(row: OperationRun) -> dict[str, Any] | None:
    """The stored answer of the run in *row*, in the default view."""
    view = stored_view(row.op_id, row.result)
    return view if isinstance(view, dict) else None


async def _op_known(tenant_id: uuid.UUID, connector_id: str, op_id: str) -> bool:
    """True when the tenant can see a row of the operation, in any version."""
    from meho_backplane.db.engine import get_sessionmaker
    from meho_backplane.operations._lookup import parse_connector_id, visible_scope_clause

    product, _version, impl_id = parse_connector_id(connector_id)
    async with get_sessionmaker()() as session:
        found = await session.scalar(
            select(EndpointDescriptor.id)
            .where(
                visible_scope_clause(
                    EndpointDescriptor,
                    tenant_id=tenant_id,
                    product=product,
                    version=EndpointDescriptor.version,
                    impl_id=impl_id,
                ),
                EndpointDescriptor.product == product,
                EndpointDescriptor.impl_id == impl_id,
                EndpointDescriptor.op_id == op_id,
            )
            .limit(1)
        )
    return found is not None


async def rewrite_stored_answers() -> int:
    """Rewrite each stored run answer and approval copy to the view; return the count."""
    from meho_backplane.db.engine import get_sessionmaker

    sessionmaker = get_sessionmaker()
    changed = 0
    tables: tuple[tuple[type[OperationRun] | type[ApprovalRequest], Any], ...] = (
        (OperationRun, OperationRun.result),
        (ApprovalRequest, ApprovalRequest.resume_result),
    )
    for model, column in tables:
        async with sessionmaker() as session:
            kinds = (
                await session.execute(
                    select(model.tenant_id, model.connector_id, model.op_id)
                    .where(column.is_not(None))
                    .distinct()
                )
            ).all()
        known = {tuple(kind): await _op_known(*kind) for kind in kinds}
        async with sessionmaker() as session:
            found = await session.scalars(select(model).where(column.is_not(None)))
            rows = cast("list[OperationRun | ApprovalRequest]", found.all())
            for row in rows:
                kind = (row.tenant_id, row.connector_id, row.op_id)
                old = getattr(row, column.key)
                # A kind first seen after the lookup ran comes from a run that
                # ended during this step: its operation was found to run it.
                new = stored_view(row.op_id, old) if known.get(kind, True) else without_answer(old)
                if new != old:
                    setattr(row, column.key, new)
                    changed += 1
            await session.commit()
    return changed
