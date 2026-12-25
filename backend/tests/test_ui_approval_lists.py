# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One passkey touch approves a shown list of one change, in the console.

A made-up passkey device answers with real signatures. The run of an
approved step is replaced by a stand-in that stores its result on the row.
The background run is held back and then run to its end, so each test can
look at the list before, between and after.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import uuid
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import pytest
import respx
from sqlalchemy import delete, select, update
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalPresenceChallenge,
    ApprovalRequest,
    AuditLog,
    WebSession,
)
from meho_backplane.logging import configure_logging
from meho_backplane.operations import approval_lists
from meho_backplane.settings import get_settings
from meho_backplane.ui.csrf import CSRF_HEADER_NAME
from meho_backplane.ui.routes.approvals import approval_list as page
from meho_backplane.ui.routes.approvals.passkey_touch import PASSKEY_REFUSED_HEADER
from meho_backplane.ui.routes.approvals.step_limit import STEP_REFUSED_HEADER
from tests._console_app import console_app_guard
from tests._log_marker import marker_check
from tests._webauthn_soft_authenticator import SoftAuthenticator
from tests.test_ui_approvals import (
    _HX_HEADERS,
    _RESOLVE_OPERATOR,
    _REVIEWER_SUB,
    _TENANT_A,
    _TENANT_B,
    _bff_env,
    _csrf_token,
    _operator,
    _request_status,
    _seed_session_sync,
    _seed_tenant,
)
from tests.test_ui_approvals_in_order import _REF, _REF_Q, _RESUME, _fake_resume, _seed
from tests.test_ui_approvals_passkey_touch import _add_passkey
from tests.test_ui_approvals_touch import _VERIFY_TOKEN, _challenges, _client

__all__ = ["_bff_env", "console_app_guard"]

_ORIGIN = "https://meho.test"
_PHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) Mobile/15E148 Safari/604.1"
_DESKTOP = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1.15"
_SECRET = "made-up-secret-4711"  # gitleaks:allow


@pytest.fixture(autouse=True)
def _required(_bff_env: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("APPROVAL_PRESENCE_TOUCH", "required")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def _logged_before() -> Iterator[None]:
    """The page has already logged under the log setup of production.

    That setup keeps a logger from its first use. In a full run an earlier test
    does this; here it always happens, so the order of the tests does not matter.
    """
    with marker_check("not used"):
        configure_logging()
        page._log_failure("logged_before", RuntimeError(), list_id=uuid.uuid4(), step=1)
        yield


def _setting(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def _change(request_id: uuid.UUID, **values: Any) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(ApprovalRequest).where(ApprovalRequest.id == request_id).values(**values)
            )

    asyncio.run(_do())


def _decisions() -> list[dict[str, Any]]:
    async def _do() -> list[dict[str, Any]]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(AuditLog.payload).where(AuditLog.path == "approval.decision")
            )
            return list(rows.scalars())

    return asyncio.run(_do())


class _Lists:
    """A reviewer with a passkey, their console session, and the held-back runs."""

    def __init__(self, *, phone: bool = False, passkey: bool = True) -> None:
        _seed_tenant(_TENANT_A, "tenant-a")
        self.session_id = _seed_session_sync(tenant_id=_TENANT_A, operator_sub=_REVIEWER_SUB)
        self.csrf = _csrf_token(self.session_id)
        self.operator: Operator = _operator(
            tenant_id=_TENANT_A, sub=_REVIEWER_SUB, role=TenantRole.TENANT_ADMIN
        ).model_copy(update={"web_session": True})
        self.client = _client(self.session_id)
        self.agent = _PHONE if phone else _DESKTOP
        self.device = SoftAuthenticator()
        self.resume = _fake_resume(set())
        self.runs: list[Coroutine[Any, Any, None]] = []
        if passkey:
            _add_passkey(self.device)
        if phone:
            self.sign_in_as("installed_app")

    def sign_in_as(self, kind: str) -> None:
        async def _do() -> None:
            async with get_sessionmaker()() as session, session.begin():
                await session.execute(
                    update(WebSession)
                    .where(WebSession.id == self.session_id)
                    .values(session_kind=kind)
                )

        asyncio.run(_do())

    @contextmanager
    def signed_in(self) -> Iterator[None]:
        """Sign the console session in as ``self.operator``, also for the role check."""

        async def _verify(decrypted: Any, **_kwargs: Any) -> tuple[Any, Operator]:
            return decrypted, self.operator

        with (
            patch(_RESOLVE_OPERATOR, new_callable=AsyncMock, return_value=self.operator),
            patch(_VERIFY_TOKEN, new=_verify),
        ):
            yield

    def call(self, method: str, path: str, data: dict[str, Any] | None = None, **kw: Any) -> Any:
        headers = {**_HX_HEADERS, "user-agent": self.agent}
        if kw.pop("csrf", True):
            headers[CSRF_HEADER_NAME] = self.csrf
        with (
            respx.mock(assert_all_called=False),
            self.signed_in(),
            patch.object(page, "_in_background", self.runs.append),
        ):
            return self.client.request(method, path, data=data, headers=headers, **kw)

    def open(self) -> Any:
        return self.call("GET", f"/ui/approvals/lists?work_ref={_REF_Q}")

    def pick(self, ids: list[uuid.UUID], **form: str) -> Any:
        data = {"work_ref": _REF, "line_id": [str(i) for i in ids], **form}
        return self.call("POST", "/ui/approvals/lists", data)

    def begin(self, list_id: object, **kw: Any) -> Any:
        return self.call("POST", f"/ui/approvals/lists/{list_id}/passkey/begin", {}, **kw)

    def finish(self, list_id: object, credential: object, **kw: Any) -> Any:
        return self.call(
            "POST",
            f"/ui/approvals/lists/{list_id}/passkey/finish",
            {"credential": json.dumps(credential), "reason": "change window"},
            **kw,
        )

    def touch(self, list_id: object) -> Any:
        begun = self.begin(list_id)
        assert begun.status_code == 200, begun.text
        return self.finish(list_id, self.device.assertion(begun.text, origin=_ORIGIN))

    def run(self) -> None:
        """Run the held-back run of the list to its end."""
        with (
            self.signed_in(),
            patch(_RESUME, self.resume),
        ):
            for work in self.runs:
                asyncio.run(work)  # type: ignore[arg-type]
        self.runs.clear()

    def ran(self) -> list[str]:
        return [call.kwargs["request"].op_id for call in self.resume.await_args_list]


def _ticked(body: str) -> list[str]:
    boxes = re.findall(r'<input type="checkbox"[^>]*>', body)
    return [re.search(r'value="([^"]+)"', box)[1] for box in boxes if " checked" in box]  # type: ignore[index]


def _code(body: str) -> str:
    return body.split('data-testid="approval-touch-match-code">')[1].split("<")[0]


def _statuses(ids: list[uuid.UUID]) -> list[str]:
    return [_request_status(i) for i in ids]


def _refused_nothing_approved(lists: _Lists, answer: Any, code: int, ids: list[uuid.UUID]) -> None:
    assert answer.status_code == code, answer.text
    assert answer.headers[PASSKEY_REFUSED_HEADER] == "1"
    assert set(_statuses(ids)) == {"pending"}
    assert lists.runs == []


# --- the window ---------------------------------------------------------


def test_the_change_offers_the_list_only_with_the_touch_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lists = _Lists()
    _seed(1, "dangerous")
    _seed(2, "dangerous")
    path = f"/ui/approvals/list?tab=pending&work_ref={_REF_Q}"
    assert "data-approval-list-open" in lists.call("GET", path).text
    for mode in ("off", "observe"):
        _setting(monkeypatch, "APPROVAL_PRESENCE_TOUCH", mode)
        assert "data-approval-list-open" not in lists.call("GET", path).text
        refused = lists.open()
        assert refused.status_code == 409
        assert _challenges() == []


def test_the_window_shows_the_summary_the_code_and_every_step() -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous", op_id="op.same") for n in (1, 2, 3)]
    body = lists.open().text
    (challenge,) = _challenges()
    assert _ticked(body) == [str(i) for i in ids]
    assert _code(body) == challenge.match_code
    summary = body.split('data-testid="approval-list-summary"')[1].split("</ul>")[0]
    assert "3 &times;" in summary
    assert summary.count("op.same") == 1
    assert "/etc/example" not in summary
    assert 'data-testid="approval-list-destructive"' not in body
    assert f'action="/ui/approvals/lists/{challenge.id}/passkey/finish"' in body
    # Opening approves nothing.
    assert set(_statuses(ids)) == {"pending"}


def test_a_step_taken_out_gives_a_new_code_and_ends_the_touch_before() -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2, 3)]
    first_code = _code(lists.open().text)
    (first,) = _challenges()
    body = lists.pick([ids[0], ids[2]], replaces=str(first.id), reason="my reason").text
    first, second = _challenges()
    assert first.list_progress == {"replaced_by": str(second.id)}
    assert _ticked(body) == [str(ids[0]), str(ids[2])]
    assert "my reason" in body
    assert second.card_hash != first.card_hash
    assert _code(body) == second.match_code != first_code
    assert lists.begin(first.id).status_code == 409

    assert lists.touch(second.id).status_code == 200
    lists.run()
    assert _statuses(ids) == ["approved", "pending", "approved"]


def test_another_persons_touch_is_not_ended_by_replaces() -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    lists.open()
    (theirs,) = _challenges()
    lists.operator = lists.operator.model_copy(update={"sub": "op-other-person"})
    lists.pick(ids, replaces=str(theirs.id))
    assert "lines" in next(row for row in _challenges() if row.id == theirs.id).list_progress


def test_no_step_ticked_shows_why_and_makes_no_touch() -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    answer = lists.pick([])
    assert answer.status_code == 200
    assert "Pick at least one step" in answer.text
    assert "data-passkey-touch" not in answer.text
    assert _challenges() == []
    assert _statuses(ids) == ["pending"]


def test_over_the_limit_the_first_steps_are_ticked(monkeypatch: pytest.MonkeyPatch) -> None:
    _setting(monkeypatch, "APPROVAL_BATCH_MAX_LINES", "2")
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2, 3)]
    body = lists.open().text
    assert _ticked(body) == [str(ids[0]), str(ids[1])]
    assert "One touch approves at most 2." in body
    too_many = lists.pick(ids).text
    assert 'data-testid="approval-list-problem"' in too_many
    assert "data-passkey-touch" not in too_many


def test_steps_that_need_their_own_look_come_first_with_the_reason() -> None:
    lists = _Lists()
    own_look = _seed(1, "dangerous")
    _change(own_look, proposed_effect={"safety_level": "dangerous", "preview_unavailable": True})
    normal = _seed(2, "dangerous")
    body = lists.open().text
    left_out = body.split('data-testid="approval-list-left-out"')[1].split("</ul>")[0]
    assert str(own_look) in left_out
    assert "Its preview failed" in left_out
    assert _ticked(body) == [str(normal)]
    assert "older than a step of the list" in body
    # Its id in the form does not bring it into the list.
    assert _ticked(lists.pick([own_look, normal]).text) == [str(normal)]


def test_without_a_passkey_the_window_says_where_to_add_one() -> None:
    lists = _Lists(passkey=False)
    _seed(1, "dangerous")
    body = lists.open().text
    assert 'data-testid="approval-list-no-passkey"' in body
    assert "data-passkey-touch" not in body


def test_text_from_a_request_is_escaped() -> None:
    lists = _Lists()
    _seed(1, "dangerous", op_id="<script>alert(1)</script>")
    assert "<script>alert(1)" not in lists.open().text


# --- the touch ----------------------------------------------------------


def test_one_touch_approves_and_runs_every_step_in_order() -> None:
    lists = _Lists()
    ids = [_seed(n, level) for n, level in ((1, "caution"), (2, "dangerous"), (3, "dangerous"))]
    lists.open()
    (challenge,) = _challenges()
    answer = lists.touch(challenge.id)
    assert answer.status_code == 200, answer.text
    assert 'data-list-state="running"' in answer.text
    # Nothing is approved before its turn comes.
    assert set(_statuses(ids)) == {"pending"}

    lists.run()

    assert _statuses(ids) == ["approved"] * 3
    assert lists.ran() == ["op.step1", "op.step2", "op.step3"]
    done = lists.call("GET", f"/ui/approvals/lists/{challenge.id}/run")
    assert 'data-list-state="done"' in done.text
    assert "hx-trigger" not in done.text
    marks = [row["approval_auth"] for row in _decisions()]
    assert [m["method"] for m in marks] == ["passkey_touch"] * 3
    assert {m["binding"]["challenge_id"] for m in marks} == {str(challenge.id)}
    assert sorted(m["list"]["position"] for m in marks) == [1, 2, 3]
    assert {(m["list"]["hash"], m["list"]["count"]) for m in marks} == {(challenge.card_hash, 3)}


def test_a_failed_step_stops_the_list_and_the_rest_still_waits() -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2, 3)]
    lists.resume = _fake_resume({"op.step2"})
    lists.open()
    (challenge,) = _challenges()
    lists.touch(challenge.id)
    lists.run()

    assert _statuses(ids) == ["approved", "approved", "pending"]
    assert lists.ran() == ["op.step1", "op.step2"]
    body = lists.call("GET", f"/ui/approvals/lists/{challenge.id}").text
    assert "Stopped at step 2 of 3." in body
    assert 'data-approval-list-step="3" data-step-state="not_approved"' in body


def test_the_error_text_of_a_run_is_not_kept_with_the_list(_logged_before: None) -> None:
    lists = _Lists()
    _seed(1, "dangerous")
    failing = _fake_resume({"op.step1"})

    async def _run(**kw: Any) -> Any:
        result = await failing(**kw)
        result.error = f"login failed for {_SECRET}"
        return result

    lists.resume = AsyncMock(side_effect=_run)
    lists.open()
    (challenge,) = _challenges()
    with capture_logs() as logs:
        lists.touch(challenge.id)
        lists.run()
    (row,) = _challenges()
    assert row.list_progress is not None and row.list_progress["state"] == "stopped"
    assert _SECRET not in json.dumps(row.list_progress)
    assert "approval_list_stopped" in [entry["event"] for entry in logs]
    assert _SECRET not in str(logs)
    assert _SECRET not in str(_decisions())
    assert _SECRET not in lists.call("GET", f"/ui/approvals/lists/{challenge.id}").text


def test_an_unexpected_error_stops_the_list_and_its_text_is_not_logged(
    _logged_before: None,
) -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2)]
    lists.resume = AsyncMock(side_effect=RuntimeError(f"login failed for {_SECRET}"))
    lists.open()
    (challenge,) = _challenges()
    lists.touch(challenge.id)
    # Every record, as the log setup of production writes it: with the text of
    # an attached exception.
    with marker_check("") as logs:
        lists.run()
    failed = [line for line in logs if "approval_list_failed" in line]
    assert failed
    assert all("RuntimeError" in line for line in failed)
    assert _SECRET not in "".join(logs)
    assert _statuses(ids) == ["approved", "pending"]
    body = lists.call("GET", f"/ui/approvals/lists/{challenge.id}").text
    assert "Stopped at step 1 of 2." in body
    # The step was approved, so the page must not say that it was not run.
    assert "does not know whether it ran" in body
    assert _SECRET not in body


async def test_a_note_that_fails_is_logged_without_its_text(
    _logged_before: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = asyncio.Event()

    async def _note(*_args: Any, **_kwargs: Any) -> None:
        if notes:
            failed.set()
            raise RuntimeError(f"[parameters: {_SECRET}]")
        notes.append("first")

    notes: list[str] = []
    monkeypatch.setattr(page, "_note", _note)
    monkeypatch.setattr(page, "_BEAT_SECONDS", 0.01)
    with marker_check("") as logs:
        async with page._beating(uuid.uuid4(), 1):
            await asyncio.wait_for(failed.wait(), 5)
            await asyncio.sleep(0.05)
    failed_notes = [line for line in logs if "approval_list_note_failed" in line]
    assert failed_notes
    assert all("RuntimeError" in line for line in failed_notes)
    assert _SECRET not in "".join(logs)


def test_a_step_that_changes_during_the_run_is_not_approved() -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2, 3)]
    first = _fake_resume(set())

    async def _run(**kw: Any) -> Any:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.id == ids[1])
                .values(params_hash="9" * 64)
            )
        return await first(**kw)

    lists.resume = AsyncMock(side_effect=_run)
    lists.open()
    (challenge,) = _challenges()
    lists.touch(challenge.id)
    lists.run()
    assert _statuses(ids) == ["approved", "pending", "pending"]
    body = lists.call("GET", f"/ui/approvals/lists/{challenge.id}").text
    assert "This step changed after you saw the list" in body


def test_a_person_who_loses_the_right_stops_the_run() -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2)]
    lists.open()
    (challenge,) = _challenges()
    lists.touch(challenge.id)
    lists.operator = lists.operator.model_copy(update={"tenant_role": TenantRole.READ_ONLY})
    lists.run()
    assert set(_statuses(ids)) == {"pending"}
    assert lists.ran() == []


def test_a_restart_of_meho_stops_the_run_before_the_next_step() -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2)]
    lists.open()
    (challenge,) = _challenges()
    lists.touch(challenge.id)
    with patch.object(page, "is_draining", return_value=True):
        lists.run()
    assert set(_statuses(ids)) == {"pending"}
    lists.operator = lists.operator.model_copy(update={"tenant_role": TenantRole.TENANT_ADMIN})
    body = html.unescape(lists.call("GET", f"/ui/approvals/lists/{challenge.id}").text)
    assert approval_lists.LIST_INTERRUPTED in body


@pytest.mark.parametrize(
    "values",
    [
        {"params_hash": "9" * 64},
        {"preview_hash": "9" * 64},
        {"target_hash": "9" * 64},
        {"status": "rejected"},
        {"expires_at": datetime(2026, 1, 1, tzinfo=UTC)},
    ],
    ids=["params", "preview", "target", "decided", "deadline"],
)
def test_a_changed_step_refuses_the_touch_and_falls_out(values: dict[str, Any]) -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2)]
    lists.open()
    (challenge,) = _challenges()
    begun = lists.begin(challenge.id)
    _change(ids[0], **values)
    answer = lists.finish(challenge.id, lists.device.assertion(begun.text, origin=_ORIGIN))
    _refused_nothing_approved(lists, answer, 409, ids[1:])
    assert "changed or do not wait any more" in answer.text
    assert _ticked(answer.text) == [str(ids[1])]
    assert _code(answer.text) != challenge.match_code


def test_a_used_touch_does_not_work_again() -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    lists.open()
    (challenge,) = _challenges()
    begun = lists.begin(challenge.id)
    credential = lists.device.assertion(begun.text, origin=_ORIGIN)
    assert lists.finish(challenge.id, credential).status_code == 200
    again = lists.finish(challenge.id, credential)
    assert again.status_code == 409
    assert len(lists.runs) == 1
    lists.run()
    assert _statuses(ids) == ["approved"]


def test_an_ended_touch_approves_nothing() -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    lists.open()
    (challenge,) = _challenges()
    begun = lists.begin(challenge.id)

    async def _end() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(ApprovalPresenceChallenge).values(
                    expires_at=datetime.now(UTC) - timedelta(seconds=1)
                )
            )

    asyncio.run(_end())
    answer = lists.finish(challenge.id, lists.device.assertion(begun.text, origin=_ORIGIN))
    _refused_nothing_approved(lists, answer, 409, ids)
    assert lists.begin(challenge.id).status_code == 409


def test_a_touch_without_the_check_of_the_person_is_refused() -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    lists.open()
    (challenge,) = _challenges()
    begun = lists.begin(challenge.id)
    credential = lists.device.assertion(begun.text, origin=_ORIGIN, uv=False)
    _refused_nothing_approved(lists, lists.finish(challenge.id, credential), 400, ids)


def test_a_touch_of_one_list_does_not_approve_another() -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2)]
    lists.pick(ids[:1])
    lists.pick(ids)
    one, both = _challenges()
    begun = lists.begin(one.id)
    credential = lists.device.assertion(begun.text, origin=_ORIGIN)
    _refused_nothing_approved(lists, lists.finish(both.id, credential), 400, ids)


def test_a_list_touch_is_no_touch_for_one_request_and_the_other_way_round() -> None:
    lists = _Lists()
    rid = _seed(1, "dangerous")
    lists.open()
    (of_list,) = _challenges()
    single = lists.call(
        "POST", f"/ui/approvals/{rid}/passkey/begin", {"challenge_id": str(of_list.id)}
    )
    assert single.status_code == 409, single.text
    lists.call("POST", f"/ui/approvals/{rid}/touch", {"reason": ""})
    of_one = next(row for row in _challenges() if row.id != of_list.id)
    assert lists.begin(of_one.id).status_code == 409
    assert lists.call("GET", f"/ui/approvals/lists/{of_one.id}").status_code == 404
    assert _statuses([rid]) == ["pending"]


@pytest.mark.parametrize("who", ["other-person", "other-tenant"])
def test_nobody_else_can_open_use_or_follow_the_list(who: str) -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    lists.open()
    (challenge,) = _challenges()
    credential = lists.device.assertion(lists.begin(challenge.id).text, origin=_ORIGIN)
    if who == "other-person":
        lists.operator = lists.operator.model_copy(update={"sub": "op-other-person"})
    else:
        _seed_tenant(_TENANT_B, "tenant-b")
        lists.operator = lists.operator.model_copy(update={"tenant_id": _TENANT_B})
    assert lists.call("GET", f"/ui/approvals/lists/{challenge.id}").status_code == 404
    assert lists.call("GET", f"/ui/approvals/lists/{challenge.id}/run").status_code == 404
    assert lists.begin(challenge.id).status_code == 409
    _refused_nothing_approved(lists, lists.finish(challenge.id, credential), 409, ids)


def test_an_agent_or_a_form_without_the_csrf_token_gets_nothing() -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    lists.open()
    (challenge,) = _challenges()
    assert lists.begin(challenge.id, csrf=False).status_code == 403
    assert lists.finish(challenge.id, {}, csrf=False).status_code == 403
    lists.operator = lists.operator.model_copy(update={"principal_kind": PrincipalKind.AGENT})
    assert lists.open().status_code == 403
    assert lists.begin(challenge.id).status_code == 403
    assert _statuses(ids) == ["pending"]


@pytest.mark.parametrize("credential", ["", "{}", "[]", "null"])
def test_a_broken_answer_of_the_browser_approves_nothing(credential: str) -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    lists.open()
    (challenge,) = _challenges()
    lists.begin(challenge.id)
    answer = lists.call(
        "POST",
        f"/ui/approvals/lists/{challenge.id}/passkey/finish",
        {"credential": credential},
    )
    _refused_nothing_approved(lists, answer, 400, ids)


# --- steps that delete something ------------------------------------------


@pytest.mark.parametrize(
    ("phone", "kind"), [(False, "installed_app"), (True, "browser"), (False, "browser")]
)
def test_a_list_that_deletes_is_refused_outside_the_app_on_a_phone(phone: bool, kind: str) -> None:
    lists = _Lists(phone=True)
    ids = [_seed(1, "caution"), _seed(2, "destructive")]
    lists.open()
    (challenge,) = _challenges()
    credential = lists.device.assertion(lists.begin(challenge.id).text, origin=_ORIGIN)

    lists.agent = _PHONE if phone else _DESKTOP
    lists.sign_in_as(kind)
    body = lists.open().text
    assert "1 of 2 steps deletes something." in body
    assert 'data-testid="approval-list-phone-only"' in body
    assert "data-passkey-touch" not in body
    begun = lists.begin(challenge.id)
    assert begun.status_code == 409
    assert "on your phone" in begun.text
    _refused_nothing_approved(lists, lists.finish(challenge.id, credential), 409, ids)


def test_a_list_that_deletes_is_approved_in_the_app_on_a_phone() -> None:
    lists = _Lists(phone=True)
    ids = [_seed(n, "destructive") for n in (1, 2)]
    body = lists.open().text
    assert "2 of 2 steps delete something." in body
    (challenge,) = _challenges()
    assert lists.touch(challenge.id).status_code == 200
    lists.run()
    assert _statuses(ids) == ["approved"] * 2


# --- fail closed ----------------------------------------------------------


@pytest.mark.parametrize("raw", ["", "%20", "CHG-hidden%E2%80%8B7", "x" * 257])
def test_a_ticket_id_that_breaks_the_rule_shows_no_list(raw: str) -> None:
    lists = _Lists()
    _seed(1, "dangerous")
    opened = lists.call("GET", f"/ui/approvals/lists?work_ref={raw}")
    picked = lists.call("POST", "/ui/approvals/lists", {"work_ref": unquote(raw)})
    for answer in (opened, picked):
        assert answer.status_code == 422, answer.text
        assert "data-passkey-touch" not in answer.text
    assert _challenges() == []


@pytest.mark.parametrize("gone", ["deleted", "other-tenant"])
def test_a_list_with_a_missing_step_is_not_shown_as_a_shorter_list(gone: str) -> None:
    lists = _Lists()
    ids = [_seed(n, "dangerous") for n in (1, 2)]
    lists.open()
    (challenge,) = _challenges()
    begun = lists.begin(challenge.id)

    async def _lose_the_first() -> None:
        first = ApprovalRequest.id == ids[0]
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                delete(ApprovalRequest).where(first)
                if gone == "deleted"
                else update(ApprovalRequest).where(first).values(tenant_id=_TENANT_B)
            )

    async def _done() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(ApprovalPresenceChallenge).values(
                    used_at=datetime.now(UTC), list_progress={"step": 2, "state": "done"}
                )
            )

    _seed_tenant(_TENANT_B, "tenant-b")
    asyncio.run(_lose_the_first())
    touched = lists.finish(challenge.id, lists.device.assertion(begun.text, origin=_ORIGIN))
    assert touched.status_code == 503
    assert _statuses(ids[1:]) == ["pending"]
    assert lists.runs == []
    assert lists.begin(challenge.id).status_code == 409

    asyncio.run(_done())
    for path in (f"/ui/approvals/lists/{challenge.id}", f"/ui/approvals/lists/{challenge.id}/run"):
        answer = lists.call("GET", path)
        assert answer.status_code == 503
        # The console script puts such an answer into the page, so the page stops to ask.
        assert answer.headers[STEP_REFUSED_HEADER] == "1"
        assert "cannot find every step of this list" in answer.text
        assert "Done." not in answer.text


def test_when_meho_cannot_check_a_risk_level_there_is_no_way_to_approve() -> None:
    lists = _Lists()
    ids = [_seed(1, "dangerous")]
    lists.open()
    (challenge,) = _challenges()
    begun = lists.begin(challenge.id)
    broken = patch.object(
        approval_lists,
        "resolve_composite_context",
        AsyncMock(side_effect=page.CompositeRiskLookupError()),
    )
    with broken:
        opened = lists.open()
        again = lists.begin(challenge.id)
        answer = lists.finish(challenge.id, lists.device.assertion(begun.text, origin=_ORIGIN))
    assert opened.status_code == again.status_code == answer.status_code == 503
    assert "data-passkey-touch" not in opened.text + answer.text
    assert _statuses(ids) == ["pending"]
    assert lists.runs == []
