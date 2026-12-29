# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A check that a runner cannot run is refused when it is saved, and an operator can read a runner.

* ``PUT /api/v1/checks/assignment/{runner}`` and a Sensor with a
  ``runner_name`` refuse an operation made from an API file;
* a Sensor with a ``runner_name`` refuses a cron schedule;
* ``GET /api/v1/runner-principals/{name}/checks`` and ``.../results`` answer
  for the caller's own tenant only and give every row over their pages.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from meho_backplane.api.v1.checks import router as checks_router
from meho_backplane.api.v1.runner_views import router as runner_views_router
from meho_backplane.api.v1.sensors import router as sensors_router
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.checks.dashboard_file import (
    DashboardImportRefusedError,
    DashboardImportRequest,
    import_dashboard,
)
from meho_backplane.checks.runner_binding import SensorRunnerNeedsIntervalError
from meho_backplane.checks.sensor_edit import SensorUpdate, edit_sensor
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    RunnerAssignmentRow,
    RunnerCheckResult,
    RunnerPrincipal,
    Sensor,
    Tenant,
)
from meho_backplane.mcp.tools import sensors as sensor_tools
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view

from ._oidc_jwt_helpers import make_rsa_keypair, mint_token, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401  (autouse)
    _isolated_jwks_cache,  # noqa: F401  (autouse)
    _settings_env,  # noqa: F401  (autouse)
)
from .cross.test_gateway_assignment_api import (
    _OP_SAFE,
    _RUNNER_A_ID,
    _TARGET_NAME,
    _TENANT,
    _assignment_row_count,
    _register_connector,
    _runner_token,
    _safe_item,
    _seed_descriptor,
    _seed_identities,
    _seed_target,
)
from .test_runner_checks_count import _ASSERTION, _CONNECTOR_ID, _seed_sensor, _sensor

_OP_GENERIC = "GET:/status"
_OTHER_TENANT = uuid.UUID("99999999-9999-9999-9999-999999999999")
_KEY = make_rsa_keypair("kid-A")
_TYPED_ONLY = "a runner can run only typed operations; this operation was made from an API file"
_INTERVAL_ONLY = "a runner check uses an interval in seconds"
_CHECKS = "/api/v1/runner-principals/runner-a/checks"
_RESULTS = "/api/v1/runner-principals/runner-a/results"
_MADE_UP_VALUE = "-".join(("blue", "stone", "river"))


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    for router in (checks_router, sensors_router, runner_views_router):
        app.include_router(router)
    yield TestClient(app)


def _token(role: TenantRole = TenantRole.TENANT_ADMIN, tenant_id: uuid.UUID = _TENANT) -> str:
    return mint_token(_KEY, sub="admin-1", tenant_role=role.value, tenant_id=str(tenant_id))


def _call(client: TestClient, method: str, path: str, token: str | None = None, **kw: Any) -> Any:
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_KEY))
        headers = {"Authorization": f"Bearer {token or _token()}"}
        return client.request(method, path, headers=headers, **kw)


async def _seed_world() -> None:
    await _seed_identities()
    await _seed_target()
    await _seed_descriptor(op_id=_OP_SAFE)
    await _seed_descriptor(op_id=_OP_GENERIC, handler_ref=None)
    _register_connector()


def _sensor_body(**extra: Any) -> dict[str, Any]:
    return {
        "name": "site-check",
        "connector_id": _CONNECTOR_ID,
        "op_id": _OP_SAFE,
        "target": {"name": _TARGET_NAME},
        "assertion": _ASSERTION,
        "cadence_kind": "interval",
        "interval_seconds": 60,
        "runner_name": "runner-a",
        **extra,
    }


_CRON = {"cadence_kind": "cron", "cron_expr": "0 2 * * *", "interval_seconds": None}


async def _sensor_count() -> int:
    async with get_sessionmaker()() as session:
        return len((await session.scalars(select(Sensor.id))).all())


async def _give_cron(sensor_id: uuid.UUID) -> None:
    """Store a cron schedule on a runner check, as an earlier version saved it."""
    async with get_sessionmaker()() as session:
        await session.execute(update(Sensor).where(Sensor.id == sensor_id).values(**_CRON))
        await session.commit()


# ---------------------------------------------------------------------------
# Save: an operation made from an API file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("handler_ref", [None, ""])
async def test_put_refuses_an_operation_made_from_an_api_file(
    client: TestClient, handler_ref: str | None
) -> None:
    await _seed_world()
    await _seed_descriptor(op_id="GET:/other", handler_ref=handler_ref)
    items = [_safe_item(), {**_safe_item(), "check_ref": "chk-2", "op": "GET:/other"}]

    refused = _call(client, "PUT", "/api/v1/checks/assignment/runner-a", json={"items": items})

    assert refused.status_code == 422
    (entry,) = refused.json()["detail"]
    assert entry["type"] == "assignment_op_not_typed"
    assert entry["loc"] == ["body", "items"]
    assert "'chk-2'" in entry["msg"]
    assert _TYPED_ONLY in entry["msg"]
    assert await _assignment_row_count() == 0


async def test_a_refused_put_keeps_the_stored_list(client: TestClient) -> None:
    await _seed_world()
    path = "/api/v1/checks/assignment/runner-a"
    assert _call(client, "PUT", path, json={"items": [_safe_item()]}).status_code == 200

    generic = {**_safe_item(), "op": _OP_GENERIC}
    assert _call(client, "PUT", path, json={"items": [generic]}).status_code == 422

    (item,) = _call(client, "GET", _CHECKS).json()["items"]
    assert item["op_id"] == _OP_SAFE


async def test_create_refuses_an_operation_made_from_an_api_file_only_for_a_runner(
    client: TestClient,
) -> None:
    await _seed_world()

    refused = _call(client, "POST", "/api/v1/sensors", json=_sensor_body(op_id=_OP_GENERIC))

    assert refused.status_code == 422
    (entry,) = refused.json()["detail"]
    assert entry["type"] == "sensor_runner_op_unsupported"
    assert entry["loc"] == ["body", "op_id"]
    assert _TYPED_ONLY in entry["msg"]
    assert await _sensor_count() == 0

    central = _sensor_body(op_id=_OP_GENERIC)
    del central["runner_name"]
    assert _call(client, "POST", "/api/v1/sensors", json=central).status_code == 201


async def test_edit_refuses_an_operation_made_from_an_api_file(client: TestClient) -> None:
    await _seed_world()
    sensor_id = await _seed_sensor()

    refused = _call(client, "PATCH", f"/api/v1/sensors/{sensor_id}", json={"op_id": _OP_GENERIC})

    assert refused.status_code == 422
    assert _TYPED_ONLY in refused.json()["detail"][0]["msg"]
    assert (await _sensor(sensor_id)).op_id == _OP_SAFE


async def test_a_typed_safe_operation_is_saved_on_both_paths(client: TestClient) -> None:
    await _seed_world()

    put = _call(client, "PUT", "/api/v1/checks/assignment/runner-a", json={"items": [_safe_item()]})
    created = _call(client, "POST", "/api/v1/sensors", json=_sensor_body())

    assert put.status_code == 200
    assert created.status_code == 201
    assert created.json()["runner_name"] == "runner-a"


async def test_create_says_which_runner_is_unknown_also_one_of_another_tenant(
    client: TestClient,
) -> None:
    await _seed_world()
    await _seed_other_tenant_runner("runner-elsewhere")

    refused = _call(
        client, "POST", "/api/v1/sensors", json=_sensor_body(runner_name="runner-elsewhere")
    )

    assert refused.status_code == 422
    (entry,) = refused.json()["detail"]
    assert entry["type"] == "sensor_runner_unknown"
    assert entry["msg"] == "no runner named 'runner-elsewhere' in this tenant"


# ---------------------------------------------------------------------------
# Save: a cron schedule
# ---------------------------------------------------------------------------


async def test_create_refuses_a_cron_schedule_only_for_a_runner(client: TestClient) -> None:
    await _seed_world()

    refused = _call(client, "POST", "/api/v1/sensors", json=_sensor_body(**_CRON))

    assert refused.status_code == 422
    (entry,) = refused.json()["detail"]
    assert entry["type"] == "sensor_runner_needs_interval"
    assert entry["msg"] == _INTERVAL_ONLY
    assert await _sensor_count() == 0

    central = _sensor_body(**_CRON)
    del central["runner_name"]
    assert _call(client, "POST", "/api/v1/sensors", json=central).status_code == 201


async def test_mcp_create_refuses_a_cron_schedule_for_a_runner_with_the_reason() -> None:
    await _seed_world()
    admin = Operator(
        sub="op-admin", raw_jwt="dummy", tenant_id=_TENANT, tenant_role=TenantRole.TENANT_ADMIN
    )

    with pytest.raises(Exception) as refused:
        await sensor_tools._create_handler(admin, _sensor_body(**_CRON))

    assert f"sensor_runner_needs_interval: {_INTERVAL_ONLY}" in str(refused.value)
    assert await _sensor_count() == 0


async def test_edit_refuses_a_cron_schedule_for_a_runner(client: TestClient) -> None:
    await _seed_world()
    sensor_id = await _seed_sensor()

    refused = _call(
        client,
        "PATCH",
        f"/api/v1/sensors/{sensor_id}",
        json={"cadence_kind": "cron", "cron_expr": "0 2 * * *"},
    )

    assert refused.status_code == 422
    assert refused.json()["detail"][0]["type"] == "sensor_runner_needs_interval"
    assert (await _sensor(sensor_id)).interval_seconds == 60


async def test_a_stored_cron_check_can_be_renamed_and_moved_to_an_interval() -> None:
    await _seed_world()
    sensor_id = await _seed_sensor()
    await _give_cron(sensor_id)

    async def edit(**fields: Any) -> None:
        await edit_sensor(_TENANT, sensor_id, SensorUpdate(**fields), editor_sub="op-admin")

    await edit(name="renamed")
    with pytest.raises(SensorRunnerNeedsIntervalError):
        await edit(cron_expr="0 3 * * *")
    assert (await _sensor(sensor_id)).cron_expr == "0 2 * * *"
    await edit(cadence_kind="interval", interval_seconds=300)

    row = await _sensor(sensor_id)
    assert (row.name, row.interval_seconds, row.cron_expr) == ("renamed", 300, None)


async def test_a_dashboard_import_refuses_a_cron_schedule_for_a_runner_check() -> None:
    await _seed_world()
    sensor_id = await _seed_sensor(name="site")
    sensor = _sensor_body(name="site", target="site", **_CRON)
    del sensor["runner_name"]
    request = DashboardImportRequest.model_validate(
        {
            "file": {"dashboard": {"name": "site"}, "sensors": [sensor]},
            "target_map": {"site": _TARGET_NAME},
        }
    )

    with pytest.raises(DashboardImportRefusedError) as refused, bound_target_view(WHOLE_TENANT):
        await import_dashboard(_TENANT, "op-admin", request)

    (problem,) = refused.value.problems
    assert problem.kind == "dashboard_import_runner_needs_interval"
    assert problem.loc == ("body", "file", "sensors", "0", "cadence_kind")
    assert (await _sensor(sensor_id)).interval_seconds == 60


# ---------------------------------------------------------------------------
# Read: the checks of a runner
# ---------------------------------------------------------------------------


async def _seed_other_tenant_runner(name: str) -> None:
    async with get_sessionmaker()() as session:
        if await session.get(Tenant, _OTHER_TENANT) is None:
            session.add(Tenant(id=_OTHER_TENANT, slug="t-other", name="Other"))
            await session.flush()
        session.add(
            RunnerPrincipal(
                id=uuid.uuid4(),
                tenant_id=_OTHER_TENANT,
                name=name,
                keycloak_client_id=f"runner:other-{name}",
                keycloak_internal_id=f"kc-other-{name}",
                owner_sub="op-other",
                created_by_sub="op-other",
            )
        )
        await session.commit()


async def _store_list(*refs: str, tenant_id: uuid.UUID = _TENANT) -> None:
    async with get_sessionmaker()() as session:
        session.add(
            RunnerAssignmentRow(
                tenant_id=tenant_id,
                runner_name="runner-a",
                items=[
                    {**_safe_item(), "check_ref": ref, "params": {"password": _MADE_UP_VALUE}}
                    for ref in refs
                ],
            )
        )
        await session.commit()


async def _store_results(
    *refs: str, tenant_id: uuid.UUID = _TENANT, runner: str = "runner-a", same_time: bool = False
) -> None:
    """Store one result for each of *refs*, each a second later than the one before."""
    start = datetime(2026, 12, 1, tzinfo=UTC)
    async with get_sessionmaker()() as session:
        for index, ref in enumerate(refs):
            session.add(
                RunnerCheckResult(
                    tenant_id=tenant_id,
                    runner_name=runner,
                    result_uid=uuid.uuid4().hex,
                    check_ref=ref,
                    op_id=_OP_SAFE,
                    status="ok",
                    result_payload={"token": _MADE_UP_VALUE},
                    received_at=start + timedelta(seconds=0 if same_time else index),
                )
            )
        await session.commit()


def _all_pages(client: TestClient, path: str, limit: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    params: dict[str, Any] = {"limit": limit}
    for _ in range(50):
        page = _call(client, "GET", path, _token(TenantRole.OPERATOR), params=params)
        assert page.status_code == 200, page.text
        body = page.json()
        assert 0 < len(body["items"]) <= limit
        items += body["items"]
        if body["next_cursor"] is None:
            return items
        params["cursor"] = body["next_cursor"]
    raise AssertionError("the pages do not end")


async def test_checks_shows_the_list_items_and_the_sensors_of_the_runner(
    client: TestClient,
) -> None:
    await _seed_world()
    await _store_list("chk-1")
    paused = await _seed_sensor(name="b-paused", status="paused", last_state="unknown")
    active = await _seed_sensor(name="a-active", last_state="critical")
    await _seed_sensor(name="central", runner_name=None)
    await _seed_sensor(name="at-b", runner_name="runner-b")

    answer = _call(client, "GET", _CHECKS, _token(TenantRole.OPERATOR))

    assert answer.status_code == 200
    body = answer.json()
    assert body["next_cursor"] is None
    listed, first, second = body["items"]
    assert listed == {
        "source": "list",
        "check_ref": "chk-1",
        "name": None,
        "target_name": _TARGET_NAME,
        "op_id": _OP_SAFE,
        "status": "active",
        "interval_seconds": None,
        "cron_expr": None,
        "last_state": None,
        "last_evaluated_at": None,
    }
    assert (first["source"], first["name"], first["check_ref"]) == (
        "sensor",
        "a-active",
        str(active),
    )
    assert (first["interval_seconds"], first["last_state"]) == (60, "critical")
    assert datetime.fromisoformat(first["last_evaluated_at"]).utcoffset() == timedelta(0)
    assert (second["check_ref"], second["status"]) == (str(paused), "paused")
    assert _MADE_UP_VALUE not in answer.text


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 5, 6])
async def test_the_pages_of_the_checks_hold_every_check_once(
    client: TestClient, limit: int
) -> None:
    await _seed_world()
    await _store_list("chk-1", "chk-2", "chk-3")
    for name in ("s-1", "s-2"):
        await _seed_sensor(name=name)

    items = _all_pages(client, _CHECKS, limit)

    assert [item["name"] or item["check_ref"] for item in items] == [
        "chk-1",
        "chk-2",
        "chk-3",
        "s-1",
        "s-2",
    ]


async def test_the_pages_go_on_after_a_sensor_with_a_very_long_name(client: TestClient) -> None:
    """128 characters outside the basic Unicode plane still give a cursor MEHO takes back."""
    await _seed_world()
    names = ["\U0001f600" * 128, "\U0001f601" * 128, "\U0001f602" * 128]
    for name in names:
        await _seed_sensor(name=name)

    items = _all_pages(client, _CHECKS, 1)

    assert [item["name"] for item in items] == names


async def test_a_runner_with_nothing_has_empty_pages(client: TestClient) -> None:
    await _seed_world()
    for path in (_CHECKS, _RESULTS):
        answer = _call(client, "GET", path)
        assert (answer.status_code, answer.json()) == (200, {"items": [], "next_cursor": None})


# ---------------------------------------------------------------------------
# Read: the results of a runner
# ---------------------------------------------------------------------------


async def test_results_are_newest_first_and_hold_no_answer_of_the_target(
    client: TestClient,
) -> None:
    await _seed_world()
    sensor_id = await _seed_sensor(name="disk")
    await _store_results("chk-1", str(sensor_id))
    async with get_sessionmaker()() as session:
        session.add(
            RunnerCheckResult(
                tenant_id=_TENANT,
                runner_name="runner-a",
                result_uid="last",
                check_ref="chk-1",
                op_id=_OP_SAFE,
                status="error",
                error="ConnectError",
                received_at=datetime(2026, 12, 2, tzinfo=UTC),
            )
        )
        await session.commit()

    answer = _call(client, "GET", _RESULTS, _token(TenantRole.OPERATOR))

    assert answer.status_code == 200
    newest, middle, oldest = answer.json()["items"]
    assert newest == {
        "result_uid": "last",
        "check_ref": "chk-1",
        "sensor_name": None,
        "op_id": _OP_SAFE,
        "status": "error",
        "error": "ConnectError",
        "received_at": "2026-12-02T00:00:00Z",
    }
    assert (middle["check_ref"], middle["sensor_name"]) == (str(sensor_id), "disk")
    assert oldest["check_ref"] == "chk-1"
    assert _MADE_UP_VALUE not in answer.text


@pytest.mark.parametrize("same_time", [False, True])
async def test_the_pages_of_the_results_hold_every_result_once(
    client: TestClient, same_time: bool
) -> None:
    await _seed_world()
    refs = [f"chk-{n}" for n in range(7)]
    await _store_results(*refs, same_time=same_time)

    items = _all_pages(client, _RESULTS, 3)

    got = [item["check_ref"] for item in items]
    assert sorted(got) == refs
    if not same_time:
        assert got == refs[::-1]


async def test_results_of_one_check(client: TestClient) -> None:
    await _seed_world()
    await _store_results("chk-1", "chk-2", "chk-1")

    def refs(check_ref: str) -> list[str]:
        answer = _call(client, "GET", _RESULTS, params={"check_ref": check_ref})
        assert answer.status_code == 200
        return [item["check_ref"] for item in answer.json()["items"]]

    assert refs("chk-1") == ["chk-1", "chk-1"]
    assert refs("no-such-check") == []
    assert refs("chk-1\x00") == []


# ---------------------------------------------------------------------------
# Read: who may, and what is refused
# ---------------------------------------------------------------------------


async def test_another_tenant_sees_only_its_own_runner_of_the_same_name(
    client: TestClient,
) -> None:
    await _seed_world()
    await _store_list("mine")
    mine = await _seed_sensor(name="disk")
    await _store_results("mine", str(mine))
    other = _token(TenantRole.OPERATOR, _OTHER_TENANT)

    # The other tenant has no runner of that name: the same 404 as an unknown name.
    for path in (_CHECKS, _RESULTS):
        answer = _call(client, "GET", path, other)
        assert (answer.status_code, answer.json()) == (
            404,
            {"detail": "runner_principal_not_found"},
        )

    # It has one of the same name, and a result that names our Sensor's id.
    await _seed_other_tenant_runner("runner-a")
    await _store_list("theirs", tenant_id=_OTHER_TENANT)
    await _store_results("theirs", str(mine), tenant_id=_OTHER_TENANT)

    checks = _call(client, "GET", _CHECKS, other).json()["items"]
    results = _call(client, "GET", _RESULTS, other).json()["items"]
    assert [item["check_ref"] for item in checks] == ["theirs"]
    assert [item["check_ref"] for item in results] == [str(mine), "theirs"]
    assert [item["sensor_name"] for item in results] == [None, None]

    ours = _call(client, "GET", _CHECKS).json()["items"]
    assert [item["check_ref"] for item in ours] == ["mine", str(mine)]
    assert len(_call(client, "GET", _RESULTS).json()["items"]) == 2


async def test_a_cursor_of_another_tenant_gives_only_own_rows(client: TestClient) -> None:
    await _seed_world()
    await _store_results("mine-1", "mine-2")
    await _seed_other_tenant_runner("runner-a")
    await _store_results("theirs", tenant_id=_OTHER_TENANT)
    cursor = _call(client, "GET", _RESULTS, params={"limit": 1}).json()["next_cursor"]

    other = _token(TenantRole.OPERATOR, _OTHER_TENANT)
    page = _call(client, "GET", _RESULTS, other, params={"cursor": cursor}).json()

    assert {item["check_ref"] for item in page["items"]} <= {"theirs"}


@pytest.mark.parametrize("path", [_CHECKS, _RESULTS])
async def test_a_read_only_login_and_a_runner_login_are_refused(
    client: TestClient, path: str
) -> None:
    await _seed_world()
    read_only = _call(client, "GET", path, _token(TenantRole.READ_ONLY))
    runner = _call(client, "GET", path, _runner_token(_KEY, runner_id=_RUNNER_A_ID))
    assert (read_only.status_code, runner.status_code) == (403, 403)
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("name", ["no-such-runner", "runner-a%00"])
async def test_an_unknown_runner_is_not_found(client: TestClient, name: str) -> None:
    await _seed_world()
    for view in ("checks", "results"):
        answer = _call(client, "GET", f"/api/v1/runner-principals/{name}/{view}")
        assert answer.status_code == 404


async def test_a_revoked_runner_can_still_be_read(client: TestClient) -> None:
    await _seed_world()
    await _store_results("chk-1")
    async with get_sessionmaker()() as session:
        await session.execute(update(RunnerPrincipal).values(revoked=True))
        await session.commit()

    assert len(_call(client, "GET", _RESULTS).json()["items"]) == 1


def _cursor(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "not base64!",
        "ü",
        base64.urlsafe_b64encode(b"\xff\xfe").decode(),
        _cursor(None),
        _cursor({"list": 1}),
        _cursor([]),
        _cursor(["list", -1]),
        _cursor(["list", "1"]),
        _cursor(["list", True]),
        _cursor(["list", False]),
        _cursor(["sensor", None]),
        _cursor(["sensor", "a\x00"]),
        _cursor(["sensor", "\ud800"]),
        _cursor(["result", "yesterday", str(_TENANT)]),
        _cursor(["result", "2026-12-01T00:00:00", str(_TENANT)]),
        _cursor(["result", "2026-12-01T00:00:00+00:00", "x"]),
        _cursor(["result", "0001-01-01T00:00:00+14:00", str(_TENANT)]),
    ],
)
async def test_a_broken_cursor_is_refused(client: TestClient, cursor: str) -> None:
    await _seed_world()
    for path in (_CHECKS, _RESULTS):
        answer = _call(client, "GET", path, params={"cursor": cursor})
        assert answer.status_code == 422, (path, answer.text)
        assert answer.json()["detail"][0]["type"] == "runner_view_invalid_cursor"


@pytest.mark.parametrize("path", [_CHECKS, _RESULTS])
@pytest.mark.parametrize("limit", ["0", "501", "x"])
async def test_a_page_size_out_of_range_is_refused(
    client: TestClient, path: str, limit: str
) -> None:
    await _seed_world()
    assert _call(client, "GET", path, params={"limit": limit}).status_code == 422
