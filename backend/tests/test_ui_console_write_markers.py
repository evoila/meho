# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A console write checks every tenant marker, the known browser origin headers, and logs no path."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
import structlog.testing

from meho_backplane.auth.principal_block import reset_block_cache
from meho_backplane.ui.auth.tenant import save_session_tenant
from tests.test_ui_agent_grants import _TENANT_A, _TENANT_B, _bff_env
from tests.test_ui_principal_blocks import _PAGE, _block_form, _block_rows, _client, _tenants

_MADE_UP_ID = "made-up-id-7f3c9e1a"
_IN_BOTH = {"meho_tenants": [f"{_TENANT_A}:tenant-a:Admins", f"{_TENANT_B}:tenant-b:Admins"]}


@pytest.fixture(autouse=True)
def _console_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from _bff_env.__wrapped__(monkeypatch)
    reset_block_cache()


@pytest.mark.parametrize(
    ("form_tenant", "header_tenant", "query_tenant"),
    [
        (_TENANT_A, _TENANT_B, None),
        (_TENANT_B, _TENANT_A, None),
        (None, _TENANT_B, _TENANT_A),
        (_TENANT_B, None, _TENANT_A),
    ],
)
def test_a_write_whose_tenant_markers_disagree_is_refused_in_both_tenants(
    form_tenant: object, header_tenant: object, query_tenant: object
) -> None:
    _tenants()
    client, mock, csrf = _client(extra_claims=_IN_BOTH)
    extra = {} if form_tenant is None else {"meho_tenant": str(form_tenant)}
    headers = {} if header_tenant is None else {"Meho-Tenant": str(header_tenant)}
    url = _PAGE if query_tenant is None else f"{_PAGE}?meho_tenant={query_tenant}"
    try:
        in_a = client.post(url, data=_block_form(csrf, **extra), headers=headers)
        asyncio.run(
            save_session_tenant(
                client.session_id, tenant_id=_TENANT_B, tenant_chosen=True, can_switch=True
            )
        )
        in_b = client.post(url, data=_block_form(csrf, **extra), headers=headers)
    finally:
        mock.stop()
    for response in (in_a, in_b):
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "The tenant changed. Reload the page."
    assert _block_rows() == []


def test_a_write_whose_tenant_markers_all_name_the_session_tenant_runs() -> None:
    _tenants()
    client, mock, csrf = _client()
    tenant = str(_TENANT_A)
    try:
        response = client.post(
            f"{_PAGE}?meho_tenant={tenant}",
            data=_block_form(csrf, meho_tenant=tenant),
            headers={"Meho-Tenant": tenant},
        )
    finally:
        mock.stop()
    assert response.status_code == 303, response.text
    assert _block_rows() == [("person-to-block", tenant, "r")]


def test_a_plain_form_with_the_tenant_only_in_the_query_runs_in_that_tenant() -> None:
    _tenants()
    client, mock, csrf = _client()
    try:
        own = client.post(f"{_PAGE}?meho_tenant={_TENANT_A}", data=_block_form(csrf))
        other = client.post(f"{_PAGE}?meho_tenant={_TENANT_B}", data=_block_form(csrf))
    finally:
        mock.stop()
    assert own.status_code == 303, own.text
    assert other.status_code == 409
    assert _block_rows() == [("person-to-block", str(_TENANT_A), "r")]


def test_a_repeated_tenant_field_must_name_the_session_tenant_each_time() -> None:
    _tenants()
    client, mock, csrf = _client()
    form = [*_block_form(csrf).items(), ("meho_tenant", str(_TENANT_A))]
    try:
        response = client.post(
            _PAGE,
            content="&".join(f"{k}={v}" for k, v in [*form, ("meho_tenant", str(_TENANT_B))]),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    finally:
        mock.stop()
    assert response.status_code == 409
    assert _block_rows() == []


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Sec-Fetch-Site": "", "Origin": "https://other.example"}, 403),
        ({"Sec-Fetch-Site": "  ", "Origin": "https://other.example"}, 403),
        ({"Sec-Fetch-Site": "sideways", "Origin": "https://other.example"}, 403),
        ({"Sec-Fetch-Site": "sideways", "Origin": "null"}, 403),
        ({"Sec-Fetch-Site": "sideways", "Origin": "https://meho.test"}, 303),
        ({"Sec-Fetch-Site": "sideways"}, 303),
        ({"Sec-Fetch-Site": "Same-Origin", "Origin": "https://other.example"}, 303),
        ({"Sec-Fetch-Site": "none", "Origin": "https://other.example"}, 303),
    ],
)
def test_an_empty_or_unknown_fetch_site_falls_back_to_the_origin_check(
    headers: dict[str, str], status: int
) -> None:
    _tenants()
    client, mock, csrf = _client()
    try:
        with structlog.testing.capture_logs() as logs:
            response = client.post(
                _PAGE, data=_block_form(csrf, meho_tenant=str(_TENANT_A)), headers=headers
            )
    finally:
        mock.stop()
    assert response.status_code == status, response.text
    if status == 403:
        assert response.headers["x-csrf-rejection-reason"] == "other_origin"
        refusal = next(e for e in logs if e["event"] == "ui_csrf_rejected")
        assert refusal["origin_check"] == "the Origin does not match BACKPLANE_URL"
        assert _block_rows() == []
    else:
        assert _block_rows() == [("person-to-block", str(_TENANT_A), "r")]


@pytest.mark.parametrize(
    ("path", "area"),
    [
        (f"/ui/approvals/{_MADE_UP_ID}/touch", "approvals"),
        (f"/ui/account/sessions/{_MADE_UP_ID}/revoke", "account"),
        (f"/ui/{_MADE_UP_ID}/revoke", "other"),
    ],
)
@pytest.mark.parametrize(
    ("form", "headers"),
    [
        ({}, {}),
        ({"csrf_token": "wrong"}, {}),
        ({}, {"Sec-Fetch-Site": "cross-site"}),
        ({"meho_tenant": str(_TENANT_B)}, {"X-CSRF-Token": "<csrf>"}),
    ],
)
def test_a_refused_console_request_logs_the_console_area_and_not_the_path(
    path: str, area: str, form: dict[str, str], headers: dict[str, str]
) -> None:
    _tenants()
    client, mock, csrf = _client()
    headers = {k: csrf if v == "<csrf>" else v for k, v in headers.items()}
    try:
        with structlog.testing.capture_logs() as logs:
            response = client.post(path, data=form, headers=headers)
            page = client.get(f"{path}?meho_tenant={_TENANT_B}")
    finally:
        mock.stop()
    assert response.status_code in (403, 409)
    assert page.status_code == 409
    refusals = [e for e in logs if e["event"] in ("ui_csrf_rejected", "ui_page_tenant_changed")]
    assert len(refusals) == 2
    for refusal in refusals:
        assert refusal["area"] == area
        assert "path" not in refusal
        assert all(_MADE_UP_ID not in str(value) for value in refusal.values())
