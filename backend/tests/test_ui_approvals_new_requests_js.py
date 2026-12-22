# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The new-requests line of the Approvals page, run in the real script (#6932).

The Pending list carries a mark of which requests waited
(``data-baseline-mark``) and the bell's count (``data-baseline``).
``static/src/app/approvals-bell.js`` shows the line when a later bell mark
differs from it, also when the count stays the same (#7020).

No JS test runner ships in this repo. When ``node`` is on the PATH, these
tests run the real script with a fake ``document`` and a fake Alpine. They
feed it the real answers of the list route and the badge route: the list
answer gives the line, and each bell poll swaps in a badge answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql.base import PGDialect

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, ApprovalRequestStatus
from meho_backplane.operations.approval_queue import (
    PendingSet,
    count_pending_since,
    read_pending_set,
)
from meho_backplane.ui.paths import static_src_dir
from meho_backplane.ui.routes.approvals import routes
from tests.test_ui_approvals import (
    _HX_HEADERS,
    _TENANT_A,
    _TENANT_B,
    _authenticated_client,
    _bff_env,  # noqa: F401 -- autouse fixture: pins the BFF env for these tests
    _checked_operator,  # noqa: F401 -- autouse fixture: a checked operator login by default
    _seed_request,
    _seed_session_sync,
    _seed_tenant,
)

_SCRIPT = static_src_dir() / "app" / "approvals-bell.js"

requires_node = pytest.mark.skipif(
    shutil.which("node") is None and os.environ.get("MEHO_REQUIRE_NODE") != "1",
    reason="node not on PATH (set MEHO_REQUIRE_NODE=1 to force)",
)

# Loads the script, starts the bell like Alpine does, then runs the steps.
# A step is {visible, event: "tick" | "visibilitychange", badge}. When the
# bell polls, the step's badge answer is swapped into the badge. The answer
# per step is [polled, line hidden, line text].
_DRIVER = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const input = JSON.parse(process.argv[2]);
const tag = /<div[^>]*data-approvals-new-notice[^>]*>/.exec(input.list);
let notice = null;
if (tag) {
  const baseline = /data-baseline="([^"]*)"/.exec(tag[0]);
  const mark = /data-baseline-mark="([^"]*)"/.exec(tag[0]);
  const text = { textContent: "" };
  notice = {
    hidden: / hidden[ >]/.test(tag[0]),
    dataset: { ...(baseline && { baseline: baseline[1] }), ...(mark && { baselineMark: mark[1] }) },
    querySelector: (sel) => (sel === "[data-approvals-new-notice-text]" ? text : null),
    text,
  };
}
const listeners = {};
const dispatched = [];
let timer = null;
let bell = null;
const document = {
  visibilityState: "visible",
  addEventListener: (name, fn) => { (listeners[name] = listeners[name] || []).push(fn); },
  removeEventListener: () => {},
  querySelector: (sel) => (sel === "[data-approvals-new-notice]" ? notice : null),
  getElementById: () => null,
  body: { dispatchEvent: (event) => dispatched.push(event.type) },
};
const fire = (name, event) => (listeners[name] || []).forEach((fn) => fn(event));
class CustomEvent { constructor(type) { this.type = type; } }
const window = { setInterval: (fn) => { timer = fn; return 1; }, clearInterval: () => {} };
const Alpine = { data: (name, factory) => { bell = factory(); } };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  document, window, Alpine, CustomEvent,
});
fire("alpine:init", {});
bell.init();
const out = input.steps.map((step) => {
  document.visibilityState = step.visible ? "visible" : "hidden";
  dispatched.length = 0;
  if (step.event === "tick") timer(); else fire("visibilitychange", {});
  const polled = dispatched.includes("meho:approval-badge-poll");
  if (polled) {
    const count = /data-pending-count="([^"]*)"/.exec(step.badge)[1];
    const mark = /data-pending-mark="([^"]*)"/.exec(step.badge);
    const counter = { dataset: { pendingCount: count, ...(mark && { pendingMark: mark[1] }) } };
    const target = {
      id: "topbar-approvals-badge",
      querySelector: (sel) => (sel === "[data-pending-count]" ? counter : null),
    };
    fire("htmx:afterSwap", { detail: { target } });
  }
  return [polled, notice ? notice.hidden : null, notice ? notice.text.textContent : null];
});
process.stdout.write(JSON.stringify(out));
"""

_SHOWN_ONE = [True, False, "1 new request."]


def _run(list_html: str, steps: list[dict[str, object]]) -> list[list[object]]:
    result = subprocess.run(
        ["node", "-e", _DRIVER, str(_SCRIPT), json.dumps({"list": list_html, "steps": steps})],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    answer: list[list[object]] = json.loads(result.stdout)
    return answer


def _poll(badge: str) -> dict[str, object]:
    """A visible tick of the bell's timer, answered with *badge*."""
    return {"visible": True, "event": "tick", "badge": badge}


def _badge(client: TestClient) -> str:
    response = client.get("/ui/approvals/badge", headers=_HX_HEADERS)
    assert response.status_code == 200, response.text
    return response.text


def _get(client: TestClient, url: str) -> str:
    headers = _HX_HEADERS if url.startswith("/ui/approvals/list") else {}
    response = client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    return response.text


def _seed() -> uuid.UUID:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_request(tenant_id=_TENANT_A, op_id="pending.first", work_ref="gh:evoila/meho#1")
    return _seed_session_sync(tenant_id=_TENANT_A)


@requires_node
def test_a_request_after_the_list_fetch_shows_one_new_request() -> None:
    session_id = _seed()
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        list_html = _get(client, "/ui/approvals/list?tab=pending")
        _seed_request(tenant_id=_TENANT_A, op_id="pending.new")
        badge = _badge(client)

    assert _run(list_html, [_poll(badge)]) == [_SHOWN_ONE]


@requires_node
def test_a_request_before_the_first_poll_after_a_page_load_shows() -> None:
    session_id = _seed()
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        page = _get(client, "/ui/approvals?tab=pending")
        _seed_request(tenant_id=_TENANT_A, op_id="pending.new")
        badge = _badge(client)

    assert _run(page, [_poll(badge)]) == [_SHOWN_ONE]


@requires_node
def test_requests_while_the_tab_is_hidden_show_when_it_is_shown() -> None:
    session_id = _seed()
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        list_html = _get(client, "/ui/approvals/list?tab=pending")
        for i in range(3):
            _seed_request(tenant_id=_TENANT_A, op_id=f"pending.new.{i}")
        badge = _badge(client)

    steps: list[dict[str, object]] = [
        {"visible": False, "event": "tick", "badge": None},
        {"visible": True, "event": "visibilitychange", "badge": badge},
    ]
    assert _run(list_html, steps) == [[False, True, ""], [True, False, "3 new requests."]]


def _show_url(client: TestClient) -> str:
    """The URL the "Show" button of a drawn Pending list fetches."""
    body = _get(client, "/ui/approvals/list?tab=pending")
    match = re.search(r'data-approvals-new-notice.*?hx-get="([^"]+)"', body, re.DOTALL)
    assert match is not None
    return match.group(1)


@requires_node
@pytest.mark.parametrize(
    "url",
    [
        "show",
        # A tab click and a decision in the page both fetch this URL.
        "/ui/approvals/list?tab=pending",
        "/ui/approvals/list?tab=pending&order=newest",
        "/ui/approvals/list?tab=pending&order=oldest",
        "/ui/approvals/list?tab=pending&work_ref=gh:evoila/meho%231",
    ],
    ids=["show", "tab-or-decision", "order-newest", "order-oldest", "work-ref"],
)
def test_each_list_fetch_shows_the_line_for_a_later_request(url: str) -> None:
    session_id = _seed()
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        if url == "show":
            url = _show_url(client)
        list_html = _get(client, url)
        _seed_request(tenant_id=_TENANT_A, op_id="pending.new")
        badge = _badge(client)

    assert _run(list_html, [_poll(badge)]) == [_SHOWN_ONE]


@requires_node
def test_the_same_count_keeps_the_line_hidden() -> None:
    session_id = _seed()
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        list_html = _get(client, "/ui/approvals/list?tab=pending")
        badge = _badge(client)

    assert _run(list_html, [_poll(badge), _poll(badge)]) == [[True, True, ""]] * 2


@requires_node
@pytest.mark.parametrize("missing", ["list", "badge"])
def test_a_line_without_both_marks_stays_hidden(missing: str) -> None:
    """An answer without a mark (an older server during an upgrade) shows nothing."""
    session_id = _seed()
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        list_html = _get(client, "/ui/approvals/list?tab=pending")
        _seed_request(tenant_id=_TENANT_A, op_id="pending.new")
        badge = _badge(client)
    if missing == "list":
        list_html = re.sub(r' data-baseline-mark="\w+"', "", list_html)
    else:
        badge = re.sub(r' data-pending-mark="\w+"', "", badge)

    assert _run(list_html, [_poll(badge)]) == [[True, True, ""]]


def _decide(request_id: uuid.UUID) -> None:
    """Another person decides *request_id*."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.id == request_id)
                .values(status=ApprovalRequestStatus.APPROVED.value)
            )

    asyncio.run(_do())


_CHANGED = [True, False, "The waiting list changed."]


@requires_node
def test_one_new_and_one_decided_request_in_the_same_poll_shows_the_line() -> None:
    """The count stays the same; the waiting requests do not."""
    session_id = _seed()
    decided = _seed_request(tenant_id=_TENANT_A, op_id="pending.decided")
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        list_html = _get(client, "/ui/approvals/list?tab=pending")
        before = _badge(client)
        _seed_request(tenant_id=_TENANT_A, op_id="pending.new")
        _decide(decided)
        after = _badge(client)

    assert 'data-pending-count="2"' in before
    assert 'data-pending-count="2"' in after
    assert _run(list_html, [_poll(before), _poll(after)]) == [[True, True, ""], _CHANGED]


@requires_node
def test_a_request_decided_by_another_person_shows_the_line() -> None:
    session_id = _seed()
    decided = _seed_request(tenant_id=_TENANT_A, op_id="pending.decided")
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        list_html = _get(client, "/ui/approvals/list?tab=pending")
        _decide(decided)
        badge = _badge(client)

    assert _run(list_html, [_poll(badge)]) == [_CHANGED]


@requires_node
def test_a_change_in_another_tenant_keeps_the_line_hidden() -> None:
    session_id = _seed()
    _seed_tenant(_TENANT_B, "tenant-b")
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        list_html = _get(client, "/ui/approvals/list?tab=pending")
        _seed_request(tenant_id=_TENANT_B, op_id="pending.other-tenant")
        badge = _badge(client)

    assert _run(list_html, [_poll(badge)]) == [[True, True, ""]]


@requires_node
def test_a_request_that_arrives_while_the_rows_are_read_shows_the_line() -> None:
    """The mark is taken before the rows: once too often, never too seldom."""
    session_id = _seed()
    real = routes.pending_chain_positions

    async def _arrives_first(*args: Any, **kwargs: Any) -> Any:
        async with get_sessionmaker()() as session, session.begin():
            row = (await session.execute(select(ApprovalRequest))).scalars().first()
            assert row is not None
            values = {c.key: getattr(row, c.key) for c in ApprovalRequest.__table__.columns}
            session.add(ApprovalRequest(**{**values, "id": uuid.uuid4()}))
        return await real(*args, **kwargs)

    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        with patch.object(routes, "pending_chain_positions", new=_arrives_first):
            list_html = _get(client, "/ui/approvals/list?tab=pending")
        badge = _badge(client)

    assert _run(list_html, [_poll(badge)]) == [_SHOWN_ONE]


# ---------------------------------------------------------------------------
# "Show" keeps the pages opened with "Load more" (#7020)
# ---------------------------------------------------------------------------

_T0 = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)


def _ops(body: str) -> list[str]:
    return re.findall(r'aria-label="Review approval request for ([^"]+)"', body)


def _shown(body: str) -> str:
    """The row count the pager holds; "Show" sends it (``hx-include``)."""
    values = re.findall(r'name="shown" value="(\d+)"', body)
    assert len(values) == 1
    return str(values[0])


def _show_request(list_html: str, pager_html: str) -> str:
    """The URL a click on "Show" fetches, with the fields its ``hx-include`` adds."""
    line = re.search(r"data-approvals-new-notice.*?</button>", list_html, re.DOTALL)
    assert line is not None
    assert "[name='shown']" in line.group(0)
    url = re.search(r'hx-get="([^"]+)"', line.group(0))
    assert url is not None
    return f"{html.unescape(url.group(1))}&shown={_shown(pager_html)}"


def _load_more_url(body: str) -> str:
    match = re.search(r'hx-get="([^"]*partial=rows)"', body)
    assert match is not None
    return html.unescape(match.group(1))


def _seed_queue(count: int) -> list[uuid.UUID]:
    """*count* waiting requests, ``old.000`` the oldest."""
    _seed_tenant(_TENANT_A, "tenant-a")
    return [
        _seed_request(
            tenant_id=_TENANT_A, op_id=f"old.{i:03d}", created_at=_T0 + timedelta(minutes=i)
        )
        for i in range(count)
    ]


def test_show_keeps_the_open_pages_and_adds_the_new_requests() -> None:
    """Two open pages; a request arrives and an unopened one is decided."""
    ids = _seed_queue(60)
    _seed_tenant(_TENANT_B, "tenant-b")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        page_one = _get(client, "/ui/approvals/list?tab=pending")
        page_two = _get(client, _load_more_url(page_one))
        open_rows = _ops(page_one) + _ops(page_two)
        _seed_request(tenant_id=_TENANT_A, op_id="pending.new", created_at=datetime.now(UTC))
        _decide(ids[0])
        # Requests of another tenant add no row and are never in the list.
        _seed_request(tenant_id=_TENANT_B, op_id="other.tenant", created_at=datetime.now(UTC))
        answer = _get(client, _show_request(page_one, page_two))
        rest = _get(client, _load_more_url(answer))
        hidden_again = _badge(client)

    assert len(open_rows) == 50
    assert _ops(answer) == ["pending.new", *open_rows]
    # "Load more" goes on right after the last open row: none twice, none lost.
    assert _ops(rest) == [f"old.{i:03d}" for i in range(9, 0, -1)]
    assert _shown(answer) == "51"
    # The new answer has the new mark, so the line is hidden again.
    mark = re.search(r'data-pending-mark="(\w+)"', hidden_again)
    assert mark is not None
    assert f'data-baseline-mark="{mark.group(1)}"' in answer


def test_show_draws_at_most_the_cap_and_load_more_goes_on() -> None:
    _seed_queue(40)
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with (
        respx.mock(assert_all_called=False),
        patch.object(routes, "_SHOW_MAX_ROWS", 30),
    ):
        client = _authenticated_client(session_id)
        answer = _get(client, "/ui/approvals/list?tab=pending&shown=999999999")
        rest = _get(client, _load_more_url(answer))

    assert [*_ops(answer), *_ops(rest)] == [f"old.{i:03d}" for i in range(39, -1, -1)]
    assert len(_ops(answer)) == 30


@pytest.mark.parametrize(
    "query",
    ["shown=-1", "shown=x", "since=yesterday", "since=2026-06-15T12:00:00", "shown=5&since="],
)
def test_a_wrong_show_value_is_refused(query: str) -> None:
    session_id = _seed()
    with respx.mock(assert_all_called=False):
        response = _authenticated_client(session_id).get(
            f"/ui/approvals/list?tab=pending&{query}", headers=_HX_HEADERS
        )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    ("url", "queries"),
    [
        ("/ui/approvals/list?tab=pending", 1),
        ("/ui/approvals?tab=pending", 1),
        ("/ui/approvals/badge", 1),
        ("/ui/approvals/list?tab=pending&partial=rows", 0),
        ("/ui/approvals/list?tab=approved", 0),
        ("/ui/approvals/list?tab=pending&work_ref=a%0Ab", 0),
    ],
)
def test_only_an_answer_with_the_line_reads_the_mark(url: str, queries: int) -> None:
    session_id = _seed()
    reads = AsyncMock(return_value=PendingSet(count=1, mark="m"))
    with (
        respx.mock(assert_all_called=False),
        patch.object(routes, "read_pending_set", new=reads),
    ):
        # Without the htmx header ``/ui/approvals`` is the page, not the bell's panel.
        headers = {} if url.startswith("/ui/approvals?") else _HX_HEADERS
        response = _authenticated_client(session_id).get(url, headers=headers)
    assert response.status_code == (422 if "work_ref" in url else 200), response.text
    assert reads.await_count == queries


@pytest.mark.parametrize(
    ("stored_ref", "typed_ref"),
    [
        ("CHG-123", "  CHG-123  "),
        ("Ä-1", "A\u0308-1"),
    ],
    ids=["whitespace", "nfd-unicode"],
)
def test_show_with_non_canonical_work_ref_counts_new_matching_requests(
    stored_ref: str, typed_ref: str
) -> None:
    """``count_pending_since`` and "Show" use ``work_ref_filter_values`` like ``list_pending``."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    for i in range(30):
        _seed_request(
            tenant_id=_TENANT_A,
            op_id=f"old.{i:03d}",
            work_ref=stored_ref,
            created_at=_T0 + timedelta(minutes=i),
        )
    # Non-matching work_ref and cross-tenant rows must not inflate the count.
    _seed_request(
        tenant_id=_TENANT_A,
        op_id="other.ref",
        work_ref="CHG-999",
        created_at=_T0 + timedelta(minutes=31),
    )
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    encoded_ref = quote(typed_ref, safe="")

    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        page_one = _get(
            client, f"/ui/approvals/list?tab=pending&order=newest&work_ref={encoded_ref}"
        )
        open_rows = _ops(page_one)
        since = datetime.now(UTC) - timedelta(seconds=1)
        _seed_request(
            tenant_id=_TENANT_A,
            op_id="pending.new",
            work_ref=stored_ref,
            created_at=datetime.now(UTC),
        )
        _seed_request(
            tenant_id=_TENANT_A,
            op_id="other.ref.new",
            work_ref="CHG-999",
            created_at=datetime.now(UTC),
        )
        _seed_request(
            tenant_id=_TENANT_B,
            op_id="other.tenant.new",
            work_ref=stored_ref,
            created_at=datetime.now(UTC),
        )
        show_url = f"{_show_request(page_one, page_one)}&work_ref={encoded_ref}"
        answer = _get(client, show_url)

    async def _direct_count() -> int:
        async with get_sessionmaker()() as db_session:
            return await count_pending_since(
                db_session, tenant_id=_TENANT_A, since=since, work_ref=typed_ref
            )

    assert asyncio.run(_direct_count()) == 1
    assert len(open_rows) == 25
    assert _ops(answer) == ["pending.new", *open_rows]
    assert _shown(answer) == "26"


def test_read_pending_set_uses_single_row_aggregate_on_postgresql() -> None:
    """On PostgreSQL, ``read_pending_set`` computes count + 128-bit XOR digest in 1 SQL row."""
    executed_sql: list[str] = []

    def _pg_session(row: tuple[int, int, int]) -> AsyncMock:
        conn = MagicMock()
        conn.dialect.name = "postgresql"
        result = MagicMock()
        result.one.return_value = row

        async def _execute(stmt: Any) -> MagicMock:
            executed_sql.append(str(stmt.compile(dialect=PGDialect())))
            return result

        session = AsyncMock()
        session.connection = AsyncMock(return_value=conn)
        session.execute = AsyncMock(side_effect=_execute)
        return session

    async def _run_pg() -> tuple[PendingSet, PendingSet, PendingSet, PendingSet]:
        empty = await read_pending_set(_pg_session((0, 0, 0)), tenant_id=_TENANT_A)
        first = await read_pending_set(_pg_session((2, 111, -222)), tenant_id=_TENANT_A)
        same = await read_pending_set(_pg_session((2, 111, -222)), tenant_id=_TENANT_A)
        swapped = await read_pending_set(_pg_session((2, 333, -444)), tenant_id=_TENANT_A)
        return empty, first, same, swapped

    empty, first, same, swapped = asyncio.run(_run_pg())
    assert empty == PendingSet(count=0, mark=hashlib.sha256(b"").hexdigest()[:32])
    assert first.count == 2
    assert len(first.mark) == 32
    assert first == same
    assert first.mark != empty.mark
    assert first.mark != swapped.mark
    assert len(executed_sql) == 4
    sql = executed_sql[0].lower()
    assert "count(*)" in sql
    assert "bit_xor(" in sql
    assert "md5(approval_request.id::text)" in sql
    assert "approval_request.tenant_id" in sql
    assert "approval_request.status" in sql


@requires_node
def test_bell_script_ignores_notice_without_text_slot() -> None:
    """A notice element missing ``[data-approvals-new-notice-text]`` does not throw."""
    driver = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const listeners = {};
const notice = {
  hidden: true,
  dataset: { baseline: "1", baselineMark: "mark-old" },
  querySelector: () => null,
};
const document = {
  visibilityState: "visible",
  addEventListener: (name, fn) => { (listeners[name] = listeners[name] || []).push(fn); },
  removeEventListener: () => {},
  querySelector: (sel) => (sel === "[data-approvals-new-notice]" ? notice : null),
  getElementById: () => null,
  body: { dispatchEvent: () => {} },
};
const window = { setInterval: () => 1, clearInterval: () => {} };
const Alpine = { data: () => {} };
class CustomEvent { constructor(type) { this.type = type; } }
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  document, window, Alpine, CustomEvent,
});
const badge = { dataset: { pendingCount: "2", pendingMark: "mark-new" } };
const target = {
  id: "topbar-approvals-badge",
  querySelector: (sel) => (sel === "[data-pending-count]" ? badge : null),
};
(listeners["htmx:afterSwap"] || []).forEach((fn) => fn({ detail: { target } }));
process.stdout.write(JSON.stringify({ hidden: notice.hidden }));
"""
    result = subprocess.run(
        ["node", "-e", driver, str(_SCRIPT)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert json.loads(result.stdout) == {"hidden": True}
