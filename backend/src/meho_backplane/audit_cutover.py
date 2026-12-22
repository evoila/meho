# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Decide which REST and MCP request rows still go into ``audit_log`` (#3757).

Before this change, every authenticated REST request and every MCP tool
call or resource read wrote one ``legacy_request`` row. Most of those rows
are routine: a list, a search, a page view. They made the audit counters
mean "requests", not "actions and decisions".

When request counting is on (``REQUEST_USAGE_RETENTION_DAYS`` is set),
the two wrapper writers
(:class:`~meho_backplane.audit.AuditMiddleware` and the MCP handlers that
call :func:`~meho_backplane.mcp.audit.write_mcp_audit_row`) ask
:func:`wrapper_row_class` what to write. The rules, in order:

1. A classified writer already wrote a row for this request in the
   caller's name (the dispatcher, an approval decision, a topology edit,
   ...): write nothing. That row is the record; a wrapper row would count
   it twice. A row under another identity (a system job's name) does not
   count: the wrapper row stays, so the record still says who called.
2. The request was refused (HTTP 401 / 403): write a ``policy_decision``
   row. A refusal is a decision, so it stays on the record.
3. The request is routine (a read, a search, a list, a resource read, a
   preview or dry run, a heartbeat) or ran an operation through the
   dispatcher: write nothing. The request usage event (#3734) records it.
4. Any other 4xx (validation failure, not found, conflict): write
   nothing. Nothing changed.
5. Anything else is a MEHO change with no record of its own (create a
   target, enable a connector, ...), or a failed one (5xx): write an
   ``operation_execution`` row.

With request counting off, every wrapper row is still written as
``legacy_request``.

Fail-closed gate
----------------

Routine activity is recorded only as request usage events after the
cutover, and those are written only when ``REQUEST_USAGE_RETENTION_DAYS``
is set. So the cutover follows request counting: with no usage events,
routine activity would leave no record at all, and the wrapper keeps
writing its ``legacy_request`` rows. There is no switch of its own. The
code-side gates
(every writer declares its class, readers moved to usage events, routine
route lists match the app) are pinned by ``tests/cross/test_audit_wrapper_cutover.py``.

How rule 1 knows
----------------

The wrapper opens a scope (:func:`open_classified_record_scope`) for one
request or one MCP call. A SQLAlchemy ``init`` listener on
:class:`~meho_backplane.db.models.AuditLog` notes, on the scope, every
row built with a class other than ``legacy_request`` and the
``operator_sub`` it names. A built row does not count yet. It counts
once its session commits: a ``Session`` ``after_commit`` listener moves
the rows that session holds from "built" to "committed". A row whose
transaction rolls back never commits, so it never counts, and the wrapper
still writes the row for the failed attempt. The wrapper then asks
whether a committed row is the caller's. The scope object is shared by
reference, so code that runs in a copied context (a thread pool, a task
group, the greenlet SQLAlchemy runs the sync session in) still marks the
same scope.

How rule 3 knows about a dry run
--------------------------------

Some write routes and ``write`` tools have a dry-run branch (a topology
bulk import, a connector ingest, a kb ingest). The route or tool is not
routine, but a dry run changes nothing, so the branch calls
:func:`note_preview`. The call is then routine unless it was refused.

What a kept record carries
--------------------------

The wrapper row carried the request's lineage: the agent session, the
delegated actor (RFC 8693 ``act.sub``), the parent record, the request id
and the work reference. Many domain writers (a connector edit, a topology
edit, ...) leave those columns empty. After the cutover their row is the
only one, so the same listener fills each empty lineage column from the
request context. A value the writer set is kept. Outside a scope (a
system job, an async run that finishes after the response) nothing is
filled; with request counting off nothing is filled either.
"""

from __future__ import annotations

import uuid
from contextvars import ContextVar, Token
from typing import Any, Final

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from meho_backplane.auth.current_tenant import tenant_role_source_from_context
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.operations._audit import (
    CLI_COMMAND_KEY,
    SESSION_FROM_CLIENT_KEY,
    client_command_var,
    client_session_id_var,
    parent_audit_id_var,
    resolve_audit_session_id,
    session_is_from_client,
    work_ref_var,
)
from meho_backplane.request_usage.collector import current_request_id
from meho_backplane.settings import get_settings

__all__ = [
    "DISPATCH_ROUTES",
    "MCP_ROUTINE_OP_CLASSES",
    "ROUTINE_POST_ROUTES",
    "classified_record_id",
    "classified_record_seen",
    "close_classified_record_scope",
    "is_refusal_receipt",
    "mcp_tool_is_routine",
    "note_preview",
    "note_request_record",
    "open_classified_record_scope",
    "request_is_preview",
    "rest_request_is_routine",
    "suppress_wrapper_write",
    "wrapper_row_class",
    "wrapper_rows_retired",
]

#: HTTP methods that never change state.
_SAFE_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD", "OPTIONS"})

#: POST route templates that only read (searches, queries, previews) or are
#: machine reports (a liveness heartbeat, a runner's check results).
#: ``tests/cross/test_audit_wrapper_cutover.py`` checks that each one exists.
ROUTINE_POST_ROUTES: Final[frozenset[str]] = frozenset(
    {
        "/api/v1/addons/pairings/{name}/heartbeat",
        "/api/v1/ask_docs",
        "/api/v1/audit/class-counts",
        "/api/v1/audit/query",
        "/api/v1/checks/results",
        "/api/v1/memory/search",
        "/api/v1/operations/preview",
        "/api/v1/operations/result-query",
        "/api/v1/read_docs",
        "/api/v1/retrieve",
        "/api/v1/search_docs",
        "/ui/connectors/import",
        "/ui/conventions/preview",
        "/ui/corpus/chunks/{collection_key}/{chunk_id}",
        "/ui/corpus/search",
        "/ui/kb/editor-preview",
        "/ui/kb/search",
        "/ui/memory/preview",
        "/ui/operations/preview",
        "/ui/retrieval/diagnostics",
        "/ui/retrieval/usage",
        "/ui/runbooks/preview",
        "/ui/scheduler/validate-cron",
    },
)

#: Routes that run an operation through the dispatcher. The dispatcher
#: writes the execution or policy row; an async run writes it later, after
#: the response, so rule 1 cannot see it yet.
DISPATCH_ROUTES: Final[frozenset[str]] = frozenset(
    {"/api/v1/operations/call", "/ui/operations/call"},
)

#: MCP tool ``op_class`` values that never need a wrapper row: reads, audit
#: queries, and ``call_operation`` (``tool_call``), whose record is the
#: dispatcher's.
MCP_ROUTINE_OP_CLASSES: Final[frozenset[str]] = frozenset({"read", "audit_query", "tool_call"})

#: HTTP statuses that mean "refused".
_DENIED_STATUSES: Final[frozenset[int]] = frozenset({401, 403})


class _ClassifiedRecords:
    """Mutable marker for one request: which classified rows were built and committed?"""

    __slots__ = (
        "built",
        "committed_ids",
        "committed_subs",
        "preview",
        "refusal_record",
        "request_record",
        "wrapper_suppressed",
    )

    def __init__(self) -> None:
        #: Rows built in this scope that have not committed yet, with the
        #: caller each names and whether it is an ``operation_execution`` row.
        self.built: dict[AuditLog, tuple[str, bool]] = {}
        #: Callers named by a committed classified row.
        self.committed_subs: set[str] = set()
        #: The receipt row for each caller: its id, and whether it is an
        #: ``operation_execution`` row. See :func:`classified_record_id`.
        self.committed_ids: dict[str, tuple[uuid.UUID, bool]] = {}
        #: The request ran a dry-run branch and changed nothing.
        self.preview = False
        #: The id of the request's own row, committed by the route
        #: (:func:`note_request_record`).
        self.request_record: uuid.UUID | None = None
        #: The id of a pre-policy refusal row committed in this scope, so
        #: MCP request accounting keeps 400/404 instead of 500.
        self.refusal_record: uuid.UUID | None = None
        #: True when flood control intentionally suppressed audit writes for
        #: this request; suppresses wrapper rows without inventing a receipt.
        self.wrapper_suppressed = False


_current_scope: ContextVar[_ClassifiedRecords | None] = ContextVar(
    "audit_classified_record_scope",
    default=None,
)


def wrapper_rows_retired() -> bool:
    """Return whether routine wrapper rows are retired: request counting is on.

    The usage event is the record of a routine request, so the rows go
    only when usage events are written (``REQUEST_USAGE_RETENTION_DAYS``
    set). Settings that cannot load count as "off", so the fallback is the
    old behaviour (write every wrapper row), never a silent gap.
    """
    try:
        return get_settings().request_usage_retention_days is not None
    except Exception:
        return False


def open_classified_record_scope() -> Token[_ClassifiedRecords | None]:
    """Start watching for classified rows in this request or MCP call."""
    return _current_scope.set(_ClassifiedRecords())


def close_classified_record_scope(token: Token[_ClassifiedRecords | None]) -> None:
    """Stop watching; restore the outer scope."""
    try:
        _current_scope.reset(token)
    except ValueError:
        # Reset from another context: still clear this one.
        _current_scope.set(None)


def classified_record_seen(operator_sub: str) -> bool:
    """Return whether code in the open scope committed a classified row for this caller."""
    scope = _current_scope.get()
    return scope is not None and operator_sub in scope.committed_subs


def classified_record_id(operator_sub: str) -> uuid.UUID | None:
    """Return the id of the classified row that records this caller's change, or ``None``.

    This is the first ``operation_execution`` row committed for the
    caller. When there is none, it is the first committed classified row
    of any class. A change can save another row first: a call allowed by
    a standing grant saves its ``approval_decision`` row before the
    operation runs, and the receipt must still name the execution row.

    The audit middleware sends it back as the request's audit receipt
    (#4976): this row is the record of the change, with or without the
    cutover.
    """
    scope = _current_scope.get()
    if scope is None:
        return None
    if scope.request_record is not None:
        return scope.request_record
    receipt = scope.committed_ids.get(operator_sub)
    return None if receipt is None else receipt[0]


def note_preview() -> None:
    """Mark the open request or MCP call as a preview: it changed nothing.

    A write route or ``write`` tool calls this on its dry-run branch. The
    call is then routine (rule 3); a refusal still writes its decision
    row. Outside a scope this does nothing.
    """
    scope = _current_scope.get()
    if scope is not None:
        scope.preview = True


def note_request_record(audit_id: uuid.UUID, *, refusal: bool = False) -> None:
    """Note that the route committed the request's own row with *audit_id*.

    A route that commits its change and the request's row in one
    transaction calls this after the commit. The wrapper then writes no
    row, with the cutover on or off, and names *audit_id* as the receipt.
    Pass ``refusal=True`` for pre-policy refusal rows so MCP request
    accounting distinguishes them from executed-operation failures.
    Outside a scope this does nothing.
    """
    scope = _current_scope.get()
    if scope is not None:
        scope.request_record = audit_id
        if refusal:
            scope.refusal_record = audit_id


def suppress_wrapper_write() -> None:
    """Suppress wrapper audit rows for the open request without inventing a receipt.

    Used by pre-policy flood control so excess rejected requests do not
    fall through into ``legacy_request`` or wrapper ``policy_decision`` rows.
    Outside a scope this does nothing.
    """
    scope = _current_scope.get()
    if scope is not None:
        scope.wrapper_suppressed = True


def is_refusal_receipt(audit_id: Any) -> bool:
    """Return True when *audit_id* matches the open scope's pre-policy refusal receipt."""
    scope = _current_scope.get()
    if scope is None or scope.refusal_record is None or audit_id is None:
        return False
    return str(audit_id) == str(scope.refusal_record)


def request_is_preview() -> bool:
    """Return whether code in the open scope marked the request as a preview."""
    scope = _current_scope.get()
    return scope is not None and scope.preview


def _request_lineage() -> dict[str, Any]:
    """Return the lineage columns the wrapper row would carry for this request."""
    return {
        "agent_session_id": resolve_audit_session_id(),
        "actor_sub": resolve_actor_sub(),
        "parent_audit_id": parent_audit_id_var.get(),
        "request_id": current_request_id(),
        "work_ref": work_ref_var.get(),
    }


def _fill_request_lineage(kwargs: dict[str, Any]) -> None:
    """Fill each lineage column the writer left empty from the request context."""
    for column, value in _request_lineage().items():
        if value is not None and kwargs.get(column) is None:
            kwargs[column] = value


def _fill_tenant_role_source(kwargs: dict[str, Any]) -> None:
    """Add the role-source marker of the request to a payload that lacks it.

    A platform admin working in a tenant without a role group there has
    the marker bound for the whole request (#5239). The wrapper writers
    read it themselves; a writer that composes its own payload gets it
    here, so the marker is on the record also when its row is the only one
    (the wrapper row retired). A value the writer set is kept. The payload
    is copied, not changed in place: the writer may still hold it.
    """
    marker = tenant_role_source_from_context()
    if not marker:
        return
    payload = kwargs.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict) or any(key in payload for key in marker):
        return
    kwargs["payload"] = {**payload, **marker}


@event.listens_for(AuditLog, "init")
def _note_classified_record(_target: AuditLog, _args: Any, kwargs: dict[str, Any]) -> None:
    """Record whose row it is when a row with a non-legacy class is built.

    The row also gets the request's role-source marker when its writer
    left it out, and after the cutover it inherits the request's lineage
    (see the module docstring). SQLAlchemy passes ``kwargs`` so that the
    listener may change it in place before ``__init__`` runs.
    """
    scope = _current_scope.get()
    if scope is None:
        return
    event_class = kwargs.get("event_class")
    operator_sub = kwargs.get("operator_sub")
    if (
        event_class is None
        or event_class == AuditEventClass.LEGACY_REQUEST
        or not isinstance(operator_sub, str)
    ):
        return
    scope.built[_target] = (operator_sub, event_class == AuditEventClass.OPERATION_EXECUTION)
    _fill_tenant_role_source(kwargs)
    if wrapper_rows_retired():
        _fill_request_lineage(kwargs)


@event.listens_for(AuditLog, "init")
def _mark_client_session(_target: AuditLog, _args: Any, kwargs: dict[str, Any]) -> None:
    """Mark a row whose ``agent_session_id`` is the CLI login session.

    The row gets ``payload["session_from_client"] = True`` when no agent run
    or MCP session is bound and its session id is the one the CLI sent in
    ``Meho-Session-Id``. Registered after :func:`_note_classified_record`,
    so it also sees a session id that listener filled in. It marks the rows
    written in the request that sent the header. The decision rows of a
    parked request are written later, so ``_write_audit_row`` in
    :mod:`meho_backplane.operations.approval_queue` sets the key itself from
    ``request.session_from_client``.
    """
    if not session_is_from_client():
        return
    if kwargs.get("agent_session_id") != client_session_id_var.get():
        return
    payload = kwargs.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return
    marked = {**payload, SESSION_FROM_CLIENT_KEY: True}
    command = client_command_var.get()
    if command is not None:
        marked[CLI_COMMAND_KEY] = command
    kwargs["payload"] = marked


@event.listens_for(Session, "after_commit")
def _note_committed_records(session: Session) -> None:
    """Count the classified rows this session just committed as records.

    The listener runs on the sync ``Session`` under every
    :class:`~sqlalchemy.ext.asyncio.AsyncSession`, in the caller's
    context, so it sees the request's scope. A row that never commits
    (its transaction rolled back, or its session closed) stays in
    ``built`` and never counts.
    """
    scope = _current_scope.get()
    if scope is None or not scope.built:
        return
    for row in [row for row in scope.built if row in session]:
        operator_sub, is_execution = scope.built.pop(row)
        scope.committed_subs.add(operator_sub)
        # The identity key, not ``row.id``: reading an attribute after a
        # commit can load the row again from the database.
        identity = inspect(row).identity
        if not identity or not isinstance(identity[0], uuid.UUID):
            continue
        # Keep the first row; replace it only with the first execution row.
        current = scope.committed_ids.get(operator_sub)
        if current is None or (is_execution and not current[1]):
            scope.committed_ids[operator_sub] = (identity[0], is_execution)


def rest_request_is_routine(method: str, route_template: str | None) -> bool:
    """Return whether a REST request needs no wrapper row when it is not refused."""
    if method.upper() in _SAFE_METHODS:
        return True
    return route_template in ROUTINE_POST_ROUTES or route_template in DISPATCH_ROUTES


def mcp_tool_is_routine(op_class: str) -> bool:
    """Return whether an MCP tool call needs no wrapper row when it is not refused."""
    return op_class in MCP_ROUTINE_OP_CLASSES


def wrapper_row_class(
    *,
    status_code: int,
    routine: bool,
    operator_sub: str,
) -> AuditEventClass | None:
    """Return the class of the wrapper row to write, or ``None`` for no row.

    See the module docstring for the rules. ``operator_sub`` is the caller
    the wrapper row would name; only a committed classified row in that
    name counts as the record. A request that ran a dry-run branch
    (:func:`note_preview`) counts as routine. With request counting off
    this is always ``legacy_request``. A route that committed the request's own
    row (:func:`note_request_record`) gets no wrapper row in either mode.
    """
    scope = _current_scope.get()
    if scope is not None and (scope.request_record is not None or scope.wrapper_suppressed):
        return None
    if not wrapper_rows_retired():
        return AuditEventClass.LEGACY_REQUEST
    if classified_record_seen(operator_sub):
        return None
    if status_code in _DENIED_STATUSES:
        return AuditEventClass.POLICY_DECISION
    if routine or request_is_preview() or 400 <= status_code < 500:
        return None
    return AuditEventClass.OPERATION_EXECUTION
