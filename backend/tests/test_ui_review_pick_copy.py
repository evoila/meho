# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The choice of copy in the connector review drawer.

One connector id can be stored as a tenant's own import and as an
install-wide import. The drawer then lists the copies, the person picks
one, and every part of the drawer works on that copy only:

* A tenant Admin picks the tenant's copy and confirms a group and the line
  "Operations in no group". Nothing of that copy waits any more; the
  install-wide copy is unchanged.
* A platform admin picks the install-wide copy and confirms it the same way.
* A tenant Admin who picks the install-wide copy is refused at the confirm
  step, and nothing is stored.
* A person sees only the copies they may read, and a hand-made request that
  names another copy is refused and stores nothing.
* With one copy, the drawer opens as before; with no copy named, it answers
  ``409``.
* A copy under a former product name is listed and opens read-only.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from tests.test_ui_connectors_registry_review import (
    _CONNECTOR_ID,
    _IMPL_ID,
    _OP_ADMIN,
    _PRODUCT,
    _TENANT_A,
    _VERSION,
    _bff_env,
    _client_with_role,
    _edit_headers,
    _seed_connector,
    _seed_tenant,
)

#: The autouse fixture of the drawer tests, used here too.
__all__ = ["_bff_env"]

_REVIEW = f"/ui/connectors/registry/{_CONNECTOR_ID}/review"
_NO_GROUP_OP = "GET:/api/v1/loose/list"


def _seed_copy(tenant_id: uuid.UUID | None, *, product: str = _PRODUCT) -> None:
    """One copy of the connector: the group ``resources`` and one operation in no group."""
    _seed_connector(
        tenant_id=tenant_id, product=product, groups=(("resources", "Resources", "staged"),)
    )

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                EndpointDescriptor(
                    tenant_id=tenant_id,
                    product=product,
                    version=_VERSION,
                    impl_id=_IMPL_ID,
                    op_id=_NO_GROUP_OP,
                    source_kind="ingested",
                    method="GET",
                    path="/api/v1/loose/list",
                    summary="GET /api/v1/loose/list",
                    group_id=None,
                    tags=["test"],
                    parameter_schema={"type": "object"},
                    safety_level="safe",
                    requires_approval=False,
                    is_enabled=True,
                    deletes_at_import=False,
                )
            )

    asyncio.run(_do())


def _seed_two_copies() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_copy(_TENANT_A)
    _seed_copy(None)


def _state(tenant_id: uuid.UUID | None) -> tuple[str | None, str | None]:
    """Who confirmed the group of the copy, and the stored effect of its operation in no group."""

    async def _do() -> tuple[str | None, str | None]:
        tenant_clause = (
            OperationGroup.tenant_id.is_(None)
            if tenant_id is None
            else OperationGroup.tenant_id == tenant_id
        )
        row_clause = (
            EndpointDescriptor.tenant_id.is_(None)
            if tenant_id is None
            else EndpointDescriptor.tenant_id == tenant_id
        )
        async with get_sessionmaker()() as session:
            confirmed_by = (
                await session.execute(
                    select(OperationGroup.attributes_confirmed_by).where(tenant_clause)
                )
            ).scalar_one()
            effect = (
                await session.execute(
                    select(EndpointDescriptor.effect).where(
                        row_clause, EndpointDescriptor.op_id == _NO_GROUP_OP
                    )
                )
            ).scalar_one()
            return confirmed_by, effect

    return asyncio.run(_do())


class _Person:
    """A signed-in person with a fresh sign-in, for the drawer routes."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        role: TenantRole,
        *,
        platform_admin: bool | None = None,
    ) -> None:
        import meho_backplane.ui.routes.connectors.review_attributes as attributes_mod
        import meho_backplane.ui.routes.connectors.review_bulk as bulk_mod

        async def _fresh(_operator: Any) -> object:
            return object()

        monkeypatch.setattr(attributes_mod, "console_run_auth", _fresh)
        monkeypatch.setattr(bulk_mod, "console_run_auth", _fresh)
        self.client, self.mock, self.token = _client_with_role(
            tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=role, platform_admin=platform_admin
        )

    def get(self, path: str) -> Any:
        return self.client.get(path, headers={"HX-Request": "true"})

    def post(self, path: str, data: dict[str, Any] | None = None) -> Any:
        return self.client.post(path, data=data or {}, headers=_edit_headers(self.token))

    def confirm_group_and_line(self, prefer: str) -> tuple[Any, Any]:
        """Confirm the group with its button, then tick the line "Operations in no group"."""
        group = self.post(f"{_REVIEW}/groups/resources/confirm-attributes?prefer={prefer}")
        table = self.get(f"{_REVIEW}/waiting-groups?prefer={prefer}").text
        checks = re.findall(r'name="ungrouped"\s+value="([^"]+)"', table)
        line = self.post(
            f"{_REVIEW}/confirm-groups?prefer={prefer}",
            {"ungrouped": checks[0] if checks else "none"},
        )
        return group, line

    def stop(self) -> None:
        self.mock.stop()


def _picks(text: str) -> list[str]:
    return re.findall(r'data-pick-copy="([a-z]+)"', text)


def test_a_tenant_admin_picks_the_tenant_copy_and_confirms_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_two_copies()
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN)
    try:
        pick = person.get(_REVIEW)
        assert pick.status_code == 409, pick.text
        assert _picks(pick.text) == ["tenant", "builtin"]

        drawer = person.get(f"{_REVIEW}?prefer=tenant")
        assert drawer.status_code == 200, drawer.text
        assert 'data-review-copy="tenant"' in drawer.text
        assert f'hx-get="{_REVIEW}/waiting-groups?prefer=tenant"' in drawer.text
        assert f'hx-get="{_REVIEW}/groups/resources?prefer=tenant"' in drawer.text
        body = person.get(f"{_REVIEW}/groups/resources?prefer=tenant").text
        assert f'hx-post="{_REVIEW}/groups/resources/confirm-attributes?prefer=tenant"' in body
        assert "/operations/GET:/api/v1/resource?prefer=tenant" in body

        group, line = person.confirm_group_and_line("tenant")
        assert group.status_code == 200, group.text
        assert "data-attributes-confirmed" in group.text
        assert line.status_code == 200, line.text
        assert "Confirmed 1 operation\n" in line.text

        waiting = person.get(f"{_REVIEW}/waiting-groups?prefer=tenant").text
        assert "data-waiting-group=" not in waiting
        assert "data-waiting-ungrouped" not in waiting
    finally:
        person.stop()

    assert _state(_TENANT_A) == (_OP_ADMIN, "read")
    assert _state(None) == (None, None)


def test_a_platform_admin_picks_the_install_copy_and_confirms_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_two_copies()
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN, platform_admin=True)
    try:
        assert _picks(person.get(_REVIEW).text) == ["tenant", "builtin"]
        drawer = person.get(f"{_REVIEW}?prefer=builtin")
        assert drawer.status_code == 200, drawer.text
        assert 'data-review-copy="builtin"' in drawer.text

        group, line = person.confirm_group_and_line("builtin")
        assert "data-attributes-confirmed" in group.text, group.text
        assert "Confirmed 1 operation\n" in line.text, line.text
        waiting = person.get(f"{_REVIEW}/waiting-groups?prefer=builtin").text
        assert "data-waiting-group=" not in waiting
        assert "data-waiting-ungrouped" not in waiting
    finally:
        person.stop()

    assert _state(None) == (_OP_ADMIN, "read")
    assert _state(_TENANT_A) == (None, None)


def test_a_tenant_admin_who_picks_the_install_copy_is_refused_at_the_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_two_copies()
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN)
    try:
        drawer = person.get(f"{_REVIEW}?prefer=builtin")
        assert drawer.status_code == 200, drawer.text

        group, line = person.confirm_group_and_line("builtin")
    finally:
        person.stop()

    for response in (group, line):
        assert response.status_code == 200, response.text
        assert "Not confirmed" in response.text
        assert "platform_admin" in response.text
    assert _state(None) == (None, None)
    assert _state(_TENANT_A) == (None, None)


def test_a_platform_admin_who_reads_the_tenant_sees_only_the_install_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_two_copies()
    person = _Person(monkeypatch, TenantRole.READ_ONLY, platform_admin=True)
    try:
        pick = person.get(_REVIEW)
        tenant_drawer = person.get(f"{_REVIEW}?prefer=tenant")
        tenant_table = person.get(f"{_REVIEW}/waiting-groups?prefer=tenant")
        group, line = person.confirm_group_and_line("tenant")
    finally:
        person.stop()

    assert pick.status_code == 409, pick.text
    assert _picks(pick.text) == ["builtin"]
    assert tenant_drawer.status_code == 403
    assert tenant_table.status_code == 403
    assert group.status_code == 403
    assert line.status_code == 403
    assert _state(_TENANT_A) == (None, None)
    assert _state(None) == (None, None)


def test_with_one_copy_the_drawer_opens_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_copy(_TENANT_A)
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN)
    try:
        drawer = person.get(_REVIEW)
    finally:
        person.stop()

    assert drawer.status_code == 200, drawer.text
    assert "data-review-copy" not in drawer.text
    assert "?prefer=" not in drawer.text
    assert f'hx-get="{_REVIEW}/waiting-groups"' in drawer.text


def test_a_copy_under_a_former_product_name_opens_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_copy(_TENANT_A, product="harbor-former")
    _seed_copy(None)
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN)
    try:
        pick = person.get(_REVIEW)
        drawer = person.get(f"{_REVIEW}?prefer=legacy")
        table = person.get(f"{_REVIEW}/waiting-groups?prefer=legacy")
        body = person.get(f"{_REVIEW}/groups/resources?prefer=legacy")
        group, line = person.confirm_group_and_line("legacy")
    finally:
        person.stop()

    assert pick.status_code == 409, pick.text
    assert _picks(pick.text) == ["legacy", "builtin"]
    assert "harbor-former" in pick.text
    assert drawer.status_code == 200, drawer.text
    assert "data-review-copy-legacy" in drawer.text
    assert table.status_code == 200, table.text
    assert 'name="group"' not in table.text
    assert "data-bulk-confirm-button" not in table.text
    assert 'data-action="confirm-attributes"' not in body.text
    assert "data-review-op-edit" not in body.text
    assert "Not confirmed" in group.text
    assert "Not confirmed" in line.text
    assert _state(None) == (None, None)


def test_a_copy_of_another_tenant_is_never_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    other = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(other, "tenant-b")
    _seed_copy(other)
    _seed_copy(None)
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN)
    try:
        drawer = person.get(_REVIEW)
        tenant = person.get(f"{_REVIEW}?prefer=tenant")
    finally:
        person.stop()

    assert drawer.status_code == 200, drawer.text
    assert "data-review-pick-copy" not in drawer.text
    assert tenant.status_code == 404, tenant.text


def test_an_unknown_copy_name_is_refused_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_two_copies()
    person = _Person(monkeypatch, TenantRole.TENANT_ADMIN)
    try:
        drawer = person.get(f"{_REVIEW}?prefer=other")
        confirm = person.post(f"{_REVIEW}/groups/resources/confirm-attributes?prefer=other")
    finally:
        person.stop()

    assert drawer.status_code == 422
    assert confirm.status_code == 422
    assert _state(_TENANT_A) == (None, None)
    assert _state(None) == (None, None)
