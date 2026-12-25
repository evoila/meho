# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The state of the audit export on ``/ready`` and in the health answer.

A collector that is down, slow or refuses MEHO never changes the readiness
verdict, and neither its address, its token nor its answer shows anywhere.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from meho_backplane import main
from meho_backplane.auth.operator import TenantRole
from meho_backplane.health import ProbeResult, clear_probes, register_probe
from meho_backplane.mcp.tools.meho_status import _meho_status_handler
from meho_backplane.otel_export import (
    OtlpTokenError,
    audit_feed,
    export_status,
    otel_export,
)
from meho_backplane.otel_export.exporter import OtlpExporter
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import build_operator
from tests.test_otel_export import _event

_ENDPOINT = "https://collector.test:4318"
_TOKEN = "made-up-collector-token-93b1"
_SCRAPE_TOKEN = "made-up-scrape-token-20af"
_ANSWER = "made-up-collector-text-77c4"
_NOTHING_LOST = {"queue_full": 0, "refused": 0, "invalid": 0, "shutdown": 0}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("METRICS_AUTH_TOKEN", _SCRAPE_TOKEN)
    get_settings.cache_clear()
    clear_probes()
    yield
    clear_probes()
    get_settings.cache_clear()


@pytest.fixture
async def meho() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://meho.test") as client:
        yield client


async def _run_export(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], Any]
) -> OtlpExporter:
    """An exporter that MEHO reads its state from; the test sends by hand."""
    transport = httpx.MockTransport(handler)
    exporter = OtlpExporter(_ENDPOINT, bearer_token=_TOKEN, transport=transport)
    monkeypatch.setattr(audit_feed, "_exporter", exporter)
    return exporter


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"no route to {request.url}, {request.headers['authorization']}")


def _time_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout(f"{request.url} {_TOKEN}")


async def _ready(client: httpx.AsyncClient) -> httpx.Response:
    return await client.get("/ready", headers={"Authorization": f"Bearer {_SCRAPE_TOKEN}"})


# --- the verdict ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("handler", "problem"),
    [
        (_refuse_connection, "ConnectError"),
        (_time_out, "ReadTimeout"),
        (lambda r: httpx.Response(401, text=f"{_ANSWER} {r.headers['authorization']}"), "http_401"),
        (lambda _: httpx.Response(503, text=_ANSWER), "http_503"),
        (lambda _: httpx.Response(302, headers={"Location": "https://other.test"}), "http_302"),
        (lambda _: httpx.Response(200, html=_ANSWER), "not_an_otlp_answer"),
        (lambda _: httpx.Response(200, json=[_ANSWER]), "not_an_otlp_answer"),
        (lambda _: httpx.Response(200, json=None), "not_an_otlp_answer"),
    ],
    ids=["no-route", "timeout", "401", "503", "redirect", "web-page", "wrong-type", "null"],
)
async def test_a_failing_collector_keeps_ready_at_200_and_shows_no_secret(
    monkeypatch: pytest.MonkeyPatch,
    meho: httpx.AsyncClient,
    handler: Callable[[httpx.Request], httpx.Response],
    problem: str,
) -> None:
    register_probe("stub", lambda: ProbeResult(name="stub", ok=True))
    exporter = await _run_export(monkeypatch, handler)
    with capture_logs() as logs:
        exporter.offer(_event())
        await exporter.send_waiting()
        response = await _ready(meho)
        open_response = await meho.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"] == [{"name": "stub", "ok": True, "detail": None}]
    assert body["otel_export"]["state"] == "failing"
    assert body["otel_export"]["problems"]["logs"] == problem
    # A caller without the metrics token gets the same verdict and no state.
    assert open_response.status_code == 200
    assert set(open_response.json()) == {"status", "checks"}
    shown = response.text + open_response.text + json.dumps(logs, default=str) + repr(exporter)
    for hidden in (_TOKEN, _ANSWER, "collector.test"):
        assert hidden not in shown


async def test_a_collector_that_hangs_does_not_hold_ready(
    monkeypatch: pytest.MonkeyPatch, meho: httpx.AsyncClient
) -> None:
    async def hang(_: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("not reached")

    register_probe("stub", lambda: ProbeResult(name="stub", ok=True))
    exporter = await _run_export(monkeypatch, hang)
    exporter.offer(_event())
    sending = asyncio.create_task(exporter.send_waiting())
    await asyncio.sleep(0)
    async with asyncio.timeout(5):
        response = await _ready(meho)
    sending.cancel()
    assert response.status_code == 200
    assert response.json()["otel_export"] == {
        "state": "starting",
        "problems": {},
        "waiting": 1,
        "dropped": _NOTHING_LOST,
    }


async def test_a_working_export_does_not_hide_a_failed_check(
    monkeypatch: pytest.MonkeyPatch, meho: httpx.AsyncClient
) -> None:
    register_probe("db", lambda: ProbeResult(name="db", ok=False))
    exporter = await _run_export(monkeypatch, lambda _: httpx.Response(200, json={}))
    await exporter.send_waiting()
    response = await _ready(meho)
    assert response.status_code == 503
    assert response.json()["otel_export"]["state"] == "ok"


async def test_without_a_collector_the_state_is_off(meho: httpx.AsyncClient) -> None:
    register_probe("stub", lambda: ProbeResult(name="stub", ok=True))
    response = await _ready(meho)
    assert response.status_code == 200
    assert response.json()["otel_export"] == {
        "state": "off",
        "problems": {},
        "waiting": 0,
        "dropped": _NOTHING_LOST,
    }


# --- the state -----------------------------------------------------------------


async def test_the_state_follows_the_last_answer_and_counts_the_losses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status = 503
    exporter = await _run_export(monkeypatch, lambda _: httpx.Response(status, json={}))
    assert export_status().state == "starting"
    exporter.offer(_event())
    await exporter.send_waiting()
    assert (export_status().state, export_status().waiting) == ("failing", 1)
    status = 401
    await exporter.send_waiting()
    # The newest problem shows, and the refused event is counted as lost.
    assert export_status().problems == {"logs": "http_401", "metrics": "http_401"}
    assert export_status().dropped == {**_NOTHING_LOST, "refused": 1}
    status = 200
    exporter._metrics_due = 0.0
    exporter.offer(_event())
    await exporter.send_waiting()
    assert (export_status().state, export_status().problems) == ("ok", {})


async def test_a_dead_sender_is_not_shown_as_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = await _run_export(monkeypatch, lambda _: httpx.Response(200, json={}))
    await exporter.send_waiting()
    assert export_status().state == "ok"
    exporter.start()
    assert exporter._task is not None
    exporter._task.cancel()
    await asyncio.wait({exporter._task})
    assert export_status().state == "failing"
    assert export_status().problems == {"sender": "stopped"}


async def test_two_tenants_see_the_state_but_no_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """``meho_status`` is open to every tenant, and the counts cover all of them."""
    exporter = await _run_export(monkeypatch, _refuse_connection)
    await exporter.send_waiting()
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()

    async def shown_to(tenant: uuid.UUID) -> object:
        operator = build_operator(TenantRole.READ_ONLY).model_copy(update={"tenant_id": tenant})
        answer = await _meho_status_handler(operator, {})
        assert _TOKEN not in json.dumps(answer)
        assert "collector.test" not in json.dumps(answer)
        return answer["otel_export"]

    before = await shown_to(tenant_b)
    exporter.offer(_event(tenant_id=tenant_a))
    exporter.drop("invalid")
    expected = {"state": "failing", "problems": {"metrics": "ConnectError"}}
    assert before == expected
    assert await shown_to(tenant_b) == expected
    assert await shown_to(tenant_a) == expected


# --- the token -----------------------------------------------------------------


async def test_the_token_goes_to_the_collector_only_and_not_after_a_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(307, headers={"Location": "https://other.test/v1/logs"})

    exporter = await _run_export(monkeypatch, redirect)
    exporter.offer(_event())
    await exporter.send_waiting()
    assert {r.url.host for r in seen} == {"collector.test"}
    assert [r.headers["authorization"] for r in seen] == [f"Bearer {_TOKEN}"] * 2
    assert all(_TOKEN.encode() not in r.content for r in seen)


async def test_without_a_token_no_login_is_sent() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    await OtlpExporter(_ENDPOINT, transport=httpx.MockTransport(answer)).send_waiting()
    assert len(seen) == 1
    assert "authorization" not in seen[0].headers


@pytest.mark.parametrize(
    ("endpoint", "token"),
    [
        ("http://collector.test:4318", _TOKEN),
        (_ENDPOINT, f"{_TOKEN} x"),
        (_ENDPOINT, f"{_TOKEN}\nX-Other: 1"),
        (_ENDPOINT, f"{_TOKEN}é"),
    ],
    ids=["plain-http", "space", "line-break", "not-ascii"],
)
async def test_a_token_meho_cannot_send_safely_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, token: str
) -> None:
    async def not_reached() -> None:
        raise AssertionError("the start must stop before this step")

    monkeypatch.setattr(main, "_run_lifespan_startup", not_reached)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    monkeypatch.setenv("OTEL_EXPORT_BEARER_TOKEN", token)
    get_settings.cache_clear()
    with pytest.raises(OtlpTokenError, match="OTEL_EXPORT_BEARER_TOKEN") as caught:
        async with main.lifespan(main.app):
            pass
    assert _TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None


async def test_the_start_gives_the_token_to_the_exporter(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[tuple[str, str]] = []

    def stop_here(endpoint: str, bearer_token: str = "") -> None:
        given.append((endpoint, bearer_token))
        raise RuntimeError("enough")

    monkeypatch.setattr(main, "otel_export", stop_here)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", _ENDPOINT)
    # A Secret made from a file often ends with a line break.
    monkeypatch.setenv("OTEL_EXPORT_BEARER_TOKEN", f"{_TOKEN}\n")
    get_settings.cache_clear()
    assert get_settings().otel_export_bearer_token == SecretStr(_TOKEN)
    with pytest.raises(RuntimeError, match="enough"):
        async with main.lifespan(main.app):
            pass
    assert given == [(_ENDPOINT, _TOKEN)]


async def test_a_token_without_a_collector_is_not_used() -> None:
    async with otel_export("", _TOKEN):
        assert export_status().state == "off"
