# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/ui/approvals`` in a real browser: who may decide a request, and what the page says.

The app is the production app (:data:`meho_backplane.main.app`) with all of
its middleware, so a refused page and the security headers are the real ones.
Nothing here reaches a target: the run of an approved operation is
:class:`_Runs`, a stand-in that stores a result as the real run does. The
rules behind the page are tested in ``test_ui_approvals*.py``.

Every window is watched (:func:`_window`): a script error, a line in the
browser's error log (Chromium writes a blocked content there too) and an
answer with an error status fail the test. A test that wants a refusal names
it with :func:`_refused`.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, Locator, Page, Response, expect, sync_playwright
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, Tenant
from meho_backplane.main import app
from meho_backplane.operations import approval_queue
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.flow import clear_discovery_cache
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, mint_csrf_token
from meho_backplane.ui.routes.approvals import in_order
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.browser._console import Console, open_console, serve_console

_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER = uuid.UUID("22222222-2222-2222-2222-222222222222")
_PAGE = "/ui/approvals"
_TICKET = "gh:example/repo#7"
_ASKER = "agent-7"
_HOSTILE = '<img src=x onerror="window.__ran=1"><script>window.__ran=1</script>"\'{{7*7}}'
_REFRESH_TOKEN = "made-up-refresh-token"
_SECRET_PARAM = "made-up-password-value"
_SECRET_NUMBER = 5839217
_SECRET_ANSWER = "made-up-answer-of-the-run"

#: Login -> (tenant, role).
_PEOPLE = {
    "ada-admin": (_TENANT, "tenant_admin"),
    "otto-operator": (_TENANT, "operator"),
    "rita-reader": (_TENANT, "read_only"),
    "bela-admin": (_OTHER, "tenant_admin"),
}

type _Open = Callable[[str], AbstractContextManager[Console]]


class _Runs:
    """The run of an approved operation: no connector, only its stored result."""

    def __init__(self) -> None:
        self.op_ids: list[str] = []

    async def __call__(self, *, request: ApprovalRequest, **_: object) -> OperationResult:
        assert await approval_queue.claim_resume(request.id)
        self.op_ids.append(request.op_id)
        result = OperationResult(
            status="ok", op_id=request.op_id, result={"answer": _SECRET_ANSWER}, duration_ms=1
        )
        await approval_queue.persist_resume_result(request.id, result, parked_op_id=request.op_id)
        return result


class _Store:
    """The database of the test. Not async: Playwright has an event loop in this thread."""

    def __init__(self, file: Path) -> None:
        self._engine = create_engine(f"sqlite:///{file}")

    def add(self, op_id: str, level: str = "caution", **values: Any) -> uuid.UUID:
        """Store a request that waits; *values* replace columns of the row."""
        now = datetime.now(UTC)
        effect = {"op_id": op_id, "safety_level": level, "registered_level": level}
        row = ApprovalRequest(
            **{
                "id": uuid.uuid4(),
                "tenant_id": _TENANT,
                "principal_sub": _ASKER,
                "op_id": op_id,
                "connector_id": "made-up-1.x",
                "params_hash": "0" * 64,
                "params": {"size": "small"},
                "proposed_effect": effect | values.pop("effect", {}),
                "preview_hash": "1" * 64 if level == "destructive" else None,
                "status": "pending",
                "created_at": now,
                "expires_at": now + timedelta(days=1),
            }
            | values
        )
        with Session(self._engine) as session, session.begin():
            session.add(row)
            session.flush()
            return row.id

    def request(self, request_id: uuid.UUID) -> ApprovalRequest:
        with Session(self._engine) as session:
            return session.get_one(ApprovalRequest, request_id)

    def decision(self, request_id: uuid.UUID) -> dict[str, Any]:
        """What the audit log says about the decision."""
        with Session(self._engine) as session:
            payloads = session.scalars(
                select(AuditLog.payload).where(AuditLog.path == "approval.decision")
            )
            (found,) = [p for p in payloads if p["approval_request_id"] == str(request_id)]
            return dict(found)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> _Runs:
    stand_in = _Runs()
    for module in (approval_queue, in_order):
        monkeypatch.setattr(module, "resume_dispatch_after_approval", stand_in)
    return stand_in


@pytest.fixture
def base_url(monkeypatch: pytest.MonkeyPatch, runs: _Runs) -> Iterator[str]:
    for name, value in {
        "KEYCLOAK_ISSUER_URL": ISSUER,
        "KEYCLOAK_AUDIENCE": AUDIENCE,
        "VAULT_ADDR": "https://vault.test",
        "UI_SESSION_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "UI_KEYCLOAK_CLIENT_ID": "meho-web",
        "UI_KEYCLOAK_CLIENT_SECRET": "test-client-secret",
    }.items():
        monkeypatch.setenv(name, value)

    def reset() -> None:
        get_settings.cache_clear()
        reset_fernet_cache_for_testing()
        clear_discovery_cache()
        clear_jwks_cache()

    reset()
    with serve_console(app) as url:
        yield url
    reset()


@pytest.fixture
def tokens() -> dict[str, str]:
    """The access token of each person, by login."""
    return {}


@pytest.fixture
def sessions(base_url: str, tokens: dict[str, str]) -> Iterator[dict[str, uuid.UUID]]:
    """A console session of every person, with a real signed token."""
    key = make_rsa_keypair("approvals-browser")

    async def sign_in() -> dict[str, uuid.UUID]:
        made = {}
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=_TENANT, slug="tenant-a", name="Tenant A"))
            session.add(Tenant(id=_OTHER, slug="tenant-b", name="Tenant B"))
            await session.flush()
            for sub, (tenant, role) in _PEOPLE.items():
                tokens[sub] = mint_token(
                    key, sub=sub, name=None, email=None, tenant_id=str(tenant), tenant_role=role
                )
                stored = await create_session(
                    session,
                    operator_sub=sub,
                    tenant_id=tenant,
                    access_token=tokens[sub],
                    refresh_token=_REFRESH_TOKEN,
                    lifetime=timedelta(hours=1),
                )
                made[sub] = stored.id
        return made

    made = asyncio.run(sign_in())
    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        yield made


@pytest.fixture
def store(sessions: dict[str, uuid.UUID], tmp_path: Path) -> _Store:
    return _Store(tmp_path / "default.db")


@pytest.fixture
def browser(sessions: dict[str, uuid.UUID]) -> Iterator[Browser]:
    # After ``sessions``: ``asyncio.run`` refuses to start next to Playwright.
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


@contextmanager
def _window(browser: Browser, base_url: str, session_id: uuid.UUID) -> Iterator[Console]:
    """A window of one person that also fails on a line in the browser's error log."""
    with open_console(browser, base_url, session_id) as console:
        console.page.on(
            "console",
            lambda line: (
                console.problems.append(f"error log: {line.text}") if line.type == "error" else None
            ),
        )
        yield console
        console.page.evaluate("1")  # what the browser reported until now arrives first
        console.assert_clean()


@pytest.fixture
def signed_in(browser: Browser, base_url: str, sessions: dict[str, uuid.UUID]) -> _Open:
    """Open a window as one of :data:`_PEOPLE`."""
    return lambda sub: _window(browser, base_url, sessions[sub])


def _row(page: Page, op_id: str) -> Locator:
    return page.locator("#approvals-history-rows > li").filter(has_text=op_id)


def _review(page: Page, op_id: str) -> Locator:
    """Click "Review" on the row of *op_id*; return the window that opens."""
    _row(page, op_id).get_by_role("button", name="Review").click()
    window = _dialog(page)
    expect(window.get_by_role("heading", name="Review approval request")).to_be_visible()
    return window


def _dialog(page: Page) -> Locator:
    return page.locator("dialog#meho-approvals-modal[open]")


def _button(window: Locator, name: str) -> Locator:
    return window.get_by_role("button", name=name, exact=True)


def _tab(page: Page, name: str) -> None:
    """Open the History tab of the workspace, then the status *name*."""
    page.locator("nav.meho-tabs").get_by_role("link", name="History", exact=True).click()
    page.wait_for_url(f"**{_PAGE}/history")  # loaded: a tab works from then on
    page.get_by_role("tab", name=name, exact=True).click()
    expect(page.get_by_role("tab", name=name, exact=True)).to_have_attribute(
        "aria-selected", "true"
    )


def _force(page: Page, request_id: uuid.UUID, action: str) -> tuple[int, str]:
    """Send a decision the page offers no button for, with the person's own cookies."""
    status, text = page.evaluate(
        """async ([url, header, cookie]) => {
          const token = document.cookie.match(new RegExp(cookie + "=([^;]+)"))[1];
          const answer = await fetch(url, {method: "POST", headers: {[header]: token}});
          return [answer.status, await answer.text()];
        }""",
        [f"{_PAGE}/{request_id}/{action}", CSRF_HEADER_NAME, CSRF_COOKIE_NAME],
    )
    return status, text


def _refused(console: Console, status: int, *paths: str) -> None:
    """The browser got *status* for exactly *paths*, and nothing else went wrong."""
    console.page.evaluate("1")
    answers = [line for line in console.problems if not line.startswith("error log: ")]
    assert answers == [f"HTTP {status}: {console.base_url}{path}" for path in paths]
    # The browser and htmx each write a refused answer to the error log.
    known = (f"status of {status} ", f"Response Status Error Code {status} from ")
    logged = [line for line in console.problems if line.startswith("error log: ")]
    assert all(any(text in line for text in known) for line in logged), logged
    console.problems.clear()


def test_the_window_check_sees_each_kind_of_problem(signed_in: _Open) -> None:
    """A check that can never fail shows nothing."""
    planted: dict[str, dict[str, Any]] = {
        "error-log": {"body": "<script>console.error('planted')</script>"},
        "script": {"body": "<script>throw new Error('planted')</script>"},
        "policy": {
            "body": "<script>1</script>",
            "headers": {"Content-Security-Policy": "script-src 'none'"},
        },
        "server": {"body": "planted", "status": 500},
    }
    with signed_in("ada-admin") as console:
        page = console.page
        answer = page.goto(console.base_url + _PAGE)
        assert answer is not None
        # The one policy production sends today, so there is one to break.
        assert answer.headers["content-security-policy"] == "frame-ancestors 'none'"
        page.route(
            "**/ui/planted/*",
            lambda route: route.fulfill(
                content_type="text/html", **planted[route.request.url.rsplit("/", 1)[1]]
            ),
        )
        for name in planted:
            console.assert_clean()
            page.goto(f"{console.base_url}/ui/planted/{name}")
            page.evaluate("1")
            assert console.problems, f"{name}: not seen"
            console.problems.clear()


def test_approve_runs_the_operation_and_says_so(
    signed_in: _Open, store: _Store, runs: _Runs
) -> None:
    request_id = store.add("made.up.change", "dangerous")
    with signed_in("ada-admin") as console:
        page = console.page
        console.open(_PAGE)
        window = _review(page, "made.up.change")
        expect(window).to_contain_text("You may approve this change.")
        expect(window).to_contain_text("Deciding runs the parked write")
        window.get_by_label("Decision reason").fill("checked with the team")
        _button(window, "Approve").click()
        expect(window).to_contain_text("There is no un-approve.")
        assert store.request(request_id).status == "pending", "the first click decided already"
        _button(window, "Confirm approve").click()

        expect(_dialog(page)).to_contain_text("Request approved")
        expect(_dialog(page)).to_contain_text("made.up.change was approved and ran OK.")
        _button(_dialog(page), "Close").click()
        expect(_dialog(page)).to_have_count(0)
        expect(page.get_by_text("No pending approvals")).to_be_visible()
        _tab(page, "Approved")
        expect(_row(page, "made.up.change")).to_contain_text("ran OK")
        expect(_row(page, "made.up.change")).to_contain_text("by ada-admin")

    stored = store.request(request_id)
    assert (stored.status, stored.reviewed_by) == ("approved", "ada-admin")
    assert runs.op_ids == ["made.up.change"]
    decision = store.decision(request_id)
    assert (decision["decision"], decision["reason"]) == ("approved", "checked with the team")
    assert decision["self_approved"] is False


def test_the_overview_count_follows_a_decision_and_says_when_it_is_old(
    signed_in: _Open, store: _Store
) -> None:
    store.add("made.up.change")
    with signed_in("otto-operator") as console:
        page = console.page
        console.open("/ui/")
        count = page.locator('[data-pulse="approvals"]')
        expect(count).to_contain_text("1 request waits for a decision")
        page.get_by_role("button", name="Open approvals").click()
        _dialog(page).get_by_role("button", name="Review").click()
        window = _dialog(page)
        _button(window, "Deny").click()
        # Well before the 15 seconds between two refreshes.
        _button(window, "Confirm deny").click()
        expect(count).to_contain_text("No request waits", timeout=5000)

        page.route("**/ui/dashboard/pulse", lambda route: route.fulfill(status=500, body="broken"))
        page.evaluate("document.body.dispatchEvent(new CustomEvent('meho:approval-bump'))")
        status = page.locator("#dashboard-pulse [data-refresh-status]")
        expect(status).to_have_text("Refresh failed. Showing older data; retrying.")
        expect(count).to_contain_text("No request waits")
        _refused(console, 500, "/ui/dashboard/pulse")


def test_reject_with_a_reason_runs_nothing(signed_in: _Open, store: _Store, runs: _Runs) -> None:
    """The Approvals page shows the status; the reason is on the Audit page."""
    request_id = store.add("made.up.change")
    with signed_in("ada-admin") as console:
        page = console.page
        console.open(_PAGE)
        window = _review(page, "made.up.change")
        window.get_by_label("Decision reason").fill("wrong maintenance window")
        _button(window, "Deny").click()
        expect(window).to_contain_text("This denial is terminal")
        assert store.request(request_id).status == "pending", "the first click decided already"
        _button(window, "Confirm deny").click()

        expect(_dialog(page)).to_contain_text("Request denied")
        expect(_dialog(page)).to_contain_text("made.up.change was denied and will not run.")
        _button(_dialog(page), "Close").click()
        expect(page.get_by_text("No pending approvals")).to_be_visible()
        _tab(page, "Rejected")
        row = _row(page, "made.up.change")
        expect(row).to_contain_text("rejected")
        expect(row).to_contain_text("by ada-admin")
        row.get_by_role("button", name="View").click()
        expect(_dialog(page)).to_contain_text("Rejected by ada-admin")
        expect(_dialog(page).get_by_role("button", name="Approve")).to_have_count(0)

        console.open("/ui/audit")
        expect(page.get_by_text("wrong maintenance window")).to_be_visible()

    stored = store.request(request_id)
    assert (stored.status, stored.reviewed_by) == ("rejected", "ada-admin")
    assert store.decision(request_id)["reason"] == "wrong maintenance window"
    assert runs.op_ids == []


def test_a_reader_gets_no_approvals_page(
    signed_in: _Open, sessions: dict[str, uuid.UUID], store: _Store, runs: _Runs
) -> None:
    request_id = store.add("made.up.change")
    with signed_in("rita-reader") as console:
        page = console.page
        page.goto(console.base_url + _PAGE)
        expect(page.get_by_role("heading", name="Not allowed")).to_be_visible()
        expect(page.locator("main")).to_contain_text("This account may not open that page.")
        expect(page.locator("main")).to_contain_text("insufficient_role")
        assert page.locator("button, form").count() == 0
        assert "made.up.change" not in page.content()
        _refused(console, 403, _PAGE)

        # A right CSRF token, so the refusal is about the role.
        token = mint_csrf_token(str(sessions["rita-reader"]))
        page.evaluate(
            "([name, value]) => { document.cookie = `${name}=${value}; path=/ui; secure`; }",
            [CSRF_COOKIE_NAME, token],
        )
        for action in ("approve", "reject"):
            status, text = _force(page, request_id, action)
            assert status == 403 and "insufficient_role" in text
        _refused(
            console, 403, *(f"{_PAGE}/{request_id}/{action}" for action in ("approve", "reject"))
        )
    assert store.request(request_id).status == "pending"
    assert runs.op_ids == []


@pytest.mark.parametrize(
    ("asker", "says"),
    [
        (_ASKER, "You cannot approve or deny this request"),
        ("otto-operator", "You requested this — you cannot approve or deny it"),
    ],
    ids=["change of another login", "own change"],
)
def test_an_operator_cannot_decide_a_destructive_change(
    signed_in: _Open, store: _Store, runs: _Runs, asker: str, says: str
) -> None:
    """The window says why and who can, has no way to decide, and a forced click is refused."""
    request_id = store.add("made.up.delete", "destructive", principal_sub=asker)
    with signed_in("otto-operator") as console:
        page = console.page
        console.open(_PAGE)
        window = _review(page, "made.up.delete")
        expect(window.get_by_role("heading", name=says)).to_be_visible()
        expect(window).to_contain_text("Only an Admin or a Platform Admin may approve it.")
        expect(window).to_contain_text("you cannot deny this request either")
        # The button's name for a screen reader is the reason, too.
        expect(window.get_by_role("button", name="Approve disabled: ")).to_be_disabled()
        for name in ("Deny", "Confirm deny", "Confirm approve", "Approve anyway"):
            assert window.get_by_text(name, exact=True).count() == 0, name
        assert window.locator("form[hx-post]").count() == 0

        for action in ("approve", "reject"):
            page.evaluate(
                "url => htmx.ajax('POST', url, '#meho-approvals-modal-container')",
                f"{_PAGE}/{request_id}/{action}",
            )
            refusal = _dialog(page).get_by_role("alert").first
            expect(refusal).to_contain_text(
                "You cannot approve or deny your own request"
                if asker == "otto-operator"
                else "Could not complete (403)"
            )
            assert store.request(request_id).status == "pending"
            console.open(f"{_PAGE}?open={request_id}")
            expect(_dialog(page).get_by_role("alert").first).to_contain_text("Deciding runs")
    assert runs.op_ids == []


@pytest.mark.parametrize(
    ("person", "level"), [("ada-admin", "destructive"), ("otto-operator", "dangerous")]
)
def test_a_person_approves_their_own_change_and_the_page_says_so(
    signed_in: _Open, store: _Store, runs: _Runs, person: str, level: str
) -> None:
    """The highest level each role may approve, also for their own change."""
    request_id = store.add("made.up.change", level, principal_sub=person)
    with signed_in(person) as console:
        page = console.page
        console.open(_PAGE)
        window = _review(page, "made.up.change")
        expect(window).to_contain_text("This is your own change. You may approve it")
        expect(window).to_contain_text("The audit log records it as a self-approval.")
        _button(window, "Approve").click()
        expect(
            window.get_by_text("This is your own change: the audit log records a self-approval.")
        ).to_be_visible()
        _button(window, "Confirm approve").click()
        expect(_dialog(page)).to_contain_text("You approved your own change")
        expect(_dialog(page)).to_contain_text("The audit log records it as a self-approval.")
    assert store.request(request_id).status == "approved"
    decision = store.decision(request_id)
    assert (decision["self_approved"], decision["reviewed_by"]) == (True, person)
    assert runs.op_ids == ["made.up.change"]


def test_waiting_for_you_marks_only_what_this_person_can_decide(
    signed_in: _Open, store: _Store
) -> None:
    """There is no filter for it: these requests come first, with a badge."""
    old = datetime.now(UTC) - timedelta(hours=1)
    store.add("made.up.mine", created_at=old)
    store.add("made.up.for.an.admin", "destructive")
    store.add("made.up.decided", status="approved", reviewed_by="ada-admin", decided_at=old)
    store.add("made.up.other.tenant", tenant_id=_OTHER)
    for person, marked in (
        ("otto-operator", ["made.up.mine"]),
        ("ada-admin", ["made.up.for.an.admin", "made.up.mine"]),
    ):
        with signed_in(person) as console:
            console.open(_PAGE)
            rows = console.page.locator("#approvals-history-rows > li")
            expect(rows).to_have_count(2)
            badge = console.page.get_by_text("Waiting for you", exact=True)
            assert (
                rows.filter(has=badge).locator("[data-approval-op-id]").all_inner_texts() == marked
            )
            # Newest first inside each group; what this person can decide goes on top.
            expect(rows.first).to_contain_text(marked[0])


def test_a_step_after_a_refused_one_warns_and_asks_twice(
    signed_in: _Open, store: _Store, runs: _Runs
) -> None:
    old = datetime.now(UTC) - timedelta(hours=1)
    store.add(
        "made.up.first",
        work_ref=_TICKET,
        created_at=old,
        status="rejected",
        reviewed_by="ada-admin",
        decided_at=old,
    )
    request_id = store.add("made.up.second", work_ref=_TICKET)
    warning = "An earlier step of this change ticket, made.up.first, was rejected, so it never ran."
    with signed_in("ada-admin") as console:
        page = console.page
        posts: list[str] = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        console.open(_PAGE)
        expect(_row(page, "made.up.second")).to_contain_text("Earlier step did not run")
        window = _review(page, "made.up.second")
        gate = window.locator("[data-approval-gate]")
        expect(gate).to_contain_text(warning)
        expect(gate).to_contain_text("approving now runs this step without it")

        _button(window, "Approve").click()
        ask = window.locator('[data-approval-confirm="blocked-step"]')
        expect(ask).to_be_visible()
        expect(ask).to_contain_text(warning)
        expect(_button(window, "Confirm approve")).to_be_hidden()
        window.get_by_role("button", name="Cancel").click()
        expect(ask).to_be_hidden()

        _button(window, "Approve").click()
        _button(window, "Approve anyway").click()
        assert not posts and store.request(request_id).status == "pending"
        _button(window, "Confirm approve").click()
        expect(_dialog(page)).to_contain_text("Request approved")
    assert store.request(request_id).status == "approved"
    assert runs.op_ids == ["made.up.second"]


def test_a_step_before_its_turn_warns_and_asks_twice(
    signed_in: _Open, store: _Store, runs: _Runs
) -> None:
    old = datetime.now(UTC) - timedelta(hours=1)
    first = store.add("made.up.first", work_ref=_TICKET, created_at=old)
    second = store.add("made.up.second", work_ref=_TICKET)
    with signed_in("ada-admin") as console:
        page = console.page
        console.open(_PAGE)
        expect(_row(page, "made.up.second")).to_contain_text("Step 2 of 2")
        window = _review(page, "made.up.second")
        expect(window.locator("[data-approval-gate]")).to_contain_text(
            "This is step 2 of 2. 1 earlier step of this change ticket still waits for a decision."
        )
        _button(window, "Approve").click()
        expect(
            window.get_by_text("You are approving step 2 of 2 before the earlier steps.")
        ).to_be_visible()
        expect(_button(window, "Confirm approve")).to_be_hidden()
        _button(window, "Approve step 2 anyway").click()
        assert store.request(second).status == "pending"
        _button(window, "Confirm approve").click()
        expect(_dialog(page)).to_contain_text("Request approved")
    assert (store.request(first).status, store.request(second).status) == ("pending", "approved")
    assert runs.op_ids == ["made.up.second"]


def test_a_group_runs_in_order_and_asks_at_a_dangerous_step(
    signed_in: _Open, store: _Store, runs: _Runs
) -> None:
    old = datetime.now(UTC) - timedelta(hours=1)
    first = store.add("made.up.first", work_ref=_TICKET, created_at=old)
    second = store.add("made.up.second", "dangerous", work_ref=_TICKET)
    with signed_in("ada-admin") as console:
        page = console.page
        console.open(f"{_PAGE}?work_ref={quote(_TICKET, safe='')}")
        _button(page.locator("main"), "Approve group in order").click()
        _button(_dialog(page), "Start: approve in order").click()
        expect(_dialog(page)).to_contain_text("Step 2 of 2 is dangerous.")
        assert (store.request(first).status, store.request(second).status) == (
            "approved",
            "pending",
        )
        assert runs.op_ids == ["made.up.first"]
        _button(_dialog(page), "Approve step 2 and go on").click()
        expect(_dialog(page)).to_contain_text("Done.")
    assert store.request(second).status == "approved"
    assert runs.op_ids == ["made.up.first", "made.up.second"]


def test_text_with_code_in_it_is_only_text(signed_in: _Open, store: _Store) -> None:
    """Every text the one who asks can choose, and the reason of the one who rejects."""
    old = datetime.now(UTC) - timedelta(hours=1)
    ticket = f"T-1 {_HOSTILE}"
    store.add(
        f"made.up.first {_HOSTILE}",
        work_ref=ticket,
        created_at=old,
        status="withdrawn",
        withdrawn_at=old,
        withdraw_reason=f"taken back {_HOSTILE}",
    )
    store.add(
        f"made.up.second {_HOSTILE}",
        work_ref=ticket,
        connector_id=f"made-up {_HOSTILE}",
        principal_sub=f"sub {_HOSTILE}",
        principal_name=f"name {_HOSTILE}",
        effect={
            "summary": f"summary {_HOSTILE}",
            "target": f"target {_HOSTILE}",
            "target_realm": f"realm {_HOSTILE}",
            "params_echo": {f"key {_HOSTILE}": f"value {_HOSTILE}"},
        },
    )

    with signed_in("ada-admin") as console:
        page = console.page

        def only_text(where: Locator, *starts: str) -> None:
            for start in starts:
                expect(where).to_contain_text(f"{start} {_HOSTILE}")
            assert page.locator("img[src=x]").count() == 0
            assert page.evaluate("window.__ran") is None

        console.open(_PAGE)
        only_text(
            _row(page, "made.up.second"),
            "made.up.second",
            "made-up",
            "summary",
            "name",
            "T-1",
        )
        window = _review(page, "made.up.second")
        only_text(window, "made.up.second", "made.up.first", "made-up", "name", "sub", "realm")
        only_text(window, "key", "value")
        window.get_by_label("Decision reason").fill(f"no {_HOSTILE}")
        _button(window, "Deny").click()
        _button(window, "Confirm deny").click()
        expect(_dialog(page)).to_contain_text("Request denied")
        only_text(_dialog(page), "made.up.second")
        _button(_dialog(page), "Close").click()
        _tab(page, "Withdrawn")
        only_text(_row(page, "made.up.first"), "taken back")
        console.open("/ui/audit")
        only_text(page.locator("main"), "no")


def test_another_tenant_cannot_see_or_decide_a_request(
    signed_in: _Open, store: _Store, runs: _Runs
) -> None:
    request_id = store.add("made.up.change")
    store.add("made.up.their.own", tenant_id=_OTHER)
    card = f"{_PAGE}/{request_id}"
    with signed_in("bela-admin") as console:
        page = console.page
        for path in (f"{_PAGE}/history", _PAGE):
            console.open(path)
            expect(page.locator("#approvals-history-rows > li")).to_have_count(1)
            expect(_row(page, "made.up.their.own")).to_be_visible()
        # Their own window sets the CSRF cookie, so the refusals are about the request.
        _review(page, "made.up.their.own")

        page.goto(console.base_url + card)
        expect(page.get_by_role("heading", name="Page not found")).to_be_visible()
        assert "made.up.change" not in page.content()
        for action in ("approve", "reject"):
            status, text = _force(page, request_id, action)
            assert status == 404 and "made.up.change" not in text
        _refused(console, 404, card, f"{card}/approve", f"{card}/reject")

        with page.expect_response(f"**{card}"):
            page.goto(f"{console.base_url}{_PAGE}?open={request_id}")
        expect(_dialog(page)).to_have_count(0)
        _refused(console, 404, card)
    assert store.request(request_id).status == "pending"
    assert runs.op_ids == []


def test_no_secret_reaches_the_browser(
    signed_in: _Open,
    store: _Store,
    runs: _Runs,
    sessions: dict[str, uuid.UUID],
    tokens: dict[str, str],
) -> None:
    """Not in the page, and not in any answer the browser got for it."""
    store.add(
        "made.up.change",
        params={"account": "made-up-account", "password": _SECRET_PARAM},
        # A card stored under an older rule: a number under ``password`` in clear.
        effect={"params_echo": {"account": "made-up-account", "password": _SECRET_NUMBER}},
    )
    secrets = {
        "param": _SECRET_PARAM,
        "number in the card": str(_SECRET_NUMBER),
        "answer of the run": _SECRET_ANSWER,
        "refresh token": _REFRESH_TOKEN,
        "access token": tokens["ada-admin"],
        "session id": str(sessions["ada-admin"]),
    }
    with signed_in("ada-admin") as console:
        page = console.page
        answers: list[Response] = []
        page.on("response", answers.append)
        read = 0

        def check() -> None:
            nonlocal read
            texts = [page.content()]
            while answers:
                answer = answers.pop()
                if "/ui/static/" not in answer.url:
                    texts.append(answer.text())
                    read += 1
            found = [name for name, value in secrets.items() if any(value in t for t in texts)]
            assert not found

        console.open(_PAGE)
        window = _review(page, "made.up.change")
        expect(window).to_contain_text("made-up-account")
        expect(window).to_contain_text("***REDACTED***")
        check()
        _button(window, "Approve").click()
        _button(window, "Confirm approve").click()
        expect(_dialog(page)).to_contain_text("Request approved")
        check()
        _button(_dialog(page), "Close").click()
        expect(page.get_by_text("No pending approvals")).to_be_visible()
        # The browser drops the answers of a page when the person leaves it.
        page.wait_for_load_state("networkidle")
        check()
        _tab(page, "Approved")
        _row(page, "made.up.change").get_by_role("button", name="View").click()
        expect(_dialog(page)).to_contain_text("Approved by ada-admin")
        check()
        assert read > 5, "the check read almost no answer"
    assert runs.op_ids == ["made.up.change"]
