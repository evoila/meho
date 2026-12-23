# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A console write checks every tenant marker and the browser origin, and logs no path."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
import structlog.testing

from meho_backplane.auth.principal_block import reset_block_cache
from meho_backplane.ui import csrf as csrf_module
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.auth.tenant import save_session_tenant
from meho_backplane.ui.routes import build_router as build_ui_router
from tests._route_tree_helpers import iter_routes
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
        ("/ui/made-up-project/revoke", "other"),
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


def _post_raw(body: bytes, *, query: str = "", headers: list[tuple[str, str]] | None = None) -> int:
    """Post *body* as a form with the token in the header; return the status code."""
    client, mock, csrf = _client()
    try:
        response = client.post(
            f"{_PAGE}{query}",
            content=body,
            headers=[
                ("Content-Type", "application/x-www-form-urlencoded"),
                ("X-CSRF-Token", csrf),
                *(headers or []),
            ],
        )
    finally:
        mock.stop()
    return response.status_code


def _form(**fields: str) -> bytes:
    return "&".join(
        f"{k}={v}" for k, v in {"sub": "person-to-block", "reason": "r", **fields}.items()
    ).encode()


def test_a_header_token_write_whose_form_names_another_tenant_is_refused() -> None:
    _tenants()
    status = _post_raw(_form(meho_tenant=str(_TENANT_B)), headers=[("Meho-Tenant", str(_TENANT_A))])
    assert status == 409
    assert _block_rows() == []


@pytest.mark.parametrize(
    ("query", "headers", "status"),
    [
        ("", [("Meho-Tenant", str(_TENANT_A)), ("Meho-Tenant", str(_TENANT_B))], 409),
        (f"?meho_tenant={_TENANT_A}&meho_tenant={_TENANT_B}", [], 409),
        ("", [("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")], 403),
        ("", [("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "sideways")], 303),
        (
            "",
            [
                ("Sec-Fetch-Site", "same-origin"),
                ("Sec-Fetch-Site", "sideways"),
                ("Origin", "https://other.example"),
            ],
            403,
        ),
        ("", [("Origin", "https://meho.test"), ("Origin", "https://other.example")], 403),
        ("", [("Origin", "https://meho.test"), ("Origin", "https://meho.test")], 303),
    ],
)
def test_every_copy_of_a_repeated_header_or_parameter_is_checked(
    query: str, headers: list[tuple[str, str]], status: int
) -> None:
    _tenants()
    assert _post_raw(_form(meho_tenant=str(_TENANT_A)), query=query, headers=headers) == status
    expected = [("person-to-block", str(_TENANT_A), "r")] if status == 303 else []
    assert _block_rows() == expected


@pytest.mark.parametrize(
    ("body", "query"),
    [
        (_form(meho_tenant=""), ""),
        (_form(meho_tenant="  "), ""),
        (_form(), "?meho_tenant="),
        (_form(meho_tenant=str(_TENANT_B)).replace(b"reason=r", b"reason=\xff\xfe"), ""),
        (_form() + b"&meho_tenant=" + str(_TENANT_A).encode() + b"\xff", ""),
        (_form(meho_tenant=str(_TENANT_A) + "%FF"), ""),
    ],
)
def test_a_blank_or_badly_encoded_tenant_marker_is_refused(body: bytes, query: str) -> None:
    _tenants()
    assert _post_raw(body, query=query) == 409
    assert _block_rows() == []


def test_a_bad_byte_in_the_query_hides_no_tenant_marker() -> None:
    scope = {"query_string": b"x=\xff&meho_tenant=other"}
    assert csrf_module._extract_query_params(scope, "meho_tenant") == ["other"]


def test_a_large_form_in_the_session_tenant_runs() -> None:
    _tenants()
    assert _post_raw(_form(meho_tenant=str(_TENANT_A), pad="%7B" * (300 * 1024))) == 303
    assert _block_rows() == [("person-to-block", str(_TENANT_A), "r")]


def test_a_form_body_over_the_bound_is_refused_unread() -> None:
    _tenants()
    pad = "x" * csrf_module._FORM_READ_MAX_BYTES
    with structlog.testing.capture_logs() as logs:
        status = _post_raw(_form(meho_tenant=str(_TENANT_A), pad=pad))
    assert status == 403
    assert _block_rows() == []
    refusal = next(e for e in logs if e["event"] == "ui_csrf_rejected")
    assert refusal["reason"] == "form_too_large"


def test_the_known_console_areas_are_the_first_path_parts_of_the_console_routes() -> None:
    paths = [
        route.path
        for router in (build_ui_router(), build_ui_auth_router())
        for route in iter_routes(router.routes)
    ]
    areas = {path.removeprefix("/ui/").split("/", 1)[0] for path in paths} - {""}
    assert areas == csrf_module._CONSOLE_AREAS


def test_real_app_refuses_non_plain_host_header_when_backplane_url_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meho_backplane.settings import get_settings

    _tenants()
    monkeypatch.setenv("BACKPLANE_URL", "")
    get_settings.cache_clear()
    client, mock, csrf = _client()
    try:
        with structlog.testing.capture_logs() as logs:
            response = client.post(
                _PAGE,
                data=_block_form(csrf, meho_tenant=str(_TENANT_A)),
                headers={
                    "Origin": "https://meho.example.test",
                    "Host": "meho.example.test/ui",
                },
            )
    finally:
        mock.stop()
        get_settings.cache_clear()
    assert response.status_code == 403, response.text
    assert response.headers["x-csrf-rejection-reason"] == "other_origin"
    assert _block_rows() == []
    refusal = next(e for e in logs if e["event"] == "ui_csrf_rejected")
    assert all("meho.example.test" not in str(value) for value in refusal.values())


def test_sign_in_callback_still_runs_without_a_csrf_token() -> None:
    client, mock, _csrf = _client()
    try:
        client.cookies.clear()
        response = client.get(
            "/ui/auth/callback?code=fake&state=missing",
            headers={
                "Sec-Fetch-Site": "cross-site",
                "Origin": "https://idp.example.test",
            },
            follow_redirects=False,
        )
    finally:
        mock.stop()
    assert response.headers.get("x-csrf-rejection-reason") is None
    assert response.status_code != 403
