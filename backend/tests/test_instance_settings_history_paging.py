# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The settings history reads only the revisions it shows.

``list_history`` reads the stored revisions newest first, in pages, and
stops when it has *limit* rows. The answer is the same as a read of every
revision: same rows, same order, same fields. A person who is a platform
admin sees every revision; everyone else sees only the revisions that
touched their own tenant alone. The tenants, people and files are made up.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import InstanceSettingsRevision
from meho_backplane.instance_settings import service
from meho_backplane.instance_settings.diff import diff_specs
from meho_backplane.settings import get_settings

_TENANT_A = UUID("00000000-0000-0000-0000-0000000a11a1")
_TENANT_B = UUID("00000000-0000-0000-0000-0000000b22b2")
_START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _spec(*tenants: UUID, note: str) -> dict[str, Any]:
    return {"tenants": [{"id": str(t), "conventions": [{"slug": note}]} for t in tenants]}


def _operator(
    tenant: UUID, *, platform_admin: bool = False, kind: PrincipalKind = PrincipalKind.USER
) -> Operator:
    return Operator(
        sub="history-reader",
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=kind,
        platform_admin=platform_admin,
    )


async def _store(owners: list[tuple[UUID, ...]], *, same_ts: bool = False) -> None:
    """One revision per entry of *owners*, oldest first."""
    async with get_sessionmaker()() as s:
        for i, tenants in enumerate(owners):
            s.add(
                InstanceSettingsRevision(
                    id=uuid.uuid4(),
                    ts=_START if same_ts else _START + timedelta(minutes=i),
                    actor_sub="admin-person",
                    audit_id=uuid.uuid4(),
                    file_sha256=f"{i:064x}",
                    api_version="meho.settings/v1",
                    exported_from=None,
                    spec_before=_spec(*tenants, note=f"before-{i}"),
                    spec_after=_spec(*tenants, note=f"after-{i}"),
                    summary={"conventions": {"added": 0, "changed": 1}},
                )
            )
        await s.commit()


async def _read_every_revision(operator: Operator, limit: int) -> list[dict[str, Any]]:
    """The answer of the old read: every revision loaded, then cut at *limit*."""
    every_tenant = operator.platform_admin and operator.principal_kind == PrincipalKind.USER
    async with get_sessionmaker()() as s:
        rows = (
            await s.execute(
                select(InstanceSettingsRevision).order_by(
                    InstanceSettingsRevision.ts.desc(), InstanceSettingsRevision.id.desc()
                )
            )
        ).scalars()
        out = []
        for row in rows:
            before = {b["id"]: b for b in row.spec_before["tenants"]}
            after = {b["id"]: b for b in row.spec_after["tenants"]}
            if not every_tenant and set(before) | set(after) != {str(operator.tenant_id)}:
                continue
            out.append({"id": str(row.id), "diff": diff_specs(before, after)})
    return out[:limit]


async def _list(operator: Operator, limit: int, **kw: Any) -> list[dict[str, Any]]:
    async with get_sessionmaker()() as s:
        return await service.list_history(s, operator, limit=limit, **kw)


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Small pages, and the number of rows each page read loaded."""
    monkeypatch.setattr(service, "_HISTORY_PAGE", 4)
    loaded: list[int] = []
    real = service._history_page

    async def _counting(*args: Any) -> list[Any]:
        rows = await real(*args)
        loaded.append(len(rows))
        return rows

    monkeypatch.setattr(service, "_history_page", _counting)
    return loaded


@pytest.mark.asyncio
async def test_admin_read_stops_after_the_page_that_fills_the_limit(pages: list[int]) -> None:
    await _store([(_TENANT_B,)] * 30)
    admin = _operator(_TENANT_A, platform_admin=True)
    got = await _list(admin, 5)
    want = await _read_every_revision(admin, 5)
    assert [(r["id"], r["diff"]) for r in got] == [(r["id"], r["diff"]) for r in want]
    assert sum(pages) <= 5 + 4


@pytest.mark.asyncio
async def test_own_tenant_rows_among_many_other_tenant_rows(pages: list[int]) -> None:
    # Oldest first: 2 own rows, 40 of another tenant, then 3 own rows mixed
    # with 2 that touched both tenants (never shown to a tenant admin).
    owners: list[tuple[UUID, ...]] = [(_TENANT_A,)] * 2 + [(_TENANT_B,)] * 40
    owners += [(_TENANT_A,), (_TENANT_A, _TENANT_B), (_TENANT_A,), (_TENANT_A, _TENANT_B)]
    owners += [(_TENANT_A,)]
    await _store(owners)
    person = _operator(_TENANT_A)
    got = await _list(person, 3)
    assert [(r["id"], r["diff"]) for r in got] == [
        (r["id"], r["diff"]) for r in await _read_every_revision(person, 3)
    ]
    assert len(got) == 3
    # The three newest own rows sit in the first two pages: the read stops
    # there and never loads the other tenant's rows behind them.
    assert sum(pages) == 8
    # A limit past the other tenant's rows still gives every own row, in order.
    pages.clear()
    every = await _list(person, 50)
    assert [r["id"] for r in every] == [r["id"] for r in await _read_every_revision(person, 50)]
    assert len(every) == 5
    assert sum(pages) == len(owners)


@pytest.mark.asyncio
async def test_second_tenant_sees_none_of_the_first_tenants_rows(pages: list[int]) -> None:
    await _store([(_TENANT_A,)] * 6 + [(_TENANT_B,)] * 3 + [(_TENANT_A, _TENANT_B)])
    a_ids = {r["id"] for r in await _list(_operator(_TENANT_A), 50)}
    b_ids = {r["id"] for r in await _list(_operator(_TENANT_B), 50)}
    assert (len(a_ids), len(b_ids)) == (6, 3)
    assert a_ids.isdisjoint(b_ids)


@pytest.mark.asyncio
async def test_machine_login_with_the_admin_claim_still_sees_only_its_tenant(
    pages: list[int],
) -> None:
    await _store([(_TENANT_A,)] * 2 + [(_TENANT_B,)] * 9)
    machine = _operator(_TENANT_A, platform_admin=True, kind=PrincipalKind.SERVICE)
    got = await _list(machine, 50)
    assert [r["id"] for r in got] == [r["id"] for r in await _read_every_revision(machine, 50)]
    assert len(got) == 2


@pytest.mark.asyncio
async def test_rows_with_the_same_time_are_each_read_once(pages: list[int]) -> None:
    await _store([(_TENANT_A,)] * 10, same_ts=True)
    admin = _operator(_TENANT_A, platform_admin=True)
    got = await _list(admin, 50)
    assert [r["id"] for r in got] == [r["id"] for r in await _read_every_revision(admin, 50)]
    assert len({r["id"] for r in got}) == 10


@pytest.mark.asyncio
async def test_empty_history_and_a_summary_only_read(pages: list[int]) -> None:
    admin = _operator(_TENANT_A, platform_admin=True)
    assert await _list(admin, 50) == []
    await _store([(_TENANT_A,)] * 2)
    rows = await _list(admin, 50, with_diff=False)
    assert len(rows) == 2
    assert all("diff" not in r and r["summary"] for r in rows)
