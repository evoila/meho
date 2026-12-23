# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every target opens its own console page, whatever its name is.

Fixed console pages live at ``/ui/connectors/create`` and three more
one-part addresses. A target page has its own word first
(``/ui/connectors/target/{name}``), so a target named like a fixed page
still opens its page. The old address redirects to the new one.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Match

from meho_backplane.auth.operator import TenantRole
from meho_backplane.ui.routes.connectors import build_router
from tests._route_tree_helpers import iter_routes
from tests.test_ui_connectors_forms import (
    _OP_ADMIN,
    _PRODUCT,
    _TENANT_A,
    _TENANT_B,
    _bff_env,  # noqa: F401 -- autouse fixture: pins the console env
    _client_with_role,
    _form_headers,
    _registry_with_fakeprod,  # noqa: F401 -- autouse fixture: a product to choose
    _seed_target,
    _seed_tenant,
)

#: The fixed one-part pages under ``/ui/connectors/``, and the words that
#: start the target addresses.
_WORDS = ("create", "import", "overrides", "registry", "target", "target-form")

_PREFIX = "/ui/connectors/"
_TARGET_PREFIX = "/ui/connectors/target/"


@contextmanager
def _signed_in(
    role: TenantRole = TenantRole.OPERATOR, tenant_id: uuid.UUID = _TENANT_A
) -> Iterator[tuple[TestClient, str]]:
    """A console session with *role*, and its CSRF token."""
    client, mock, csrf = _client_with_role(tenant_id=tenant_id, operator_sub=_OP_ADMIN, role=role)
    try:
        yield client, csrf
    finally:
        mock.stop()


@pytest.mark.parametrize("name", _WORDS)
def test_the_list_link_of_a_target_named_like_a_fixed_page_opens_its_page(name: str) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(tenant_id=_TENANT_A, name=name, host="own-host.example.test")

    with _signed_in() as (client, _):
        links = set(re.findall(r'href="(/ui/connectors/[^"]+)"', client.get("/ui/connectors").text))
        page = client.get(f"{_TARGET_PREFIX}{name}")
        recent = client.get(f"{_TARGET_PREFIX}{name}/recent-operations")

    assert f"{_TARGET_PREFIX}{name}" in links
    assert page.status_code == 200, page.text
    assert "own-host.example.test" in page.text
    assert recent.status_code == 200, recent.text


@pytest.mark.parametrize("name", _WORDS)
def test_a_new_target_named_like_a_fixed_page_opens_its_page(name: str) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")

    with _signed_in(TenantRole.TENANT_ADMIN) as (client, csrf):
        created = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data={
                "name": name,
                "product": _PRODUCT,
                "host": "own-host.example.test",
                "auth_model": "shared_service_account",
            },
        )
        page = client.get(created.headers["HX-Redirect"])
        edit = client.get(f"{created.headers['HX-Redirect']}/edit")

    assert created.status_code == 204, created.text
    assert created.headers["HX-Redirect"] == f"{_TARGET_PREFIX}{name}"
    assert page.status_code == 200, page.text
    assert "own-host.example.test" in page.text
    assert edit.status_code == 200, edit.text
    assert f'hx-patch="{_TARGET_PREFIX}{name}"' in edit.text


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("web-1", "web-1"),
        ("web-1?tenant=a&x=%26", "web-1?tenant=a&x=%26"),
        ("na%23me%3Fx", "na%23me%3Fx"),
        ("caf%C3%A9", "caf%C3%A9"),
        # Not a host of its own: the answer always stays on this console.
        ("%5C%5Cevil.example.test", "%5C%5Cevil.example.test"),
        ("target", "target"),
    ],
)
def test_the_old_address_redirects_to_the_target_page(old: str, new: str) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")

    with _signed_in() as (client, _):
        response = client.get(f"{_PREFIX}{old}", follow_redirects=False)

    assert response.status_code == 307, response.text
    assert response.headers["location"] == f"{_TARGET_PREFIX}{new}"


def test_the_old_address_needs_the_same_role_as_the_page() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")

    with _signed_in(TenantRole.READ_ONLY) as (client, _):
        old = client.get(f"{_PREFIX}web-1", follow_redirects=False)
        new = client.get(f"{_TARGET_PREFIX}web-1", follow_redirects=False)

    assert (old.status_code, new.status_code) == (403, 403)


def test_a_target_of_another_tenant_stays_hidden_at_both_addresses() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_target(tenant_id=_TENANT_B, name="registry", host="b-host.example.test")
    _seed_target(tenant_id=_TENANT_B, name="web-b", host="b-host.example.test")

    with _signed_in() as (client, _):
        answers = [
            client.get(f"{_TARGET_PREFIX}registry", follow_redirects=True),
            client.get(f"{_PREFIX}web-b", follow_redirects=True),
        ]

    for answer in answers:
        assert answer.status_code == 404, answer.text
        assert "b-host.example.test" not in answer.text


def test_no_fixed_route_can_match_a_target_address() -> None:
    """Only the target page and its parts may answer under ``/ui/connectors/target/``."""
    leaves = list(iter_routes(build_router().routes))
    parts = {route.path for route in leaves if route.path.startswith(_TARGET_PREFIX)}
    assert f"{_TARGET_PREFIX}{{name}}" in parts
    # A part names the target right after the word, so no fixed page hides there.
    assert {path for path in parts if not path.startswith(f"{_TARGET_PREFIX}{{name}}")} == set()

    for name in _WORDS:
        for template in parts:
            address = template.replace("{name}", name)
            for method in ("GET", "POST", "PATCH", "DELETE"):
                scope = {"type": "http", "method": method, "path": address, "headers": []}
                taken = {
                    route.path for route in leaves if route.matches(scope)[0] is not Match.NONE
                }
                assert taken == {template}, (method, address)
