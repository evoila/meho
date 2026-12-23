# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A connector package asks MEHO's client to follow no redirect.

The made-up package class imports MEHO only through the connector kit. A
made-up device answers a read with a redirect to the same address without
the query. Inside ``kit.follow_no_redirect()``, or with a per-call
``follow_redirects=False``, the device gets exactly one request and the
package gets the redirect answer. Without either, MEHO follows the redirect
on the same address as before. A per-call ``follow_redirects=True`` changes
nothing.

Names and addresses are made up; every answer comes from ``respx``, and the
tests count the requests the device received.
"""

from __future__ import annotations

import asyncio
import types
from typing import Any
from uuid import UUID

import httpx
import meho_connector_kit as kit
import pytest
import respx
from scripts.write_connector_kit_names import build_names, compare

from meho_backplane.auth.operator import TenantRole

_BASE = "https://kitdevice.example.test"
_READ = "/api/thing"
#: The query that keeps the secret fields out of the device's answer.
_FIELDS = {"fields": "name,state"}

_TENANT_A = "00000000-0000-0000-0000-00000000a001"
_TENANT_B = "00000000-0000-0000-0000-00000000b002"


def _operator() -> kit.Operator:
    return kit.Operator(
        sub="op-kit-no-redirect",
        name=None,
        email=None,
        raw_jwt="made-up.jwt",
        tenant_id=UUID(_TENANT_A),
        tenant_role=TenantRole.OPERATOR,
    )


def _target(
    tenant_id: str = _TENANT_A, row_id: str = "44444444-4444-4444-4444-444444444444"
) -> Any:
    return types.SimpleNamespace(
        name="kitdevice",
        host="kitdevice.example.test",
        port=443,
        id=row_id,
        tenant_id=tenant_id,
        auth_model="impersonation",
        verify_tls=True,
        tls_ca_pin=None,
        tls_server_name=None,
        extras={},
        secret_ref=None,
    )


class _KitPackageConnector(kit.HttpConnector):
    """A connector of a package that reads with a field list."""

    product = "kit-no-redirect-test"

    async def auth_headers(self, target: Any, operator: kit.Operator) -> dict[str, str]:
        return {}

    async def fingerprint(self, target: Any, operator: Any = None) -> kit.FingerprintResult:
        raise NotImplementedError

    async def probe(self, target: Any) -> kit.ProbeResult:
        raise NotImplementedError

    async def client(self, target: Any) -> httpx.AsyncClient:
        return await self._http_client(target)


def _device(mock: respx.MockRouter, status: int = 302) -> tuple[respx.Route, respx.Route]:
    """A device that redirects the read with the field list to the read without it."""
    with_fields = mock.get(_READ, params=_FIELDS).respond(
        status, headers={"Location": _READ}, text="redirect body"
    )
    without_fields = mock.get(_READ).respond(200, json={"name": "x", "secret": "all fields"})
    return with_fields, without_fields


def test_the_kit_exports_follow_no_redirect() -> None:
    assert "follow_no_redirect" in kit.__all__


def test_the_new_name_raises_only_the_second_kit_number() -> None:
    names = build_names()
    older = {name: entry for name, entry in names.items() if name != "follow_no_redirect"}
    changes = compare(older, names)
    assert changes.added == ["follow_no_redirect"]
    assert changes.level == "second"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_read_inside_the_kit_block_sends_one_request(status: int) -> None:
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        with_fields, without_fields = _device(mock, status)
        client = await conn.client(_target())
        with kit.follow_no_redirect():
            answer = await client.get(_READ, params=_FIELDS)
    await conn.aclose()
    assert answer.status_code == status
    assert answer.headers["Location"] == _READ
    assert answer.content == b""
    assert with_fields.call_count == 1
    assert without_fields.call_count == 0


@pytest.mark.asyncio
async def test_get_json_inside_the_kit_block_ends_on_the_redirect() -> None:
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        with_fields, without_fields = _device(mock)
        with kit.follow_no_redirect(), pytest.raises(httpx.HTTPStatusError) as error:
            await conn._get_json(_target(), _READ, operator=_operator(), params=_FIELDS)
    await conn.aclose()
    assert error.value.response.status_code == 302
    assert with_fields.call_count == 1
    assert without_fields.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [False, None, 0, ""])
async def test_a_per_call_false_gives_the_same_result(value: Any) -> None:
    """``follow_redirects=False``, and any other false value, follows no redirect."""
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        with_fields, without_fields = _device(mock)
        client = await conn.client(_target())
        answer = await client.get(_READ, params=_FIELDS, follow_redirects=value)
    await conn.aclose()
    assert answer.status_code == 302
    assert answer.content == b""
    assert with_fields.call_count == 1
    assert without_fields.call_count == 0


@pytest.mark.asyncio
async def test_without_the_setting_a_same_origin_redirect_is_followed() -> None:
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        with_fields, without_fields = _device(mock)
        client = await conn.client(_target())
        answer = await client.get(_READ, params=_FIELDS)
    await conn.aclose()
    assert answer.status_code == 200
    assert with_fields.call_count == 1
    assert without_fields.call_count == 1


@pytest.mark.asyncio
async def test_a_per_call_true_does_not_undo_the_block() -> None:
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        with_fields, without_fields = _device(mock)
        client = await conn.client(_target())
        with kit.follow_no_redirect():
            answer = await client.get(_READ, params=_FIELDS, follow_redirects=True)
    await conn.aclose()
    assert answer.status_code == 302
    assert with_fields.call_count == 1
    assert without_fields.call_count == 0


@pytest.mark.asyncio
async def test_a_per_call_false_holds_only_for_its_own_call() -> None:
    """The next call on the same client follows a same-origin redirect again."""
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        with_fields, without_fields = _device(mock)
        client = await conn.client(_target())
        first = await client.get(_READ, params=_FIELDS, follow_redirects=False)
        second = await client.get(_READ, params=_FIELDS)
    await conn.aclose()
    assert (first.status_code, second.status_code) == (302, 200)
    assert with_fields.call_count == 2
    assert without_fields.call_count == 1


@pytest.mark.asyncio
async def test_the_block_of_one_tenant_does_not_reach_a_second_tenant() -> None:
    """Two tenants have a target with the same name; only the read in the block stops."""
    conn = _KitPackageConnector()
    target_a = _target(_TENANT_A)
    target_b = _target(_TENANT_B, row_id="55555555-5555-5555-5555-555555555555")
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        _device(mock)
        client_a = await conn.client(target_a)
        client_b = await conn.client(target_b)

        async def read_a() -> httpx.Response:
            with kit.follow_no_redirect():
                return await client_a.get(_READ, params=_FIELDS)

        answer_a, answer_b = await asyncio.gather(read_a(), client_b.get(_READ, params=_FIELDS))
    await conn.aclose()
    assert client_a is not client_b
    assert answer_a.status_code == 302
    assert answer_b.status_code == 200
