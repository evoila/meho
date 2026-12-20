# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The attributes part of the connector review drawer.

For one group the drawer shows who confirmed the attributes of its imported
operations and when, or that nobody did. For each imported operation it shows
MEHO's suggestion
(:func:`~meho_backplane.operations.ingest.attribute_suggestion.suggestion_for`).
It lists each operation that the import says deletes while its stored
answer says it does not delete.
An Admin confirms the group "as suggested" with one button. The button
carries the check value of the group the drawer showed
(:func:`~meho_backplane.operations.ingest.bulk_confirm.group_check`); when
an import changed the group since, the confirm stores nothing and asks the
person to load the drawer again.

The click needs a fresh sign-in: the console check of a direct change
(:func:`~meho_backplane.ui.routes.approvals.sign_in.console_run_auth`).
Without one, the drawer asks the person to sign in again and writes nothing.
The write itself is the code of the REST handler
(:func:`~meho_backplane.api.v1.connectors_group_attributes.confirm_group_attributes`),
called in-process with the copy the person picked, so the console and the
API share one check and one audit row.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import and_, select

from meho_backplane.api.v1.connectors_group_attributes import (
    ConfirmGroupAttributesBody,
    confirm_group_attributes,
)
from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.attribute_rules import OperationFacts
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.attribute_suggestion import suggestion_for
from meho_backplane.operations.ingest.bulk_confirm import group_check, row_tenant_clause
from meho_backplane.operations.ingest.connector_copies import CopyName
from meho_backplane.operations.ingest.group_attributes import (
    not_confirmable_reason,
    unknown_delete_op_ids,
)
from meho_backplane.operations.ingest.imported_groups import listed_imported_row_clauses
from meho_backplane.operations.ingest.payload import ConnectorReviewPayload
from meho_backplane.ui.routes.approvals.sign_in import console_run_auth, fresh_sign_in_url
from meho_backplane.ui.routes.connectors.review_copy import (
    names_several_copies,
    render_pick_copy,
)
from meho_backplane.ui.templating import get_templates

__all__ = [
    "GroupAttributes",
    "confirm_panel",
    "describe_facts",
    "load_group_attributes",
    "submit_confirm",
]

#: Where a person goes back to after signing in again.
_RETURN_TO = "/ui/connectors/registry"

#: The drawer's line when the group changed between its two reads.
_CHANGED_WHILE_BUILT = "This group changed while the page was built. Load it again to confirm."


@dataclass(frozen=True)
class GroupAttributes:
    """The drawer's view of one group: its mark and one suggestion per imported operation.

    *new_deletes* holds the op ids that the import found to delete while the
    stored answer says they do not delete. *not_confirmable* says why
    "Confirm as suggested" would be refused, so the button can say so first;
    ``None`` when it would not be. *imported_op_count* counts the group's
    imported operations; the rest of its operations are typed. *check* is
    the check value the "Confirm as suggested" button sends.
    """

    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    suggestions: dict[str, str] = field(default_factory=dict)
    new_deletes: list[str] = field(default_factory=list)
    not_confirmable: str | None = None
    imported_op_count: int = 0
    check: str = ""


def describe_facts(facts: OperationFacts) -> str:
    """A short plain text of *facts*, for example ``change, deletes, cannot be undone``."""
    parts: list[str] = [facts.effect or "not declared"]
    if facts.credential not in (None, "none"):
        parts.append(f"credential {facts.credential}")
    flags = (
        (facts.changes_rights, "changes rights"),
        (facts.caller_address, "address from the caller"),
        (facts.runs_caller_code, "runs the caller's code"),
        (facts.turns_off_safeguard, "turns off a safeguard"),
        (facts.interrupts_service, "interrupts service"),
        (facts.deletes, "deletes"),
        (facts.cannot_be_undone, "cannot be undone"),
    )
    parts.extend(text for value, text in flags if value)
    if facts.deletes is None:
        parts.append("deletes and cannot be undone not known: import the API file again")
    return ", ".join(parts)


async def load_group_attributes(
    payload: ConnectorReviewPayload, group_key: str, *, shown: Mapping[str, bool]
) -> GroupAttributes:
    """Read the mark of *group_key* and the suggestion for each imported operation of it.

    *shown* maps each operation the page shows to whether it is on, from
    the read of *payload*. When a row of the check value is not in it, or
    is on or off in another way, an import ran between the two reads: the
    check value stays empty and *not_confirmable* asks the person to load
    the group again, so the button cannot confirm what the page left out.
    """
    async with get_sessionmaker()() as session:
        stmt = select(OperationGroup).where(
            OperationGroup.product == payload.product,
            OperationGroup.version == payload.version,
            OperationGroup.impl_id == payload.impl_id,
            OperationGroup.group_key == group_key,
        )
        stmt = stmt.where(
            OperationGroup.tenant_id.is_(None)
            if payload.tenant_id is None
            else OperationGroup.tenant_id == payload.tenant_id
        )
        group = (await session.execute(stmt)).scalar_one_or_none()
        if group is None:
            return GroupAttributes()
        # One statement reads the rows the drawer shows and marks the rows
        # the check value covers, so an import that runs while the page is
        # built cannot add an operation to the check that the page left out.
        read = await session.execute(
            select(EndpointDescriptor, and_(*listed_imported_row_clauses())).where(
                EndpointDescriptor.group_id == group.id,
                EndpointDescriptor.source_kind == "ingested",
                row_tenant_clause(
                    ConnectorScope(
                        product=payload.product,
                        version=payload.version,
                        impl_id=payload.impl_id,
                        tenant_id=payload.tenant_id,
                    )
                ),
            )
        )
        marked = [(row, bool(listed)) for row, listed in read.all()]
        rows = [row for row, _listed in marked]
        suggested = [(row.op_id, suggestion_for(row)) for row in rows]
        listed_rows = [row for row, listed in marked if listed]
        same_as_shown = all(shown.get(row.op_id) is bool(row.is_enabled) for row in listed_rows)
        return GroupAttributes(
            confirmed_by=group.attributes_confirmed_by,
            confirmed_at=group.attributes_confirmed_at,
            suggestions={op_id: describe_facts(facts) for op_id, facts in suggested},
            new_deletes=sorted(
                row.op_id for row in rows if row.deletes_at_import is True and row.deletes is False
            ),
            not_confirmable=not_confirmable_reason(
                sum(1 for _row, listed in marked if not listed),
                len(unknown_delete_op_ids(suggested)),
            )
            if same_as_shown
            else _CHANGED_WHILE_BUILT,
            imported_op_count=len(rows),
            check=group_check(group, listed_rows) if same_as_shown else "",
        )


def confirm_panel(
    request: Request,
    *,
    title: str,
    message: str,
    link: str | None = None,
    target: str = "next [data-confirm-result]",
) -> HTMLResponse:
    """The panel of a confirmation that stored nothing.

    It answers ``200`` and goes into the result slot *target*, a selector
    from the element that sent the request (``HX-Retarget``): htmx does not
    swap a ``4xx`` answer, and a ``401`` would start the "session ended"
    flow of the console.
    """
    response = get_templates().TemplateResponse(
        request,
        "connectors/_review_confirm_panel.html",
        {"title": title, "message": message, "link": link},
    )
    response.headers["HX-Retarget"] = target
    response.headers["HX-Reswap"] = "innerHTML"
    return response


async def submit_confirm(
    request: Request,
    *,
    connector_id: str,
    group_key: str,
    operator: Operator,
    check: str,
    prefer: CopyName | None = None,
) -> HTMLResponse | None:
    """Confirm *group_key* as suggested. ``None`` when it is stored; else a panel.

    *check* is the check value the drawer's button sent. A group whose
    members or suggestions changed since gives a panel that asks the person
    to load it again, and nothing is stored.

    Without a fresh sign-in the panel asks the person to sign in again, and
    nothing is written. A refusal of the REST handler is a panel with its text.
    Such a panel can tell about the connector, so the route checks the read
    role of the drawer before it calls this function. *prefer* is the copy
    the person picked in the drawer. A confirm that names no copy of an id
    stored in more than one copy is refused before anything is stored; the
    answer is the ``409`` dialog that lists the copies the person may act on.
    """
    if await console_run_auth(operator) is None:
        return confirm_panel(
            request,
            title="Sign in again",
            message=(
                "Confirming the attributes of a group needs a recent sign-in. "
                "Sign in again, then confirm the group. Nothing was stored."
            ),
            link=fresh_sign_in_url(_RETURN_TO),
        )
    try:
        await confirm_group_attributes(
            connector_id,
            group_key,
            ConfirmGroupAttributesBody(as_suggested=True),
            operator,
            prefer=prefer,
            one_copy_only=True,
            check=check,
        )
    except HTTPException as exc:
        if names_several_copies(exc):
            pick = await render_pick_copy(
                request, connector_id=connector_id, operator=operator, refused=True
            )
            if pick is not None:
                return pick
        detail = exc.detail
        message = str(detail.get("message", detail)) if isinstance(detail, dict) else str(detail)
        return confirm_panel(request, title="Not confirmed", message=message)
    return None
