# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The choice of copy in the connector review drawer.

One connector id can be stored in more than one copy: the tenant's own
import, an install-wide import, and a tenant copy under a former product
name (:mod:`~meho_backplane.operations.ingest.connector_copies`). The review
read of such an id answers ``409`` until the caller names the copy with
``prefer``. The drawer then answers ``409`` with the dialog
``_review_pick_copy.html``: one button per copy the person may read. A click
opens the drawer again with ``?prefer=<copy>``, and every part of the drawer
(groups, the "not confirmed" table, the line "Operations in no group", the
confirm steps, the single-operation edit) sends the same ``prefer``.

htmx 2.0.9 does not swap an error answer, so the dialog carries the header
``Meho-Review-Pick-Copy``; ``static/src/app/review-pick-copy.js`` turns the
swap on for it.

Who sees which copy: an Operator or an Admin of the tenant sees every copy;
a platform admin with another role sees the install-wide copy only. The
role of each step stays where it was: the read checks it on the picked copy,
the confirm step checks Admin of the tenant or platform admin.
"""

from __future__ import annotations

from typing import Final

from fastapi import Request
from fastapi.responses import HTMLResponse

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.operations.ingest.connector_copies import ConnectorCopy, CopyName
from meho_backplane.operations.ingest.exceptions import ConnectorNotFoundError
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.ui.templating import get_templates

__all__ = [
    "COPY_LABELS",
    "PICK_COPY_HEADER",
    "copy_query",
    "readable_copies",
    "render_pick_copy",
]

#: Set on the dialog that lists the copies, so ``review-pick-copy.js`` swaps it in.
PICK_COPY_HEADER: Final[str] = "Meho-Review-Pick-Copy"

#: The name of each copy, as the drawer shows it.
COPY_LABELS: Final[dict[CopyName, str]] = {
    "tenant": "This tenant's import",
    "builtin": "Install-wide import",
    "legacy": "This tenant's import under a former product name",
}


def copy_query(prefer: CopyName | None) -> str:
    """The query string that names the picked copy in a drawer URL; empty for none."""
    return f"?prefer={prefer}" if prefer else ""


def readable_copies(operator: Operator, copies: list[ConnectorCopy]) -> list[ConnectorCopy]:
    """The copies of *copies* the person may read.

    An Operator or an Admin of the tenant reads every copy. A platform admin
    with another role in the tenant reads only the install-wide copy.
    Anyone else reads none.
    """
    if operator.tenant_role in (TenantRole.OPERATOR, TenantRole.TENANT_ADMIN):
        return copies
    if operator.platform_admin:
        return [copy for copy in copies if copy.prefer == "builtin"]
    return []


async def render_pick_copy(
    request: Request,
    *,
    connector_id: str,
    operator: Operator,
    pick_url: str,
) -> HTMLResponse | None:
    """The ``409`` dialog that lists the copies of *connector_id* the person may read.

    Each button loads *pick_url* with ``?prefer=<copy>`` into the modal
    container. ``None`` when the person may read no copy; the caller then
    answers as before.
    """
    try:
        copies = await ReviewService(operator).connector_copies(connector_id, operator.tenant_id)
    except ConnectorNotFoundError:
        return None
    shown = readable_copies(operator, copies)
    if not shown:
        return None
    response = get_templates().TemplateResponse(
        request,
        "connectors/_review_pick_copy.html",
        {
            "connector_id": connector_id,
            "copies": [
                {"prefer": copy.prefer, "product": copy.product, "label": COPY_LABELS[copy.prefer]}
                for copy in shown
            ],
            "pick_url": pick_url,
        },
        status_code=409,
    )
    response.headers[PICK_COPY_HEADER] = "1"
    return response
