# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Sub-issue linkage ``gh.composite.*`` handlers (2 composites, #2081).

Filing a task under a parent on a board-driven team needs a parent /
sub-issue link. GitHub exposes this over REST --
``POST /repos/{owner}/{repo}/issues/{issue_number}/sub_issues`` -- but
that op is not part of the gh-rest connector's live surface (the
connector's ``execute`` is a stub; there is no ingested catalog), so
before this Task a sub-issue link dropped back to the ``gh`` CLI. These
composites make the link callable through the connector's own dispatch
path.

Two operations, each with one set of attributes (an attribute never
depends on a parameter):

* :func:`sub_issue_add_composite` (``gh.composite.sub_issue_add``) only
  adds a link. It refuses a child that already has a parent and names the
  move operation. The link can be removed again, so it can be undone.
* :func:`sub_issue_move_composite` (``gh.composite.sub_issue_move``) moves
  a child that has a parent under a new parent (GitHub's
  ``replace_parent=true``). The old parent can be in another repository,
  and MEHO links only inside one repository, so it cannot always link the
  child back: the move cannot be undone.

Both issue the write directly on the resolved connector's session
(:meth:`~meho_backplane.connectors.adapters.http.HttpConnector._post_json`
mounted through ``mount_op_path``), the #2255 direct-session substrate,
so they work on a fresh deploy with zero gh catalog ingest.

The child is named by its number
--------------------------------

GitHub's endpoint takes the sub-issue's **database id** (the ``id`` field on
the issue payload), not its number. MEHO takes the child's **number**
instead and reads ``GET /repos/{owner}/{repo}/issues/{sub_issue_number}``
first. That read proves the child is an issue in the target's repository,
and it gives the database id for the link. A database id alone cannot be
checked: GitHub has no call that finds an issue by it.

Governance posture
------------------

Ticket writes: ``safety_level="safe"`` / ``requires_approval=False`` (see
:mod:`._register` and
``docs/decisions/2026-11-02-github-ticket-writes-are-safe.md``). The parent
and the child must both be in the repository the target names
(:func:`._scope.require_target_repo`); anything else is refused before any
call to GitHub. The dispatcher gates each composite via ``policy_gate``
before it runs the handler, and each handler makes one write, so no
``enforce_subop_policy`` seam is needed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from meho_backplane.connectors.github.composites._git import GitRepo
from meho_backplane.connectors.github.composites._issues import current_parent
from meho_backplane.connectors.github.composites._scope import (
    TicketWriteScopeError,
    require_target_repo,
)
from meho_backplane.operations._validate import params_problem

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.github.connector import GitHubRestConnector

__all__ = [
    "MOVE_OP_ID",
    "SubIssueHasParentError",
    "replace_parent_params_problem",
    "sub_issue_add_composite",
    "sub_issue_move_composite",
]

#: The operation that moves a child that already has a parent.
MOVE_OP_ID: Final = "gh.composite.sub_issue_move"

_ISSUE_PATH: Final = "/repos/{owner}/{repo}/issues/{number}"
_SUB_ISSUES_PATH: Final = "/repos/{owner}/{repo}/issues/{number}/sub_issues"


def replace_parent_params_problem(params: dict[str, Any]) -> dict[str, Any] | None:
    """The params check of ``sub_issue_add``: ``replace_parent`` is refused.

    A move is its own operation, so ``sub_issue_add`` never takes a child
    away from its parent.
    """
    if "replace_parent" not in params:
        return None
    return params_problem(
        "replace_parent",
        "no replace_parent: gh.composite.sub_issue_add only links a child that has no parent",
        f"To move a child that has a parent, call {MOVE_OP_ID} with the same "
        "parameters, without replace_parent. Nothing was sent.",
    )


class SubIssueHasParentError(ValueError):
    """``sub_issue_add`` was asked to link a child that already has a parent."""


async def sub_issue_add_composite(
    *,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    connector: GitHubRestConnector,
) -> dict[str, Any]:
    """Link a child that has no parent under a parent via ``POST .../sub_issues``.

    Op-id: ``gh.composite.sub_issue_add``. The parent (``issue_number``) and
    the child (``sub_issue_number``) are both issues of ``owner/repo``, which
    must be the target's repository. A child that already has a parent is
    refused before the write; :data:`MOVE_OP_ID` moves it.

    Returns
    -------
    dict[str, Any]
        ``{"parent": <parent issue payload>, "parent_number": <int>,
        "sub_issue_number": <int>, "sub_issue_id": <int>, "status": "linked"}``.

    Raises
    ------
    TicketWriteScopeError
        ``owner/repo`` is not the target's repository, the target names
        none, or the child is a pull request or has no database id.
    SubIssueHasParentError
        The child already has a parent. Nothing was written.
    httpx.HTTPStatusError
        A non-2xx status from GitHub -- 404 (unknown parent or child), 422.
        Propagates for the dispatcher to map.
    """
    repo, issue_number, sub_issue_number, sub_issue_id = await _read_child(
        operator, target, params, connector
    )
    parent = await current_parent(repo, str(sub_issue_number))
    if parent is not None:
        where = f"{parent.get('repository') or 'an unknown repository'}#{parent.get('number')}"
        raise SubIssueHasParentError(
            f"#{sub_issue_number} in {repo.owner}/{repo.repo} already has the parent "
            f"{where}. Nothing was changed. To move it under #{issue_number}, "
            f"call {MOVE_OP_ID} with the same parameters."
        )
    return await _link(repo, issue_number, sub_issue_number, sub_issue_id, move=False)


async def sub_issue_move_composite(
    *,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    connector: GitHubRestConnector,
) -> dict[str, Any]:
    """Move a child under a new parent via ``POST .../sub_issues`` with ``replace_parent``.

    Op-id: ``gh.composite.sub_issue_move``. The new parent and the child are
    issues of the target's repository, checked as in
    :func:`sub_issue_add_composite`. The old parent can be in another
    repository; GitHub takes the child away from it.

    Returns
    -------
    dict[str, Any]
        The shape of :func:`sub_issue_add_composite`, with ``"status": "moved"``.

    Raises
    ------
    TicketWriteScopeError
        As for :func:`sub_issue_add_composite`.
    httpx.HTTPStatusError
        A non-2xx status from GitHub. Propagates for the dispatcher to map.
    """
    repo, issue_number, sub_issue_number, sub_issue_id = await _read_child(
        operator, target, params, connector
    )
    return await _link(repo, issue_number, sub_issue_number, sub_issue_id, move=True)


async def _read_child(
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    connector: GitHubRestConnector,
) -> tuple[GitRepo, int, int, int]:
    """Check the scope, read the child, and return its database id."""
    require_target_repo(target, params.get("owner"), params.get("repo"))
    repo = GitRepo(connector, target, operator, params["owner"], params["repo"])
    issue_number = int(params["issue_number"])
    sub_issue_number = int(params["sub_issue_number"])

    child = await repo.get(_ISSUE_PATH, number=str(sub_issue_number))
    # A moved issue answers with a redirect to its new repository, so check
    # where the answer comes from, not only what was asked.
    child_repo = str(child.get("repository_url") or "").rsplit("/repos/", 1)[-1]
    if child_repo.lower() != f"{repo.owner}/{repo.repo}".lower():
        raise TicketWriteScopeError(
            f"#{sub_issue_number} is not an issue of {repo.owner}/{repo.repo} "
            f"(GitHub answered for {child_repo or 'an unknown repository'!r})"
        )
    if child.get("pull_request") is not None:
        raise TicketWriteScopeError(
            f"#{sub_issue_number} in {repo.owner}/{repo.repo} is a pull request, not an issue"
        )
    sub_issue_id = child.get("id")
    if not isinstance(sub_issue_id, int) or isinstance(sub_issue_id, bool):
        raise TicketWriteScopeError(
            f"GitHub returned no database id for #{sub_issue_number} in {repo.owner}/{repo.repo}"
        )
    return repo, issue_number, sub_issue_number, sub_issue_id


async def _link(
    repo: GitRepo, issue_number: int, sub_issue_number: int, sub_issue_id: int, *, move: bool
) -> dict[str, Any]:
    body: dict[str, Any] = {"sub_issue_id": sub_issue_id}
    if move:
        body["replace_parent"] = True
    parent = await repo.send("POST", _SUB_ISSUES_PATH, json=body, number=str(issue_number))
    return {
        "parent": parent,
        "parent_number": issue_number,
        "sub_issue_number": sub_issue_number,
        "sub_issue_id": sub_issue_id,
        "status": "moved" if move else "linked",
    }
