# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A shadow run of the policy evaluator keeps its result (#7567).

With ``POLICY_ENGINE_SHADOW`` on:

* a difference is one stored row with the time, the operation, the kind of
  caller, both answers and the tenant, and the counts go up;
* an agreement stores no row, and the count of compared answers goes up;
* a failed compare is counted, and the call's answer stays;
* a failed write is counted, and the call's answer stays;
* a stored difference holds no parameter value;
* an approval difference is stored too.

With the switch off nothing is stored and nothing is counted.
The tests here request ``real_compare_write``: the shared test setup drops
the write that starts in the background, and these tests check that write.
``GET /api/v1/audit/policy-shadow`` answers the counts and the differences
of a time range; a machine login reads only its own, as in the audit log.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.api.v1.audit_policy_shadow import router as policy_shadow_router
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import PermissionVerdict
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations.approval_rights import approve_right
from meho_backplane.policy import shadow, shadow_results
from meho_backplane.policy.evaluate import Decision, RuleRef, Verdict
from meho_backplane.policy.shadow_models import PolicyShadowCount, PolicyShadowDifference
from meho_backplane.policy.shadow_results import Difference, record
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from ._time_limits import wallclock_limit
from .test_policy_shadow import _TENANT, _descriptor, _gate, _operator, _request

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("real_compare_write")]

_KEY = make_rsa_keypair("kid-policy-shadow")
_MADE_UP_VALUE = "made-up-value-7567-do-not-store"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("SERVICE_GRANT_DELETE_SHAPED_PATTERNS", raising=False)
    monkeypatch.setenv("POLICY_ENGINE_SHADOW", "true")
    get_settings.cache_clear()
    clear_jwks_cache()
    yield
    clear_jwks_cache()
    get_settings.cache_clear()


def _forced(verdict: Verdict) -> Any:
    def fake(*_args: Any, **_kwargs: Any) -> Decision:
        return Decision(verdict=verdict, rule=RuleRef(source="default", rule_id="forced", text="x"))

    return fake


def _value(counter: Any, kind: str = "call") -> float:
    return float(counter.labels(kind=kind)._value.get())


def _metrics(kind: str = "call") -> dict[str, float]:
    return {
        "compared": _value(shadow.POLICY_SHADOW_COMPARED_TOTAL, kind),
        "differed": _value(shadow.POLICY_SHADOW_MISMATCH_TOTAL, kind),
        "failed": _value(shadow.POLICY_SHADOW_FAILED_TOTAL, kind),
        "store_failed": _value(shadow_results.POLICY_SHADOW_STORE_FAILED_TOTAL, kind),
    }


def _grew(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {name: after[name] - before[name] for name in before}


async def _differences() -> list[PolicyShadowDifference]:
    async with get_sessionmaker()() as session:
        return list((await session.scalars(select(PolicyShadowDifference))).all())


async def _counts() -> list[PolicyShadowCount]:
    async with get_sessionmaker()() as session:
        return list((await session.scalars(select(PolicyShadowCount))).all())


async def _pending_writes() -> None:
    await asyncio.gather(*shadow_results._PENDING)


async def test_a_difference_is_stored_with_its_fields_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shadow, "evaluate", _forced(Verdict.DENY))
    before = _metrics()
    started = datetime.now(UTC)

    verdict = await _gate("agent", _operator("agent"), _descriptor("safe"))

    assert verdict is PermissionVerdict.AUTO_EXECUTE
    assert _grew(before, _metrics()) == {
        "compared": 1,
        "differed": 1,
        "failed": 0,
        "store_failed": 0,
    }
    (row,) = await _differences()
    assert row.tenant_id == _TENANT
    assert row.kind == "call"
    assert row.caller_kind == "agent"
    assert row.caller_sub == "agent:none"
    assert row.op_id == _descriptor("safe").op_id
    assert row.connector_id == "vmware-rest-9.0"
    assert row.today_answer == "run"
    assert row.shadow_answer == "deny"
    assert row.shadow_rule == "default:forced"
    assert row.occurred_at.replace(tzinfo=UTC) >= started - timedelta(seconds=1)
    (count,) = await _counts()
    assert (count.kind, count.compared, count.differed, count.failed) == ("call", 1, 1, 0)


async def test_an_agreement_stores_no_row_and_counts_the_compare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shadow, "evaluate", _forced(Verdict.RUN))
    before = _metrics()

    verdict = await _gate("person", _operator("person"), _descriptor("safe"))

    assert verdict is PermissionVerdict.AUTO_EXECUTE
    assert _grew(before, _metrics())["compared"] == 1
    assert _grew(before, _metrics())["differed"] == 0
    assert await _differences() == []
    (count,) = await _counts()
    assert (count.compared, count.differed, count.failed) == (1, 0, 0)


async def test_a_failed_compare_is_counted_and_keeps_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Decision:
        raise RuntimeError("evaluator broke")

    monkeypatch.setattr(shadow, "evaluate", broken)
    before = _metrics()

    verdict = await _gate("person", _operator("person"), _descriptor("dangerous"))

    assert verdict is PermissionVerdict.NEEDS_APPROVAL
    assert _grew(before, _metrics()) == {
        "compared": 0,
        "differed": 0,
        "failed": 1,
        "store_failed": 0,
    }
    assert await _differences() == []
    (count,) = await _counts()
    assert (count.compared, count.differed, count.failed) == (0, 0, 1)


async def test_a_failed_write_is_counted_and_keeps_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_database() -> Any:
        raise RuntimeError("database is gone")

    monkeypatch.setattr(shadow, "evaluate", _forced(Verdict.DENY))
    monkeypatch.setattr(shadow_results, "get_sessionmaker", no_database)
    before = _metrics()

    verdict = await _gate("person", _operator("person"), _descriptor("safe"))

    assert verdict is PermissionVerdict.AUTO_EXECUTE
    assert _grew(before, _metrics()) == {
        "compared": 1,
        "differed": 1,
        "failed": 0,
        "store_failed": 1,
    }


async def test_switch_off_stores_and_counts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLICY_ENGINE_SHADOW", "false")
    get_settings.cache_clear()
    monkeypatch.setattr(shadow, "evaluate", _forced(Verdict.DENY))
    before = _metrics()
    before_approval = _metrics("approval")

    verdict = await _gate("person", _operator("person"), _descriptor("safe"))
    right = approve_right(_operator("person"), _request(requester="other", level="caution"))
    await _pending_writes()

    assert verdict is PermissionVerdict.AUTO_EXECUTE
    assert right.may_approve is True
    assert _grew(before, _metrics()) == dict.fromkeys(before, 0)
    assert _grew(before_approval, _metrics("approval")) == dict.fromkeys(before_approval, 0)
    assert await _differences() == []
    assert await _counts() == []


async def test_a_stored_difference_holds_no_parameter_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meho_backplane.operations._validate import policy_gate

    monkeypatch.setattr(shadow, "evaluate", _forced(Verdict.DENY))

    await policy_gate(
        operator=_operator("person"),
        descriptor=_descriptor("safe"),
        target=None,
        connector_id="vmware-rest-9.0",
        params={"password": _MADE_UP_VALUE, "name": _MADE_UP_VALUE},
    )

    rows = await _differences()
    assert len(rows) == 1
    for column in PolicyShadowDifference.__table__.columns:
        assert _MADE_UP_VALUE not in str(getattr(rows[0], column.key)), column.key


async def test_an_approval_difference_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        shadow,
        "may_approve",
        lambda *_a, **_k: (False, RuleRef(source="default", rule_id="forced", text="x")),
    )
    before = _metrics("approval")

    right = approve_right(_operator("person"), _request(requester="other", level="caution"))
    await _pending_writes()

    assert right.may_approve is True
    assert _grew(before, _metrics("approval")) == {
        "compared": 1,
        "differed": 1,
        "failed": 0,
        "store_failed": 0,
    }
    (row,) = await _differences()
    assert (row.kind, row.today_answer, row.shadow_answer) == (
        "approval",
        "may_approve",
        "may_not_approve",
    )
    assert row.caller_kind == "user"
    (count,) = await _counts()
    assert (count.kind, count.compared, count.differed) == ("approval", 1, 1)


async def test_an_approval_outside_an_event_loop_counts_a_failed_write() -> None:
    before = _metrics("approval")

    def outside() -> None:
        approve_right(_operator("person"), _request(requester="other", level="caution"))

    await asyncio.to_thread(outside)

    assert _grew(before, _metrics("approval"))["compared"] == 1
    assert _grew(before, _metrics("approval"))["store_failed"] == 1


# ---------------------------------------------------------------------------
# The read path
# ---------------------------------------------------------------------------

_PERSON_SUB = "shadow-person"
_SERVICE_SUB = "shadow-service"


_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007567")


def _login(sub: str, kind: PrincipalKind, tenant_id: uuid.UUID = _TENANT) -> Operator:
    return Operator(
        sub=sub,
        raw_jwt="<jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=kind,
    )


def _difference(op_id: str) -> Difference:
    return Difference(
        op_id=op_id,
        connector_id="vmware-rest-9.0",
        today_answer="wait",
        shadow_answer="run",
        shadow_rule="default:person.caution",
    )


@pytest.fixture
async def stored() -> None:
    person = _login(_PERSON_SUB, PrincipalKind.USER)
    service = _login(_SERVICE_SUB, PrincipalKind.SERVICE)
    await record(person, kind="call", outcome="same")
    await record(person, kind="call", outcome="differed", difference=_difference("person.op"))
    await record(person, kind="approval", outcome="failed")
    await record(service, kind="call", outcome="same")
    await record(service, kind="call", outcome="differed", difference=_difference("service.op"))
    other = _login(_PERSON_SUB, PrincipalKind.USER, _OTHER_TENANT)
    await record(other, kind="call", outcome="differed", difference=_difference("other.op"))


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(policy_shadow_router)
    yield TestClient(app)


def _get(client: TestClient, *, sub: str, query: str = "", **claims: Any) -> Any:
    token = mint_token(_KEY, sub=sub, tenant_role="operator", tenant_id=str(_TENANT), **claims)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        return client.get(
            f"/api/v1/audit/policy-shadow{query}",
            headers={"Authorization": f"Bearer {token}"},
        )


async def test_a_person_reads_the_counts_and_every_difference_of_the_tenant(
    client: TestClient, stored: None
) -> None:
    resp = _get(client, sub=_PERSON_SUB)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["calls"] == {"compared": 4, "differed": 2, "failed": 0}
    assert body["approvals"] == {"compared": 0, "differed": 0, "failed": 1}
    assert {row["op_id"] for row in body["differences"]} == {"person.op", "service.op"}
    row = next(r for r in body["differences"] if r["op_id"] == "person.op")
    assert row["caller_kind"] == "user"
    assert (row["today_answer"], row["shadow_answer"]) == ("wait", "run")
    assert "caller_sub" not in row


async def test_a_service_login_reads_only_its_own(client: TestClient, stored: None) -> None:
    resp = _get(client, sub=_SERVICE_SUB, principal_kind="service")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["calls"] == {"compared": 2, "differed": 1, "failed": 0}
    assert body["approvals"] == {"compared": 0, "differed": 0, "failed": 0}
    assert [row["op_id"] for row in body["differences"]] == ["service.op"]


async def test_a_range_before_the_run_is_empty_and_in_whole_hours(
    client: TestClient, stored: None
) -> None:
    resp = _get(client, sub=_PERSON_SUB, query="?since=30d&until=10d")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["calls"] == {"compared": 0, "differed": 0, "failed": 0}
    assert body["differences"] == []
    since = datetime.fromisoformat(body["since"])
    assert (since.minute, since.second, since.microsecond) == (0, 0, 0)


async def test_a_bad_range_is_400(client: TestClient, stored: None) -> None:
    assert _get(client, sub=_PERSON_SUB, query="?since=soon").status_code == 400
    assert _get(client, sub=_PERSON_SUB, query="?since=1d&until=2d").status_code == 400


async def test_the_limit_caps_the_list_but_not_the_counts(client: TestClient, stored: None) -> None:
    body = _get(client, sub=_PERSON_SUB, query="?limit=1").json()

    assert len(body["differences"]) == 1
    assert body["calls"]["differed"] == 2


async def test_a_slow_write_is_cut_off_and_keeps_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow_write(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(shadow, "evaluate", _forced(Verdict.DENY))
    monkeypatch.setattr(shadow_results, "_add_count", slow_write)
    before = _metrics()

    started = time.monotonic()
    verdict = await _gate("person", _operator("person"), _descriptor("safe"))
    took = time.monotonic() - started

    assert verdict is PermissionVerdict.AUTO_EXECUTE
    assert took < wallclock_limit(shadow_results.WRITE_LIMIT_SECONDS + 0.5)
    assert _grew(before, _metrics())["store_failed"] == 1
    assert await _differences() == []


async def test_an_approval_write_waits_until_the_session_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        shadow,
        "may_approve",
        lambda *_a, **_k: (False, RuleRef(source="default", rule_id="forced", text="x")),
    )
    request = _request(requester="other", level="caution")
    async with get_sessionmaker()() as session:
        await session.execute(select(PolicyShadowCount))
        shadow.shadow_approval(_operator("person"), request, today=True, after=session)
        await session.commit()
        assert set() == shadow_results._PENDING
        await session.execute(select(PolicyShadowCount))
        await session.rollback()
        assert set() == shadow_results._PENDING
        assert await _differences() == []

    (row,) = await _differences()
    assert row.kind == "approval"


_RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


async def test_every_time_in_the_answer_carries_its_utc_offset(
    client: TestClient, stored: None
) -> None:
    body = _get(client, sub=_PERSON_SUB).json()

    times = [body["since"], body["until"], *(row["occurred_at"] for row in body["differences"])]
    assert len(times) == 4
    for value in times:
        assert _RFC3339.match(value), value
        assert datetime.fromisoformat(value).utcoffset() is not None


async def test_the_next_page_holds_the_rest_of_the_differences(client: TestClient) -> None:
    person = _login(_PERSON_SUB, PrincipalKind.USER)
    for name in ("first.op", "second.op", "third.op"):
        await record(person, kind="call", outcome="differed", difference=_difference(name))

    first = _get(client, sub=_PERSON_SUB, query="?limit=2").json()
    assert len(first["differences"]) == 2
    assert first["next_cursor"]
    cursor = quote(first["next_cursor"])
    second = _get(client, sub=_PERSON_SUB, query=f"?limit=2&cursor={cursor}").json()

    assert len(second["differences"]) == 1
    assert second["next_cursor"] is None
    assert second["calls"]["differed"] == 3
    read = [row["op_id"] for row in first["differences"] + second["differences"]]
    assert sorted(read) == ["first.op", "second.op", "third.op"]


async def test_a_bad_cursor_is_400(client: TestClient) -> None:
    assert _get(client, sub=_PERSON_SUB, query="?cursor=not-a-cursor").status_code == 400


async def test_the_clean_up_tick_removes_rows_older_than_30_days() -> None:
    from meho_backplane.flight_recorder.reaper import _run_one_reap_tick

    now = datetime.now(UTC)
    old = now - timedelta(days=shadow_results.KEEP_DAYS + 1)
    async with get_sessionmaker()() as session:
        for moment, op_id in ((old, "old.op"), (now, "new.op")):
            session.add(
                PolicyShadowDifference(
                    tenant_id=_TENANT,
                    occurred_at=moment,
                    kind="call",
                    caller_sub=_PERSON_SUB,
                    caller_kind="user",
                    connector_id=None,
                    op_id=op_id,
                    today_answer="wait",
                    shadow_answer="run",
                    shadow_rule="default:x",
                )
            )
            session.add(
                PolicyShadowCount(
                    tenant_id=_TENANT,
                    hour=shadow_results.hour_of(moment),
                    kind="call",
                    caller_sub=_PERSON_SUB,
                    compared=1,
                    differed=1,
                    failed=0,
                )
            )
        await session.commit()

    await _run_one_reap_tick()

    assert [row.op_id for row in await _differences()] == ["new.op"]
    (count,) = await _counts()
    assert count.hour.replace(tzinfo=UTC) == shadow_results.hour_of(now)
