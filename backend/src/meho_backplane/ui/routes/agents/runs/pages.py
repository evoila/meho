# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One page of agent runs, for the runs list and for the Runs tab of an agent.

Both read through :meth:`~meho_backplane.agent.invocation.AgentInvoker.list_runs`,
which sees the tenant of the caller only. A page has at most :data:`PAGE_SIZE`
runs and a link to the older ones, so a long list never looks complete when it
is not.
"""

from __future__ import annotations

from typing import Final
from urllib.parse import urlencode

from meho_backplane.agent.invocation import get_agent_invoker
from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import AgentRunStatus
from meho_backplane.ui.routes.agents.runs.views import project_run_to_view

__all__ = ["MAX_OFFSET", "PAGE_SIZE", "empty_runs_page", "read_runs_page"]

PAGE_SIZE: Final[int] = 50

#: The last start of a page. The database skips that many rows for one view.
MAX_OFFSET: Final[int] = 10_000


def empty_runs_page() -> dict[str, object]:
    """The context of a list that shows no runs, such as one with a refused filter."""
    return {
        "rows": [],
        "first_row": 0,
        "newer_href": None,
        "older_href": None,
        "older_not_listed": False,
    }


async def read_runs_page(
    operator: Operator,
    path: str,
    *,
    offset: int = 0,
    agent_name: str | None = None,
    status: AgentRunStatus | None = None,
    work_ref: str | None = None,
    link_agent: bool = False,
) -> dict[str, object]:
    """Read one page of runs, newest first, as the context of ``_runs_table.html``.

    The links of the page keep the filters. *link_agent* puts *agent_name* in
    them too; the tab of an agent has the name in *path* already.
    """
    summaries = await get_agent_invoker().list_runs(
        operator,
        work_ref=work_ref,
        status=status,
        agent_name=agent_name,
        limit=PAGE_SIZE + 1,
        offset=offset,
    )
    filters = {
        "status": status.value if status is not None else None,
        "agent": agent_name if link_agent else None,
        "work_ref": work_ref,
    }

    def href(start: int) -> str:
        query = {name: value for name, value in filters.items() if value}
        if start:
            query["offset"] = str(start)
        return f"{path}?{urlencode(query)}" if query else path

    more = len(summaries) > PAGE_SIZE
    older = offset + PAGE_SIZE
    return {
        "rows": [project_run_to_view(summary) for summary in summaries[:PAGE_SIZE]],
        "first_row": offset + 1,
        "newer_href": href(max(0, offset - PAGE_SIZE)) if offset else None,
        "older_href": href(older) if more and older <= MAX_OFFSET else None,
        "older_not_listed": more and older > MAX_OFFSET,
    }
