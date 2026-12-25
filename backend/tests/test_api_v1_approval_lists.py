# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The command line gets one console link for the steps of a change.

``POST /api/v1/approvals/lists`` and ``GET /api/v1/approvals/lists/{id}``.
Both approve nothing.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update

from meho_backplane.api.v1 import approval_lists as api
from meho_backplane.auth.operator import TenantRole
from meho_backplane.auth.webauthn_models import WebAuthnCredential
from meho_backplane.auth.webauthn_service import PasskeyStoreError
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalPresenceChallenge, ApprovalRequest, AuditLog
from meho_backplane.operations.approval_rate_limit import TOO_MANY_APPROVAL_STEPS
from meho_backplane.settings import get_settings
from tests.test_api_v1_approvals_fresh_sign_in import (
    _APPROVAL_CLIENT,
    _TENANT_A,
    _client,
    _settings_env,
    _status,
    _token,
)
from tests.test_api_v1_approvals_touch_required import _TENANT_B, _park, _required, _switch

from ._oidc_jwt_helpers import mint_token

__all__ = ["_client", "_required", "_settings_env"]

_PATH = "/api/v1/approvals/lists"
_CHANGE = "gh:example/repo#7"
_Client = tuple[httpx.AsyncClient, Any]


async def _add_passkey(*, sub: str = "op-approver", tenant_id: uuid.UUID = _TENANT_A) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            WebAuthnCredential(
                tenant_id=tenant_id,
                user_sub=sub,
                credential_id=uuid.uuid4().bytes,
                public_key=b"made-up",
                sign_count=0,
                transports=[],
                label="Test phone",
                created_at=datetime.now(UTC),
            )
        )


@pytest.fixture(autouse=True)
async def _passkey(_settings_env: None) -> None:
    """The person has one real stored passkey. The route looks it up itself."""
    await _add_passkey()


async def _step(
    level: str = "dangerous", *, tenant_id: uuid.UUID = _TENANT_A, **values: Any
) -> uuid.UUID:
    request_id = await _park(level, tenant_id=tenant_id)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.id == request_id)
            .values({"work_ref": _CHANGE, **values})
        )
    return request_id


def _person(key: Any, **claims: Any) -> dict[str, str]:
    token = _token(key, sid="s-list", auth_time=int(time.time()), **claims)
    return {"Authorization": f"Bearer {token}"}


async def _make(client: _Client, body: dict[str, Any]) -> httpx.Response:
    ac, key = client
    return await ac.post(_PATH, json=body, headers=_person(key))


async def _challenges() -> list[ApprovalPresenceChallenge]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(ApprovalPresenceChallenge))).scalars())


def _reason(response: httpx.Response) -> str:
    assert response.status_code == 409, response.text
    return str(response.json()["detail"]["detail"])


@pytest.mark.usefixtures("_required")
async def test_the_link_covers_the_change_and_approves_nothing(_client: _Client) -> None:
    ids = [await _step("dangerous"), await _step("destructive")]
    await _step("dangerous", work_ref="gh:example/repo#8")
    response = await _make(_client, {"work_ref": _CHANGE})
    assert response.status_code == 200, response.text
    body = response.json()
    (row,) = await _challenges()
    assert body["list_id"] == str(row.id)
    assert body["touch_url"] == f"/ui/approvals/lists/{row.id}"
    assert body["match_code"] == row.match_code
    assert body["list_hash"] == row.card_hash
    assert (body["destructive"], body["more_waiting"]) == (1, 0)
    assert [line["approval_request_id"] for line in body["lines"]] == [str(i) for i in ids]
    assert [line["risk_level"] for line in body["lines"]] == ["dangerous", "destructive"]
    assert sum(group["count"] for group in body["summary"]) == 2
    assert (row.channel, row.session_kind) == ("cli_link", "cli")
    assert [await _status(i) for i in ids] == ["pending", "pending"]

    ac, key = _client
    run = await ac.get(f"{_PATH}/{row.id}", headers=_person(key))
    assert run.status_code == 200, run.text
    assert run.json()["state"] == "waiting"
    assert [line["status"] for line in run.json()["lines"]] == ["pending", "pending"]

    async with get_sessionmaker()() as session:
        rows = await session.execute(select(AuditLog.payload).where(AuditLog.path == _PATH))
        assert [payload["op_id"] for payload in rows.scalars()] == ["approval.list_link"]


@pytest.mark.usefixtures("_required")
async def test_exclude_leaves_a_step_out_and_ids_pick_steps(_client: _Client) -> None:
    ids = [await _step(), await _step(), await _step()]
    without = await _make(_client, {"work_ref": _CHANGE, "exclude": [str(ids[1])]})
    picked = await _make(_client, {"ids": [str(ids[2]), str(ids[0])]})
    assert without.status_code == picked.status_code == 200
    for answer in (without, picked):
        lines = [line["approval_request_id"] for line in answer.json()["lines"]]
        assert lines == [str(ids[0]), str(ids[2])]
    assert without.json()["list_hash"] == picked.json()["list_hash"]
    assert without.json()["match_code"] != picked.json()["match_code"]


@pytest.mark.usefixtures("_required")
async def test_an_id_that_does_not_wait_in_the_change_is_not_ignored(_client: _Client) -> None:
    await _step()
    foreign = await _step(tenant_id=_TENANT_B)
    for body in (
        {"work_ref": _CHANGE, "exclude": [str(uuid.uuid4())]},
        {"work_ref": _CHANGE, "exclude": [str(foreign)]},
        {"ids": [str(foreign)]},
    ):
        response = await _make(_client, body)
        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "approval_request_not_found"
    assert await _challenges() == []


@pytest.mark.usefixtures("_required")
async def test_a_step_that_cannot_be_in_a_list_is_named(_client: _Client) -> None:
    await _step()
    alone = await _step(proposed_effect={"safety_level": "dangerous", "preview_unavailable": True})
    response = await _make(_client, {"work_ref": _CHANGE})
    assert _reason(response) == "list_refused"
    (left_out,) = response.json()["detail"]["left_out"]
    assert left_out["approval_request_id"] == str(alone)
    assert "preview failed" in left_out["why"]
    assert await _challenges() == []
    without = await _make(_client, {"work_ref": _CHANGE, "exclude": [str(alone)]})
    assert without.status_code == 200


@pytest.mark.usefixtures("_required")
async def test_a_longer_change_gives_the_oldest_steps(
    _client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPROVAL_BATCH_MAX_LINES", "2")
    get_settings.cache_clear()
    ids = [await _step() for _ in range(3)]
    body = (await _make(_client, {"work_ref": _CHANGE})).json()
    assert [line["approval_request_id"] for line in body["lines"]] == [str(i) for i in ids[:2]]
    assert body["more_waiting"] == 1
    assert _reason(await _make(_client, {"ids": [str(i) for i in ids]})) == "list_too_long"


@pytest.mark.parametrize("switch", ["off", "observe"])
async def test_without_the_touch_required_there_is_no_list(
    monkeypatch: pytest.MonkeyPatch, switch: str, _client: _Client
) -> None:
    _switch(monkeypatch, switch)
    await _step()
    assert _reason(await _make(_client, {"work_ref": _CHANGE})) == "touch_not_required"


@pytest.mark.usefixtures("_required")
async def test_refusals_make_no_touch(_client: _Client) -> None:
    assert _reason(await _make(_client, {"work_ref": _CHANGE})) == "list_empty"
    caution = await _step("caution")
    assert _reason(await _make(_client, {"ids": [str(caution)]})) == "touch_not_required"
    await _step()
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(update(WebAuthnCredential).values(revoked_at=datetime.now(UTC)))
    # A passkey of another person or of another tenant does not count.
    await _add_passkey(sub="op-other")
    await _add_passkey(tenant_id=_TENANT_B)
    assert _reason(await _make(_client, {"work_ref": _CHANGE})) == "list_no_passkey"
    assert await _challenges() == []


@pytest.mark.usefixtures("_required")
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"work_ref": ""},
        {"work_ref": "   "},
        {"work_ref": "CHG-hidden\u200b7"},
        {"work_ref": "x" * 257},
        {"work_ref": None, "ids": None},
        {"ids": []},
        {"ids": ["x"]},
        {"work_ref": "a", "ids": [str(uuid.uuid4())]},
        {"ids": [str(uuid.uuid4())], "exclude": [str(uuid.uuid4())]},
        {"work_ref": "a", "list_hash": "0"},
    ],
)
async def test_a_wrong_body_is_refused(_client: _Client, body: dict[str, Any]) -> None:
    assert (await _make(_client, body)).status_code == 422


@pytest.mark.usefixtures("_required")
async def test_when_meho_cannot_look_up_passkeys_it_makes_no_link(
    _client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _down(*_args: Any, **_kwargs: Any) -> list[object]:
        raise PasskeyStoreError("MEHO could not reach its database.")

    monkeypatch.setattr(api, "list_passkeys", _down)
    await _step()
    assert (await _make(_client, {"work_ref": _CHANGE})).status_code == 503
    assert await _challenges() == []


@pytest.mark.usefixtures("_required")
async def test_a_machine_login_gets_no_list(_client: _Client) -> None:
    await _step()
    ac, key = _client
    token = mint_token(
        key,
        sub="agent-x",
        tenant_role=TenantRole.TENANT_ADMIN.value,
        tenant_id=str(_TENANT_A),
        principal_kind="agent",
        extra_claims={"azp": _APPROVAL_CLIENT, "acr": "1"},
    )
    headers = {"Authorization": f"Bearer {token}"}
    made = await ac.post(_PATH, json={"work_ref": _CHANGE}, headers=headers)
    read = await ac.get(f"{_PATH}/{uuid.uuid4()}", headers=headers)
    assert made.status_code == read.status_code == 403
    assert await _challenges() == []


@pytest.mark.usefixtures("_required")
@pytest.mark.parametrize("change", [{"approver_sub": "op-other"}, {"tenant_id": _TENANT_B}])
async def test_only_the_person_who_made_the_list_can_read_it(
    _client: _Client, change: dict[str, Any]
) -> None:
    await _step()
    await _step(tenant_id=_TENANT_B)
    list_id = (await _make(_client, {"work_ref": _CHANGE})).json()["list_id"]
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(update(ApprovalPresenceChallenge).values(**change))
    ac, key = _client
    response = await ac.get(f"{_PATH}/{list_id}", headers=_person(key))
    assert response.status_code == 404
    assert response.json()["detail"] == "approval_list_not_found"


@pytest.mark.usefixtures("_required")
async def test_the_command_line_follows_a_list_that_was_changed_on_the_page(
    _client: _Client,
) -> None:
    ids = [await _step(), await _step()]
    list_id = (await _make(_client, {"work_ref": _CHANGE})).json()["list_id"]
    new = (await _make(_client, {"ids": [str(ids[0])]})).json()["list_id"]
    ac, key = _client
    async with get_sessionmaker()() as session, session.begin():
        first = await session.get(ApprovalPresenceChallenge, uuid.UUID(list_id))
        assert first is not None
        first.list_progress = {"replaced_by": new}
        first.expires_at = first.created_at
    answer = (await ac.get(f"{_PATH}/{list_id}", headers=_person(key))).json()
    assert (answer["list_id"], answer["state"]) == (new, "waiting")
    assert [line["approval_request_id"] for line in answer["lines"]] == [str(ids[0])]


@pytest.mark.usefixtures("_required")
@pytest.mark.parametrize("gone", ["deleted", "other-tenant"])
async def test_a_list_with_a_missing_step_is_an_error_and_no_shorter_list(
    _client: _Client, gone: str
) -> None:
    ids = [await _step(), await _step()]
    list_id = (await _make(_client, {"work_ref": _CHANGE})).json()["list_id"]
    first = ApprovalRequest.id == ids[0]
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            delete(ApprovalRequest).where(first)
            if gone == "deleted"
            else update(ApprovalRequest).where(first).values(tenant_id=_TENANT_B)
        )
        # The run ended: without the check this would read as "done".
        await session.execute(
            update(ApprovalPresenceChallenge).values(
                used_at=datetime.now(UTC), list_progress={"step": 2, "state": "done"}
            )
        )
    ac, key = _client
    answer = await ac.get(f"{_PATH}/{list_id}", headers=_person(key))
    assert _reason(answer) == "list_step_missing"
    assert "cannot find every step" in answer.json()["detail"]["message"]
    assert "lines" not in answer.text


@pytest.mark.usefixtures("_required")
async def test_too_many_links_are_refused(
    _client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPROVAL_TOUCH_START_LIMIT", "1")
    get_settings.cache_clear()
    await _step()
    assert (await _make(_client, {"work_ref": _CHANGE})).status_code == 200
    refused = await _make(_client, {"work_ref": _CHANGE})
    assert refused.status_code == 429
    assert refused.json()["detail"] == TOO_MANY_APPROVAL_STEPS
    assert int(refused.headers["Retry-After"]) > 0
    assert len(await _challenges()) == 1
