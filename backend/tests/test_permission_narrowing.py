# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A permission restriction of a session, a hosted agent run or a login client.

Each test goes through the real ``dispatch`` or a real route. The operation
is a stand-in that counts its runs; it waits for a person for every caller.

* No header changes what a restricted login may call.
* A restriction refuses before a standing grant counts, and it never gives
  a right: a call it allows still waits, and a Reader stays a Reader.
* A restriction that ended while a request waited stops the approved call on
  every path: the approve route, the agent's own wait and the re-run.
* Each step of a multi-step operation is asked about.
* A restriction of another tenant does not count.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from meho_backplane.agent.invoke import current_agent_run_id_var
from meho_backplane.api.v1.approvals import get_approval_request
from meho_backplane.auth.client_identity import sid_hash
from meho_backplane.auth.narrowing_record import AGENT_RUN, CLIENT, SESSION
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentRun,
    AgentRunTrigger,
    AuditLog,
    PermissionNarrowing,
    Target,
)
from meho_backplane.operations import dispatch
from meho_backplane.operations._preview import AGENT_REQUESTER_RECORD_KEY, REQUESTER_RECORD_KEY
from meho_backplane.operations.approval_queue import resume_dispatch_after_approval
from meho_backplane.operations.deny_reasons import PERMISSION_NARROWED
from meho_backplane.operations.narrowing import NARROWING_KEY
from tests import test_approved_run_level_in_force as levelpack
from tests import test_approved_run_saved_step_first as steprun
from tests._people_behind_helpers import give_known_person
from tests._step_lists import declare_steps
from tests.test_agent_grant_required import _AGENT, _grant, _operator
from tests.test_approved_run_rights import (
    _CONNECTOR,
    _OP,
    _PARAMS,
    _REVIEWER_SUB,
    _RUNS,
    _TENANT,
    _approve,
    _approve_on_route,
    _park,
    _park_and_fail_first_run,
    _person,
    _raise_risk_level,
    _request,
    _requester_token,
    _required_settings_env,
    _rerun,
    _reset_state,
    client,
    op,
    stub_embedding_service,
)

__all__ = [
    "_required_settings_env",
    "_reset_state",
    "client",
    "op",
    "stub_embedding_service",
]

_SID = "made-up-sign-in-session"
_GATEWAY = "made-up-gateway"
_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000f463")


@pytest.fixture(autouse=True)
def _no_run_left() -> Iterator[None]:
    steprun._SENT.clear()
    steprun._STEP_TARGET.clear()
    yield
    steprun._SENT.clear()


async def _restrict(
    bound_to: str = SESSION,
    value: str | None = None,
    *,
    tenant_id: uuid.UUID = _TENANT,
    max_safety_level: str = "dangerous",
    **limits: Any,
) -> uuid.UUID:
    """An admin restricts one session (by default :data:`_SID`), run or login client."""
    row = PermissionNarrowing(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        bound_to=bound_to,
        bound_value=value or str(sid_hash(_SID)),
        max_safety_level=max_safety_level,
        created_by_sub="admin-1",
        **limits,
    )
    async with get_sessionmaker()() as session, session.begin():
        session.add(row)
        return row.id


async def _change(restriction: uuid.UUID, **values: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(PermissionNarrowing)
            .where(PermissionNarrowing.id == restriction)
            .values(**values)
        )


async def _end(restriction: uuid.UUID, how: str) -> None:
    """End *restriction* in one of the ways it can end while a request waits."""
    now = datetime.now(UTC)
    if how == "revoked":
        await _change(restriction, revoked_at=now)
    elif how == "ran_out":
        await _change(restriction, expires_at=now - timedelta(seconds=1))
    elif how == "deleted":
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                delete(PermissionNarrowing).where(PermissionNarrowing.id == restriction)
            )
    elif how == "replaced":
        old = await _row(restriction)
        await _change(restriction, revoked_at=now)
        await _restrict(old.bound_to, old.bound_value)
    elif how == "made_smaller":
        await _change(restriction, allowed_ops=["vault.kv.other"])
    else:
        assert how == "kept"


async def _row(restriction: uuid.UUID) -> PermissionNarrowing:
    async with get_sessionmaker()() as session:
        row = await session.get(PermissionNarrowing, restriction)
        assert row is not None
        return row


def _in_session(operator: Operator) -> Operator:
    """*operator* with a token of the sign-in :data:`_SID`, made for the gateway's client."""
    return operator.model_copy(update={"sid": _SID, "azp": _GATEWAY})


async def _stored_target() -> Target:
    from tests.test_agent_grant_required import _seed_vault_target

    return await _seed_vault_target()


async def _call(operator: Operator, target: Any) -> Any:
    await give_known_person(operator)
    return await dispatch(
        operator=operator, connector_id=_CONNECTOR, op_id=_OP, target=target, params=_PARAMS
    )


def _assert_refused(result: Any) -> None:
    assert result.status == "denied", result
    assert result.extras["reason_code"] == PERMISSION_NARROWED, result
    assert _RUNS == []


async def _store_run(run_id: uuid.UUID, parent: uuid.UUID | None = None) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            AgentRun(
                id=run_id,
                tenant_id=_TENANT,
                identity_sub="person-1",
                trigger=AgentRunTrigger.DIRECT.value,
                model_tier="standard",
                parent_run_id=parent,
            )
        )


# --- What a restriction allows -------------------------------------------------------


@pytest.mark.parametrize(
    "limits",
    [
        {},
        {"allowed_ops": [_OP]},
        {"allowed_ops": ["vault.kv.*"]},
        {"allowed_connectors": ["vault"]},
        {"max_safety_level": "caution"},
        {"allowed_targets": "this one"},
    ],
    ids=str,
)
@pytest.mark.usefixtures("op")
async def test_a_call_inside_the_restriction_still_waits_for_a_person(
    limits: dict[str, Any],
) -> None:
    target = await _stored_target()
    if "allowed_targets" in limits:
        limits = {"allowed_targets": [str(target.id)]}
    await _restrict(**limits)

    result = await _call(_in_session(_person("person-1")), target)

    assert result.status == "awaiting_approval", result


@pytest.mark.parametrize(
    "limits",
    [
        {"allowed_ops": []},
        {"allowed_ops": ["vault.kv.other", "VAULT.KV.*"]},
        {"allowed_ops": {_OP: True}},
        {"allowed_ops": [_OP, 7]},
        {"allowed_targets": []},
        # A target is named by its id: a name can be given to another target later.
        {"allowed_targets": ["vault-grant-test", str(_OTHER_TENANT)]},
        {"allowed_connectors": []},
        {"allowed_connectors": ["kubernetes", ""]},
        {"max_safety_level": "safe"},
    ],
    ids=str,
)
@pytest.mark.usefixtures("op")
async def test_a_call_outside_the_restriction_is_refused(limits: dict[str, Any]) -> None:
    restriction = await _restrict(**limits)

    result = await _call(_in_session(_person("person-1")), await _stored_target())

    _assert_refused(result)
    async with get_sessionmaker()() as session:
        (row,) = await session.scalars(select(AuditLog).where(AuditLog.path == _OP))
    assert row.policy_rule == "model:narrowed"
    assert str(restriction) in str(row.payload)


@pytest.mark.usefixtures("op")
async def test_a_call_with_no_target_is_refused_under_a_target_list() -> None:
    await _restrict(allowed_targets=[str(uuid.uuid4())])

    _assert_refused(await _call(_in_session(_person("person-1")), None))


@pytest.mark.usefixtures("op")
async def test_every_restriction_must_allow_the_call() -> None:
    """The session's restriction allows the call; the one of the login client does not."""
    target = await _stored_target()
    await _restrict(SESSION, allowed_ops=[_OP])
    await _restrict(CLIENT, _GATEWAY, allowed_ops=["vault.kv.other"])

    _assert_refused(await _call(_in_session(_person("person-1")), target))


@pytest.mark.parametrize("how", ["revoked", "ran_out"])
@pytest.mark.usefixtures("op")
async def test_a_restriction_that_ended_allows_nothing(how: str) -> None:
    target = await _stored_target()
    await _end(await _restrict(), how)

    _assert_refused(await _call(_in_session(_person("person-1")), target))

    # A new restriction that holds lets the session ask again.
    await _restrict()
    again = await _call(_in_session(_person("person-1")), target)
    assert again.status == "awaiting_approval", again


@pytest.mark.usefixtures("op")
async def test_a_restriction_of_another_tenant_does_not_count() -> None:
    """The same session, client and run in a second tenant: no limit here, and no lift there."""
    target = await _stored_target()
    for how in ("kept", "revoked"):
        await _end(await _restrict(tenant_id=_OTHER_TENANT, allowed_ops=[]), how)
        await _end(await _restrict(CLIENT, _GATEWAY, tenant_id=_OTHER_TENANT), how)

    result = await _call(_in_session(_person("person-1")), target)
    assert result.status == "awaiting_approval", result

    await _restrict(allowed_ops=[])
    await _restrict(tenant_id=_OTHER_TENANT)
    _assert_refused(await _call(_in_session(_person("person-1")), target))


@pytest.mark.parametrize("level", ["destructive", "unknown", ""])
async def test_the_database_refuses_a_highest_level_above_dangerous(level: str) -> None:
    with pytest.raises(IntegrityError):
        await _restrict(max_safety_level=level)


# --- No header changes it ------------------------------------------------------------


@pytest.mark.parametrize("bound_to", [SESSION, CLIENT])
@pytest.mark.usefixtures("op")
async def test_no_header_changes_what_a_restricted_login_may_call(
    client: tuple[httpx.AsyncClient, Any], bound_to: str
) -> None:
    """The restriction comes from the checked token: with, without and with other headers."""
    from tests._oidc_jwt_helpers import mint_token

    ac, key = client
    await _stored_target()
    await _restrict(bound_to, _GATEWAY if bound_to == CLIENT else None, allowed_ops=[])

    def _bearer(**claims: str) -> dict[str, str]:
        token = mint_token(
            key,
            sub="person-1",
            tenant_id=str(_TENANT),
            tenant_role=TenantRole.OPERATOR.value,
            extra_claims=claims,
        )
        return {"Authorization": f"Bearer {token}"}

    async def _post(headers: dict[str, str]) -> dict[str, Any]:
        body = {
            "connector_id": _CONNECTOR,
            "op_id": _OP,
            "target": "vault-grant-test",
            "params": _PARAMS,
        }
        response = await ac.post("/api/v1/operations/call", json=body, headers=headers)
        assert response.status_code == 200, response.text
        answer: dict[str, Any] = response.json()
        return answer

    restricted = _bearer(sid=_SID, azp=_GATEWAY)
    for extra in (
        {},
        {"Mcp-Session-Id": str(uuid.uuid4())},
        {"Meho-Session-Id": str(uuid.uuid4()), "Meho-Work-Ref": "gh:made/up#1"},
        {"sid": "another", "azp": "another", "X-Narrowing": "none"},
    ):
        answer = await _post({**restricted, **extra})
        assert answer["status"] == "denied", (extra, answer)
        assert answer["extras"]["reason_code"] == PERMISSION_NARROWED, (extra, answer)

    # The control: another sign-in through another login client is not restricted.
    other = await _post(_bearer(sid="another-sign-in", azp="another-client"))
    assert other["status"] == "awaiting_approval", other


# --- Before grants, and never a right ------------------------------------------------


@pytest.mark.usefixtures("op")
async def test_an_allow_grant_of_an_agent_does_not_lift_the_restriction() -> None:
    target = await _stored_target()
    await _grant(_OP, "auto-execute")
    await _restrict(CLIENT, _AGENT, allowed_ops=["vault.kv.other"])

    _assert_refused(await _call(_operator(), target))


@pytest.mark.usefixtures("op")
async def test_a_wide_restriction_gives_a_reader_no_change() -> None:
    target = await _stored_target()
    await _restrict(allowed_ops=["*"], allowed_connectors=["vault"])
    reader = _in_session(_person("person-1", TenantRole.READ_ONLY))

    result = await _call(reader, target)

    assert result.status == "denied", result
    assert result.extras["reason_code"] == "insufficient_role", result


@pytest.mark.usefixtures("op")
async def test_a_destructive_call_is_refused_under_the_widest_restriction() -> None:
    target = await _stored_target()
    await _raise_risk_level("destructive")
    await _restrict(allowed_ops=["*"])

    _assert_refused(await _call(_in_session(_person("person-1")), target))


# --- A restriction that ends while the request waits ---------------------------------


async def _wait_run(asker: Operator, request_id: uuid.UUID) -> tuple[str, str]:
    """The agent's own wait resumes its approved call."""
    from meho_backplane.agent.approval_wait import _resume_approved_or_already_resumed

    await _approve(request_id, _person(_REVIEWER_SUB))
    envelope = await _resume_approved_or_already_resumed(
        operator=asker,
        call_arguments={
            "connector_id": _CONNECTOR,
            "op_id": _OP,
            "params": _PARAMS,
            "target": "vault-grant-test",
        },
        awaiting_envelope={"op_id": _OP, "extras": {}},
        approval_request_id=request_id,
    )
    return envelope["status"], str(envelope)


@pytest.mark.parametrize(
    "how", ["revoked", "ran_out", "deleted", "replaced", "made_smaller", "kept"]
)
@pytest.mark.parametrize("path", ["approve_rest", "agent_wait"])
@pytest.mark.parametrize("bound_to", [SESSION, CLIENT, AGENT_RUN])
@pytest.mark.usefixtures("op")
async def test_the_approved_call_runs_only_under_the_restriction_it_was_asked_under(
    client: tuple[httpx.AsyncClient, Any], bound_to: str, path: str, how: str
) -> None:
    """``replaced``: a new, wider restriction of the same caller does not bring it back."""
    await _grant(_OP, "needs-approval")
    asker = _in_session(_operator())
    run_id = uuid.uuid4()
    await _store_run(run_id)
    value = {SESSION: None, CLIENT: _GATEWAY, AGENT_RUN: str(run_id)}[bound_to]
    restriction = await _restrict(bound_to, value, allowed_ops=[_OP])
    token = current_agent_run_id_var.set(run_id)
    try:
        request_id = await _park(asker)
        await _end(restriction, how)
        if path == "agent_wait":
            status, text = await _wait_run(asker, request_id)
    finally:
        current_agent_run_id_var.reset(token)
    if path == "approve_rest":
        response = await _approve_on_route(client, request_id)
        assert response.status_code == 200, response.text
        status, text = response.json()["dispatch_status"], response.text

    if how == "kept":
        assert status == "ok", text
        assert len(_RUNS) == 1
        return
    assert status == "denied", text
    assert PERMISSION_NARROWED in text
    assert _RUNS == []
    # The approval itself stands; it just cannot run the call.
    assert (await _request(request_id)).status == "approved"


@pytest.mark.parametrize("how", ["revoked", "replaced", "kept"])
@pytest.mark.usefixtures("op")
async def test_the_rerun_is_refused_from_a_session_with_no_restriction(
    client: tuple[httpx.AsyncClient, Any], how: str
) -> None:
    """The person runs it again from another sign-in; the request's own record counts."""
    restriction = await _restrict()
    request_id = await _park_and_fail_first_run(client, _in_session(_person("person-1")))
    await _end(restriction, how)

    response = await _rerun(client, request_id, _requester_token(client[1], "person"))

    if how == "kept":
        assert response.status_code == 200, response.text
        assert len(_RUNS) == 2
        return
    assert response.status_code == 403, response.text
    assert PERMISSION_NARROWED in response.text
    assert len(_RUNS) == 1


@pytest.mark.usefixtures("op")
async def test_a_restriction_set_while_the_request_waits_counts_too(
    client: tuple[httpx.AsyncClient, Any],
) -> None:
    request_id = await _park(_in_session(_person("person-1")))
    await _restrict(allowed_ops=["vault.kv.other"])

    response = await _approve_on_route(client, request_id)

    assert response.json()["dispatch_status"] == "denied", response.text
    assert _RUNS == []


@pytest.mark.parametrize("record", ["missing", "broken"])
@pytest.mark.parametrize("restricted_tenant", [_TENANT, _OTHER_TENANT])
@pytest.mark.usefixtures("op")
async def test_a_request_that_does_not_say_what_it_was_asked_under(
    client: tuple[httpx.AsyncClient, Any], restricted_tenant: uuid.UUID, record: str
) -> None:
    """Refused in a tenant that has any restriction; in every other tenant it runs as before."""
    request_id = await _park(_in_session(_person("person-1")))
    async with get_sessionmaker()() as session, session.begin():
        request = await session.get(type(await _request(request_id)), request_id)
        assert request is not None
        effect = dict(request.proposed_effect or {})
        who = {k: v for k, v in effect[REQUESTER_RECORD_KEY].items() if k != NARROWING_KEY}
        if record == "broken":
            who[NARROWING_KEY] = {"keys": [["header", "x"]], "ids": "none"}
        request.proposed_effect = {**effect, REQUESTER_RECORD_KEY: who}
    await _restrict(CLIENT, "a-client-nobody-uses", tenant_id=restricted_tenant)

    response = await _approve_on_route(client, request_id)

    ran = restricted_tenant != _TENANT
    assert response.json()["dispatch_status"] == ("ok" if ran else "denied"), response.text
    assert len(_RUNS) == int(ran)


@pytest.mark.usefixtures("op")
async def test_a_waiting_request_is_not_given_to_a_session_with_another_restriction() -> None:
    target = await _stored_target()
    free = await _call(_person("person-1"), target)
    await _restrict()

    restricted = await _call(_in_session(_person("person-1")), target)

    first, second = (r.extras["approval_request_id"] for r in (free, restricted))
    assert first != second


@pytest.mark.usefixtures("op")
async def test_no_approvals_answer_shows_the_recorded_restrictions() -> None:
    await _grant(_OP, "needs-approval")
    restriction = await _restrict()
    asker = _in_session(_operator())
    request_id = await _park(asker)
    stored = (await _request(request_id)).proposed_effect or {}
    assert stored[AGENT_REQUESTER_RECORD_KEY][NARROWING_KEY]["ids"] == [str(restriction)]

    view = await get_approval_request(request_id, operator=asker)

    shown = json.dumps(view.model_dump(mode="json"))
    assert str(restriction) not in shown
    assert NARROWING_KEY not in shown


# --- Hosted agent runs ---------------------------------------------------------------


@pytest.mark.parametrize("above", ["the run itself", "one run above", "two runs above"])
@pytest.mark.usefixtures("op")
async def test_a_run_cannot_leave_its_restriction_by_starting_another_run(above: str) -> None:
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _store_run(first)
    await _store_run(second, first)
    await _store_run(third, second)
    await _restrict(AGENT_RUN, str(first), allowed_ops=[])
    running = {"the run itself": first, "one run above": second, "two runs above": third}[above]
    target = await _stored_target()

    token = current_agent_run_id_var.set(running)
    try:
        result = await _call(_person("person-1"), target)
    finally:
        current_agent_run_id_var.reset(token)

    _assert_refused(result)


@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.usefixtures("op")
async def test_a_run_whose_parent_is_not_found(restricted: bool) -> None:
    """MEHO cannot tell its restrictions: refused when the tenant restricts any run."""
    run_id = uuid.uuid4()
    await _store_run(run_id, uuid.uuid4())
    if restricted:
        await _restrict(AGENT_RUN, str(uuid.uuid4()))
    target = await _stored_target()

    token = current_agent_run_id_var.set(run_id)
    try:
        result = await _call(_person("person-1"), target)
    finally:
        current_agent_run_id_var.reset(token)

    assert result.status == ("denied" if restricted else "awaiting_approval"), result


# --- Each step of a multi-step operation ---------------------------------------------


async def _call_the_run() -> Any:
    """A person of the restricted session starts the run: a read, then a step that waits."""
    await steprun._store_run()
    target = await levelpack._seed_target()
    person = _in_session(levelpack._person("person-1"))
    await give_known_person(person)
    return await dispatch(
        operator=person,
        connector_id=levelpack._CONNECTOR,
        op_id=steprun._RUN,
        target=target,
        params={},
    )


@pytest.mark.parametrize("declared", [True, False])
async def test_each_step_is_asked_about(monkeypatch: pytest.MonkeyPatch, declared: bool) -> None:
    """The operation is allowed and its last step is not.

    With a declared step list nothing runs at all; without one the steps
    before run, and the refused one does not.
    """
    if declared:
        declare_steps(
            monkeypatch, steprun._RUN, levelpack._CONNECTOR, (steprun._READ, levelpack._STEP)
        )
    await _restrict(tenant_id=levelpack._TENANT, allowed_ops=[steprun._RUN, steprun._READ])

    result = await _call_the_run()

    assert result.status == "denied", result
    assert result.extras["reason_code"] == PERMISSION_NARROWED, result
    assert levelpack._STEP in str(result), result
    assert ([] if declared else [steprun._READ]) == steprun._SENT


@pytest.mark.parametrize("how", ["revoked", "replaced", "kept"])
async def test_an_approved_step_does_not_run_after_the_restriction_ended(how: str) -> None:
    restriction = await _restrict(tenant_id=levelpack._TENANT)
    first = await _call_the_run()
    assert first.status == "awaiting_approval", first
    request_id = uuid.UUID(first.extras["approval_request_id"])
    assert (await levelpack._request(request_id)).op_id == levelpack._STEP
    if how == "replaced":
        await _change(restriction, revoked_at=datetime.now(UTC))
        await _restrict(tenant_id=levelpack._TENANT)
    else:
        await _end(restriction, how)
    await levelpack._approve(request_id)

    result = await resume_dispatch_after_approval(
        operator=levelpack._person(levelpack._REVIEWER),
        request=await levelpack._request(request_id),
        params=None,
    )

    if how == "kept":
        assert result.status == "ok", result
        assert steprun._SENT[-1] == levelpack._STEP
        return
    assert result.status == "denied", result
    assert PERMISSION_NARROWED in str(result), result
    # Nothing of the run is sent again.
    assert steprun._SENT == [steprun._READ]
