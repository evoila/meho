# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The passkey touch right on the approvals page, with a MEHO passkey.

A person who added a passkey on the account page clicks "Touch to approve"
on the touch card. The browser asks for the passkey on the same page, and
the outcome card swaps into the approval window. No trip to Keycloak.

A made-up passkey device (``tests/_webauthn_soft_authenticator.py``) answers
the challenges with real signatures. The tests cover:

* the card: the touch right here for a person with a MEHO passkey, the
  link to the account page for a person without one, no way to approve
  when MEHO cannot tell whether the person has a passkey, the readable
  name of who asked and the composite operation;
* a good touch approves, with ``observe`` and with ``required``, and the
  audit row names the touch method and MEHO's id of the passkey;
* every bad case approves nothing: no user verification, a used or old
  challenge, a changed request, a touch for another request, another
  person's passkey, a passkey of another tenant, a removed passkey, a
  machine login, no CSRF token, a broken answer, the switch off.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import respx
from fastapi.responses import HTMLResponse
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth import webauthn_service as svc
from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.auth.webauthn_models import WebAuthnChallenge, WebAuthnCredential
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalPresenceChallenge,
    ApprovalRequest,
    AuditLog,
    EndpointDescriptor,
)
from meho_backplane.operations import approval_context as _approval_context
from meho_backplane.settings import get_settings
from meho_backplane.ui.csrf import CSRF_HEADER_NAME
from meho_backplane.ui.routes.approvals import routes as _approval_routes
from meho_backplane.ui.routes.approvals.passkey_touch import (
    PASSKEY_REFUSED_HEADER,
    TOUCH_CHALLENGE_HEADER,
    passkey_binding,
)
from meho_backplane.ui.routes.approvals.step_limit import STEP_REFUSED_HEADER
from tests._console_app import console_app_guard
from tests._webauthn_soft_authenticator import SoftAuthenticator
from tests.test_ui_approvals import (
    _HX_HEADERS,
    _RESUME_DISPATCH,
    _REVIEWER_SUB,
    _TENANT_A,
    _TENANT_B,
    _bff_env,
    _decision_approval_auth,
    _request_status,
    _seed_tenant,
)
from tests.test_ui_approvals_touch import _challenges, _modal, _seed_touch_request, _Touch

__all__ = ["_bff_env", "console_app_guard"]

_ORIGIN = "https://meho.test"
_PENDING = "pending"
_APPROVED = "approved"
_OTHER_SUB = "op-other-person"


@pytest.fixture(autouse=True)
def _observe(_bff_env: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("APPROVAL_PRESENCE_TOUCH", "observe")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _set_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("APPROVAL_PRESENCE_TOUCH", mode)
    get_settings.cache_clear()


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _add_passkey(
    device: SoftAuthenticator, *, sub: str = _REVIEWER_SUB, tenant_id: uuid.UUID = _TENANT_A
) -> WebAuthnCredential:
    """Add *device* as a passkey of *sub* in *tenant_id*, as the account page does."""

    async def _do() -> WebAuthnCredential:
        async with get_sessionmaker()() as db:
            options = await svc.begin_registration(
                db, tenant_id=tenant_id, user_sub=sub, user_name=sub
            )
        async with get_sessionmaker()() as db:
            return await svc.finish_registration(
                db,
                tenant_id=tenant_id,
                user_sub=sub,
                credential_json=json.dumps(device.register(options, origin=_ORIGIN)),
                label="Test laptop",
            )

    return _run(_do())


def _open_card(touch: _Touch, reason: str = "checked") -> tuple[Any, ApprovalPresenceChallenge]:
    card = touch.card(reason)
    assert card.status_code == 200, card.text
    return card, _challenges()[-1]


def _post(touch: _Touch, path: str, data: dict[str, str], *, csrf: bool = True) -> Any:
    headers = dict(_HX_HEADERS)
    if csrf:
        headers[CSRF_HEADER_NAME] = touch.csrf
    with (
        respx.mock(assert_all_called=False),
        touch.signed_in(),
        patch(_RESUME_DISPATCH, touch.resume),
    ):
        return touch.client.post(path, data=data, headers=headers)


def _begin(
    touch: _Touch, challenge_id: object, *, rid: uuid.UUID | None = None, csrf: bool = True
) -> Any:
    return _post(
        touch,
        f"/ui/approvals/{rid or touch.rid}/passkey/begin",
        {"challenge_id": str(challenge_id)},
        csrf=csrf,
    )


def _finish(
    touch: _Touch,
    challenge_id: object,
    credential: dict[str, Any] | str,
    *,
    rid: uuid.UUID | None = None,
    reason: str = "checked",
    csrf: bool = True,
) -> Any:
    text = credential if isinstance(credential, str) else json.dumps(credential)
    return _post(
        touch,
        f"/ui/approvals/{rid or touch.rid}/passkey/finish",
        {"challenge_id": str(challenge_id), "credential": text, "reason": reason},
        csrf=csrf,
    )


def _touch_and_options(touch: _Touch) -> tuple[ApprovalPresenceChallenge, str]:
    """Open the card and ask for the passkey options; the challenge row and the options."""
    _card, challenge = _open_card(touch)
    begun = _begin(touch, challenge.id)
    assert begun.status_code == 200, begun.text
    return challenge, begun.text


def _assert_refused(answer: Any, status_code: int, rid: uuid.UUID) -> None:
    assert answer.status_code == status_code, answer.text
    assert answer.headers[PASSKEY_REFUSED_HEADER] == "1"
    assert _request_status(rid) == _PENDING
    assert "meho:approval-decided" not in answer.headers.get("HX-Trigger", "")


def _decision_rows() -> list[dict[str, Any]]:
    async def _do() -> list[dict[str, Any]]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                select(AuditLog.payload).where(AuditLog.path == "approval.decision")
            )
            return list(rows.scalars())

    return _run(_do())


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------


def test_a_person_with_a_meho_passkey_gets_the_touch_right_on_the_card() -> None:
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    card, challenge = _open_card(touch)
    text = card.text
    assert "data-passkey-touch" in text
    assert f'data-begin-url="/ui/approvals/{touch.rid}/passkey/begin"' in text
    assert f'action="/ui/approvals/{touch.rid}/passkey/finish"' in text
    assert f'name="challenge_id" value="{challenge.id}"' in text
    assert "Your browser asks for your passkey right here" in text
    # The way through Keycloak is there only for a browser without passkeys.
    assert 'data-passkey-fallback data-testid="approval-touch-fallback" hidden' in text
    assert "No passkey yet?" not in text


def test_a_person_without_a_meho_passkey_gets_a_link_to_the_account_page() -> None:
    touch = _Touch()
    card, _challenge = _open_card(touch)
    assert "data-passkey-touch" not in card.text
    assert 'href="/ui/account"' in card.text
    assert 'data-testid="approval-touch-add-meho-passkey"' in card.text
    # The way through Keycloak stays the button of the card.
    assert f'hx-post="/ui/approvals/{touch.rid}/touch/start"' in card.text


def _passkey_lookup_fails() -> Any:
    """The database refuses the lookup of the person's passkeys."""
    return patch.object(
        svc, "_active_credentials", AsyncMock(side_effect=OperationalError("SELECT", {}, None))
    )


def _assert_no_way_to_approve(card: Any, rid: uuid.UUID) -> None:
    assert card.status_code == 503, card.text
    assert card.headers[STEP_REFUSED_HEADER] == "1"
    assert "MEHO could not reach its database just now" in card.text
    # No way to approve: not here, not on the sign-in page, not without a passkey.
    assert "data-passkey-touch" not in card.text
    assert "/touch/start" not in card.text
    assert f"/ui/approvals/{rid}/approve" not in card.text
    assert "No passkey yet?" not in card.text
    assert _request_status(rid) == _PENDING


@pytest.mark.parametrize("mode", ["observe", "required"])
def test_when_meho_cannot_tell_about_passkeys_the_card_offers_no_way_to_approve(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _set_mode(monkeypatch, mode)
    touch = _Touch()
    # The person has a passkey; a failed lookup must not read as "none".
    _add_passkey(SoftAuthenticator())
    with _passkey_lookup_fails():
        card = touch.card("checked")
    _assert_no_way_to_approve(card, touch.rid)


@pytest.mark.parametrize("mode", ["observe", "required"])
def test_a_refused_touch_whose_new_card_cannot_tell_about_passkeys_keeps_503(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _set_mode(monkeypatch, mode)
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    credential = device.assertion(options, origin=_ORIGIN, uv=False)
    with _passkey_lookup_fails():
        answer = _finish(touch, challenge.id, credential)
    _assert_no_way_to_approve(answer, touch.rid)
    assert answer.headers[PASSKEY_REFUSED_HEADER] == "1"


def test_a_passkey_in_another_tenant_does_not_count_on_the_card() -> None:
    touch = _Touch()
    _seed_tenant(_TENANT_B, "tenant-b")
    _add_passkey(SoftAuthenticator(), tenant_id=_TENANT_B)
    card, challenge = _open_card(touch)
    assert "data-passkey-touch" not in card.text
    begun = _begin(touch, challenge.id)
    assert begun.status_code == 400
    assert "You have no passkey" in begun.text


def test_the_card_names_who_asked_by_name_not_by_login_id() -> None:
    touch = _Touch()

    async def _name(rid: uuid.UUID, name: str | None, kind: str | None) -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalRequest, rid)
            assert row is not None
            row.principal_name = name
            row.principal_kind = kind

    _run(_name(touch.rid, "Dana Example", "user"))
    card, _c = _open_card(touch)
    assert 'data-testid="approval-touch-asked-by">Dana Example<' in card.text

    touch.rid = _seed_touch_request()
    _run(_name(touch.rid, "nightly-patcher", "agent"))
    card, _c = _open_card(touch)
    assert 'data-testid="approval-touch-asked-by">agent:nightly-patcher<' in card.text

    # A name that already starts with "agent:" gets no second one.
    touch.rid = _seed_touch_request()
    _run(_name(touch.rid, "agent:nightly-patcher", "agent"))
    card, _c = _open_card(touch)
    assert 'data-testid="approval-touch-asked-by">agent:nightly-patcher<' in card.text

    touch.rid = _seed_touch_request()
    _run(_name(touch.rid, None, None))
    card, _c = _open_card(touch)
    # No name known: the login id, as before.
    assert 'data-testid="approval-touch-asked-by">' in card.text
    assert f">{_request_sub(touch.rid)}<" in card.text


def _request_sub(rid: uuid.UUID) -> str:
    async def _do() -> str:
        async with get_sessionmaker()() as session:
            row = await session.get(ApprovalRequest, rid)
            assert row is not None
            return row.principal_sub

    return str(_run(_do()))


def test_the_card_names_the_composite_operation_and_the_step() -> None:
    touch = _Touch()
    parent_id, child_id = uuid.uuid4(), uuid.uuid4()

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for audit_id, parent, op_id in (
                (parent_id, None, "vmware.composite.vm.rebuild"),
                (child_id, parent_id, "vsphere.vm.destroy"),
            ):
                session.add(
                    AuditLog(
                        id=audit_id,
                        operator_sub="svc-blueprint",
                        method="POST",
                        path=op_id,
                        status_code=202,
                        tenant_id=_TENANT_A,
                        parent_audit_id=parent,
                        payload={"op_id": op_id},
                    )
                )
                await session.flush()
            row = await session.get(ApprovalRequest, touch.rid)
            assert row is not None
            row.request_audit_id = child_id

    _run(_seed())
    card, _c = _open_card(touch)
    assert 'data-testid="approval-touch-operation">vmware.composite.vm.rebuild<' in card.text
    assert 'data-testid="approval-touch-step">vsphere.vm.destroy<' in card.text
    # MEHO has no row for the composite: the card says whose level it shows.
    assert 'data-testid="approval-touch-risk">dangerous (this step)<' in card.text

    async def _composite_row() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                EndpointDescriptor(
                    product="vmware",
                    version="9.0",
                    impl_id="vmware-rest",
                    op_id="vmware.composite.vm.rebuild",
                    source_kind="composite",
                    safety_level="destructive",
                    requires_approval=True,
                    parameter_schema={},
                    summary="Rebuild a VM",
                    tenant_id=None,
                )
            )

    _run(_composite_row())
    card, _c = _open_card(touch)
    assert 'data-testid="approval-touch-risk">destructive<' in card.text
    assert "vmware.composite.vm.rebuild (destructive)" in _modal(touch)


@pytest.mark.parametrize("mode", ["observe", "required"])
def test_composite_risk_lookup_failure_fails_closed_across_touch_and_window(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A policy lookup error fails closed: no approval button on card, window, link, or begin."""
    _set_mode(monkeypatch, mode)
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    parent_id, child_id = uuid.uuid4(), uuid.uuid4()

    async def _seed_composite() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for audit_id, parent, op_id in (
                (parent_id, None, "vmware.composite.vm.rebuild"),
                (child_id, parent_id, "vsphere.vm.destroy"),
            ):
                session.add(
                    AuditLog(
                        id=audit_id,
                        operator_sub="svc-blueprint",
                        method="POST",
                        path=op_id,
                        status_code=202,
                        tenant_id=_TENANT_A,
                        parent_audit_id=parent,
                        payload={"op_id": op_id},
                    )
                )
                await session.flush()
            session.add(
                EndpointDescriptor(
                    product="vmware",
                    version="9.0",
                    impl_id="vmware-rest",
                    op_id="vmware.composite.vm.rebuild",
                    source_kind="composite",
                    safety_level="destructive",
                    requires_approval=True,
                    parameter_schema={},
                    summary="Rebuild a VM",
                    tenant_id=None,
                )
            )
            row = await session.get(ApprovalRequest, touch.rid)
            assert row is not None
            row.request_audit_id = child_id

    _run(_seed_composite())
    # Grab a valid window card_hash and a valid touch challenge before the outage.
    shown_hash = _card_hash(_modal(touch))
    _ok_card, existing_challenge = _open_card(touch)
    assert len(_challenges()) == 1

    lookup_fails = patch.object(
        _approval_context,
        "load_overrides",
        AsyncMock(side_effect=OperationalError("SELECT", {}, RuntimeError("db down"))),
    )
    with lookup_fails:
        # 1. Touch card POST fails closed with 503 and offers no approval button.
        card = touch.card("checked")
        assert card.status_code == 503, card.text
        assert card.headers[STEP_REFUSED_HEADER] == "1"
        assert "MEHO could not check the risk level" in card.text
        assert "data-passkey-touch" not in card.text
        assert "/touch/start" not in card.text
        assert f"/ui/approvals/{touch.rid}/approve" not in card.text
        assert "Touch to approve" not in card.text
        assert "Approve without a passkey" not in card.text

        # 2. Inline approval window GET fails closed with 503 and offers no approval button.
        with respx.mock(assert_all_called=False), touch.signed_in():
            window = touch.client.get(f"/ui/approvals/{touch.rid}", headers=_HX_HEADERS)
        assert window.status_code == 503, window.text
        assert window.headers[STEP_REFUSED_HEADER] == "1"
        assert "MEHO could not check the risk level" in window.text
        assert "data-passkey-touch" not in window.text
        assert 'data-action="approve"' not in window.text
        assert f"/ui/approvals/{touch.rid}/touch" not in window.text
        assert f"/ui/approvals/{touch.rid}/approve" not in window.text
        assert 'name="card_hash"' not in window.text

        # 3. CLI touch link GET fails closed with 503 and offers no approval button.
        with respx.mock(assert_all_called=False), touch.signed_in():
            link_page = touch.client.get(
                f"/ui/approvals/{touch.rid}/touch?challenge={existing_challenge.id}"
            )
        assert link_page.status_code == 503, link_page.text
        assert link_page.headers[STEP_REFUSED_HEADER] == "1"
        assert "MEHO could not check the risk level" in link_page.text
        assert "data-passkey-touch" not in link_page.text
        assert "/touch/start" not in link_page.text
        assert f"/ui/approvals/{touch.rid}/approve" not in link_page.text

        # 4. /passkey/begin refuses to start (both inline window and touch card flows).
        begun_window = _begin_from_window(touch, shown_hash)
        assert begun_window.status_code == 503, begun_window.text
        assert "MEHO could not check the risk level" in begun_window.text
        assert TOUCH_CHALLENGE_HEADER not in begun_window.headers

        begun_card = _begin(touch, existing_challenge.id)
        assert begun_card.status_code == 503, begun_card.text
        assert "MEHO could not check the risk level" in begun_card.text
        assert TOUCH_CHALLENGE_HEADER not in begun_card.headers

    # No new challenge was created and the request remains pending.
    assert len(_challenges()) == 1
    assert _request_status(touch.rid) == _PENDING


def test_a_request_that_is_not_part_of_a_composite_shows_its_own_operation() -> None:
    touch = _Touch()
    card, _c = _open_card(touch)
    assert 'data-testid="approval-touch-operation">vsphere.vm.destroy<' in card.text
    assert 'data-testid="approval-touch-step"' not in card.text


# ---------------------------------------------------------------------------
# Approve in the approval window: the passkey prompt at once
# ---------------------------------------------------------------------------


def _card_hash(window: str) -> str:
    found = re.search(r'name="card_hash" value="([0-9a-f]{64})"', window)
    assert found is not None, window
    return found.group(1)


def _begin_from_window(touch: _Touch, card_hash: str, *, rid: uuid.UUID | None = None) -> Any:
    path = f"/ui/approvals/{rid or touch.rid}/passkey/begin"
    return _post(touch, path, {"card_hash": card_hash})


@pytest.mark.parametrize("mode", ["observe", "required"])
def test_approve_in_the_window_asks_for_the_passkey_with_no_card_between(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _set_mode(monkeypatch, mode)
    touch = _Touch()
    device = SoftAuthenticator()
    passkey = _add_passkey(device)
    window = _modal(touch)
    assert window.count("data-passkey-touch\n") == 1
    assert 'form="meho-approval-touch-form"' in window
    assert "match code" not in window
    assert "Continue to the passkey touch" not in window
    # With ``required`` there is no way around the touch.
    assert ("Other ways to approve" in window) is (mode == "observe")
    assert _challenges() == []

    begun = _begin_from_window(touch, _card_hash(window))
    assert begun.status_code == 200, begun.text
    (challenge,) = _challenges()
    assert begun.headers[TOUCH_CHALLENGE_HEADER] == str(challenge.id)
    assert challenge.card_hash == _card_hash(window)
    answer = _finish(touch, challenge.id, device.assertion(begun.text, origin=_ORIGIN))
    assert answer.status_code == 200, answer.text
    assert answer.headers["HX-Trigger"] == "meho:approval-decided"
    assert "HX-Redirect" not in answer.headers
    assert _request_status(touch.rid) == _APPROVED
    auth = _decision_approval_auth(touch.rid)
    assert isinstance(auth, dict)
    proof = auth["presence"] if mode == "required" else auth["presence_observe"]
    assert proof["touch_method"] == "webauthn"
    assert proof["passkey_id"] == str(passkey.id)


def test_the_window_asks_for_nothing_when_the_request_is_not_the_one_it_showed() -> None:
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    shown = _card_hash(_modal(touch))

    async def _change() -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalRequest, touch.rid)
            assert row is not None
            row.proposed_effect = {**(row.proposed_effect or {}), "params": {"vm": "vm-2"}}

    _run(_change())
    for card_hash in (shown, "", "0" * 64):
        begun = _begin_from_window(touch, card_hash)
        assert begun.status_code == 409, begun.text
        assert "This request changed after you opened it." in begun.text
        assert TOUCH_CHALLENGE_HEADER not in begun.headers
    assert _begin_from_window(touch, "0" * 65).status_code == 422
    assert _challenges() == []
    assert _request_status(touch.rid) == _PENDING


def test_a_request_that_changed_during_the_prompt_is_not_approved() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    begun = _begin_from_window(touch, _card_hash(_modal(touch)))

    async def _change() -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalRequest, touch.rid)
            assert row is not None
            row.params_hash = "f" * 64

    _run(_change())
    credential = device.assertion(begun.text, origin=_ORIGIN)
    answer = _finish(touch, begun.headers[TOUCH_CHALLENGE_HEADER], credential)
    _assert_refused(answer, 409, touch.rid)


def test_the_window_starts_no_prompt_for_a_request_the_person_cannot_approve() -> None:
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    card_hash = _card_hash(_modal(touch))

    async def _decide() -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalRequest, touch.rid)
            assert row is not None
            row.status = "rejected"

    _run(_decide())
    begun = _begin_from_window(touch, card_hash)
    assert begun.status_code == 409, begun.text
    assert "You cannot approve this request with a passkey now." in begun.text

    _seed_tenant(_TENANT_B, "tenant-b")
    other = _seed_touch_request(tenant_id=_TENANT_B)
    assert _begin_from_window(touch, card_hash, rid=other).status_code == 404
    assert _challenges() == []


def test_the_window_offers_the_card_without_a_meho_passkey_in_this_tenant() -> None:
    touch = _Touch()
    _seed_tenant(_TENANT_B, "tenant-b")
    _add_passkey(SoftAuthenticator(), tenant_id=_TENANT_B)
    _add_passkey(SoftAuthenticator(), sub=_OTHER_SUB)
    window = _modal(touch)
    assert "data-passkey-touch" not in window
    assert "Continue to the passkey touch" in window


def test_when_meho_cannot_tell_about_passkeys_the_window_offers_only_the_card() -> None:
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    with _passkey_lookup_fails():
        window = _modal(touch)
    assert "data-passkey-touch" not in window
    # The card looks again and fails closed.
    assert "Continue to the passkey touch" in window
    assert f'hx-post="/ui/approvals/{touch.rid}/approve"' not in window


@pytest.mark.parametrize("mode", ["observe", "required"])
@pytest.mark.parametrize(
    ("earlier_state", "warning_marker", "confirm_label"),
    [
        ("pending", 'data-approval-confirm="out-of-order"', "Approve step 2 anyway"),
        ("failed", 'data-approval-confirm="blocked-step"', "Approve anyway"),
    ],
    ids=["pending-earlier-step", "failed-earlier-step"],
)
def test_earlier_step_warnings_gate_both_passkey_and_other_ways_to_approve(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    earlier_state: str,
    warning_marker: str,
    confirm_label: str,
) -> None:
    """Out-of-order and failed-earlier-step gates cover Approve and Other ways to approve."""
    _set_mode(monkeypatch, mode)
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    first = _seed_touch_request()

    async def _chain() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for minute, rid in enumerate((first, touch.rid)):
                row = await session.get(ApprovalRequest, rid)
                assert row is not None
                row.work_ref = "gh:evoila/meho#7"
                row.created_at = datetime(2026, 6, 1, 9, minute, tzinfo=UTC)
            if earlier_state == "failed":
                earlier = await session.get(ApprovalRequest, first)
                assert earlier is not None
                earlier.status = _APPROVED
                earlier.reviewed_by = _REVIEWER_SUB
                earlier.decided_at = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
                earlier.resumed_at = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
                earlier.resume_result = {"status": "error", "error": "connect failed"}

    _run(_chain())
    window = _modal(touch)
    assert window.count('id="meho-approval-touch-form"') == 1
    assert window.count("data-passkey-touch-status") == 1
    assert window.count('data-action="other-ways-to-approve"') == (1 if mode == "observe" else 0)

    decision_bar = window.split("data-approval-decision-bar", 1)[1]
    phase1, after_reject = decision_bar.split("x-show=\"armed === 'reject'\"", 1)
    _reject_block, after_early = after_reject.split("x-show=\"armed === 'approve-early'\"", 1)
    early_block, approve_block = after_early.split("x-show=\"armed === 'approve'\"", 1)

    # Phase 1 only arms the extra confirmation: neither passkey nor fallback is exposed.
    assert "armed = 'approve-early'" in phase1
    assert 'id="meho-approval-touch-form"' not in phase1
    assert 'data-action="other-ways-to-approve"' not in phase1
    assert "Other ways to approve" not in phase1

    # The extra confirmation block shows the earlier-step warning and moves to armed='approve'.
    assert warning_marker in early_block
    assert confirm_label in early_block
    assert "armed = 'approve'" in early_block
    assert 'id="meho-approval-touch-form"' not in early_block
    assert 'data-action="other-ways-to-approve"' not in early_block
    assert "Other ways to approve" not in early_block

    # Only after the extra confirmation is armed are the passkey prompt and (in observe)
    # "Other ways to approve" reachable.
    assert 'id="meho-approval-touch-form"' in approve_block
    assert "data-passkey-touch-status" in approve_block
    assert window.index(confirm_label) < window.index('id="meho-approval-touch-form"')
    if mode == "observe":
        assert 'data-action="other-ways-to-approve"' in approve_block
        assert "Other ways to approve" in approve_block
        assert f'hx-post="/ui/approvals/{touch.rid}/touch"' in approve_block
        assert window.index(confirm_label) < window.index('data-action="other-ways-to-approve"')
    else:
        assert "Other ways to approve" not in window


# ---------------------------------------------------------------------------
# A good touch
# ---------------------------------------------------------------------------


def test_the_options_ask_for_user_verification_and_allow_only_the_persons_passkey() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    _add_passkey(SoftAuthenticator(), sub=_OTHER_SUB)
    challenge, options_json = _touch_and_options(touch)
    options = json.loads(options_json)
    assert options["userVerification"] == "required"
    assert options["rpId"] == "meho.test"
    allowed = [entry["id"] for entry in options["allowCredentials"]]
    assert allowed == [base64.urlsafe_b64encode(device.credential_id).decode().rstrip("=")]

    async def _stored() -> list[WebAuthnChallenge]:
        async with get_sessionmaker()() as session:
            return list((await session.execute(select(WebAuthnChallenge))).scalars())

    (stored,) = [row for row in _run(_stored()) if row.purpose == "approve"]
    assert stored.binding_hash == passkey_binding(challenge, touch.rid)
    assert stored.tenant_id == _TENANT_A
    assert stored.user_sub == _REVIEWER_SUB


def test_a_good_touch_approves_in_place_and_the_audit_row_names_the_passkey() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    passkey = _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    assert answer.status_code == 200, answer.text
    assert answer.headers["HX-Trigger"] == "meho:approval-decided"
    assert "Location" not in answer.headers
    assert _request_status(touch.rid) == _APPROVED
    auth = _decision_approval_auth(touch.rid)
    assert isinstance(auth, dict)
    assert auth["presence_observe"] == {
        "result": "ok",
        "challenge_id": str(challenge.id),
        "touch_method": "webauthn",
        "passkey_id": str(passkey.id),
    }
    # The credential id of the device never goes on the audit row.
    raw_id = base64.urlsafe_b64encode(device.credential_id).decode().rstrip("=")
    assert raw_id not in json.dumps(_decision_rows())
    (used,) = _challenges()
    assert used.used_at is not None


def test_the_touch_is_logged_as_done_only_when_the_approve_is_saved() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    # The approve itself refuses (as for a request another person decided
    # first): the detail card comes back with no outcome trigger.
    refused = HTMLResponse("refused", status_code=409)
    with (
        patch.object(_approval_routes, "_decide", AsyncMock(return_value=refused)),
        capture_logs() as events,
    ):
        answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    assert answer.status_code == 409
    assert "ui_approval_passkey_touch_done" not in [e["event"] for e in events]

    touch.rid = _seed_touch_request()
    challenge, options = _touch_and_options(touch)
    with capture_logs() as events:
        answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    assert answer.status_code == 200, answer.text
    assert "ui_approval_passkey_touch_done" in [e["event"] for e in events]


def test_with_required_the_touch_is_the_proof_of_the_approve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, "required")
    touch = _Touch()
    device = SoftAuthenticator()
    passkey = _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    assert answer.status_code == 200, answer.text
    assert _request_status(touch.rid) == _APPROVED
    auth = _decision_approval_auth(touch.rid)
    assert isinstance(auth, dict)
    assert auth["method"] == "passkey_touch"
    assert auth["presence"]["touch_method"] == "webauthn"
    assert auth["presence"]["passkey_id"] == str(passkey.id)
    assert auth["binding"]["request_ids"] == [str(touch.rid)]
    assert auth["binding"]["card_hash"] == challenge.card_hash
    assert auth["binding"]["challenge_id"] == str(challenge.id)


# ---------------------------------------------------------------------------
# Bad answers approve nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["observe", "required"])
def test_a_touch_without_user_verification_is_refused(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _set_mode(monkeypatch, mode)
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN, uv=False))
    _assert_refused(answer, 400, touch.rid)
    assert "MEHO did not accept this passkey answer" in answer.text
    # The card comes back with a new match code.
    assert 'data-testid="approval-touch-card"' in answer.text
    assert len(_challenges()) == 2


def test_a_challenge_works_once_also_after_a_failed_answer() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    bad = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN, tamper=True))
    _assert_refused(bad, 400, touch.rid)
    again = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    _assert_refused(again, 400, touch.rid)
    assert "not valid any more" in again.text


def test_a_good_answer_sent_twice_approves_once() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    good = device.assertion(options, origin=_ORIGIN)
    assert _finish(touch, challenge.id, good).status_code == 200
    replay = _finish(touch, challenge.id, good)
    assert replay.status_code == 409
    assert replay.headers[PASSKEY_REFUSED_HEADER] == "1"
    assert len(_decision_rows()) == 1


def test_an_old_challenge_is_refused() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)

    async def _age() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(WebAuthnChallenge).values(
                    expires_at=datetime.now(UTC) - timedelta(seconds=1)
                )
            )

    _run(_age())
    answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    _assert_refused(answer, 400, touch.rid)


def test_a_request_that_changed_after_the_card_is_not_approved() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)

    async def _change() -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(ApprovalRequest, touch.rid)
            assert row is not None
            row.proposed_effect = {**(row.proposed_effect or {}), "vm": "another-vm"}

    _run(_change())
    answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    _assert_refused(answer, 409, touch.rid)
    assert "The request changed" in answer.text
    assert _decision_rows() == []


def test_a_touch_for_one_request_does_not_approve_another() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    first, options = _touch_and_options(touch)
    first_rid = touch.rid
    touch.rid = _seed_touch_request()
    _card, second = _open_card(touch)
    # The card of the second request with the touch of the first one.
    swapped = _finish(touch, second.id, device.assertion(options, origin=_ORIGIN))
    _assert_refused(swapped, 400, touch.rid)
    # The challenge of the first card, sent to the address of the second request.
    wrong_address = _finish(touch, first.id, {}, rid=touch.rid)
    _assert_refused(wrong_address, 409, touch.rid)
    assert _request_status(first_rid) == _PENDING


def test_another_persons_passkey_is_refused() -> None:
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    other = SoftAuthenticator()
    _add_passkey(other, sub=_OTHER_SUB)
    challenge, options = _touch_and_options(touch)
    answer = _finish(touch, challenge.id, other.assertion(options, origin=_ORIGIN))
    _assert_refused(answer, 400, touch.rid)


def test_a_removed_passkey_is_refused() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    passkey = _add_passkey(device)
    challenge, options = _touch_and_options(touch)

    async def _remove() -> None:
        async with get_sessionmaker()() as db:
            await svc.revoke_passkey(
                db, tenant_id=_TENANT_A, user_sub=_REVIEWER_SUB, passkey_id=passkey.id
            )

    _run(_remove())
    answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    _assert_refused(answer, 400, touch.rid)


def test_a_request_of_another_tenant_gets_no_passkey_challenge() -> None:
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    _card, challenge = _open_card(touch)
    _seed_tenant(_TENANT_B, "tenant-b")
    other_rid = _seed_touch_request(tenant_id=_TENANT_B)
    assert _begin(touch, challenge.id, rid=other_rid).status_code == 409
    answer = _finish(touch, challenge.id, {}, rid=other_rid)
    assert answer.status_code == 404
    assert _request_status(other_rid) == _PENDING


@pytest.mark.parametrize("credential", ["", "not json", "{}", json.dumps({"id": 5})])
def test_a_broken_answer_is_refused(credential: str) -> None:
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    challenge, _options = _touch_and_options(touch)
    answer = _finish(touch, challenge.id, credential)
    _assert_refused(answer, 400, touch.rid)


def test_a_machine_login_is_refused() -> None:
    touch = _Touch()
    _add_passkey(SoftAuthenticator())
    _card, challenge = _open_card(touch)
    touch.operator = touch.operator.model_copy(update={"principal_kind": PrincipalKind.AGENT})
    assert _begin(touch, challenge.id).status_code == 403
    assert _finish(touch, challenge.id, {}).status_code == 403
    assert _request_status(touch.rid) == _PENDING


def test_both_steps_need_the_csrf_token() -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    assert _begin(touch, challenge.id, csrf=False).status_code == 403
    answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN), csrf=False)
    assert answer.status_code == 403
    assert _request_status(touch.rid) == _PENDING


def test_with_the_switch_off_no_touch_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    touch = _Touch()
    device = SoftAuthenticator()
    _add_passkey(device)
    challenge, options = _touch_and_options(touch)
    _set_mode(monkeypatch, "off")
    assert _begin(touch, challenge.id).status_code == 409
    answer = _finish(touch, challenge.id, device.assertion(options, origin=_ORIGIN))
    assert answer.status_code == 200
    assert 'data-testid="approval-touch-card"' not in answer.text
    assert _request_status(touch.rid) == _PENDING
