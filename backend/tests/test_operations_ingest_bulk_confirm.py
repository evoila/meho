# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Confirm many imported groups of one connector "as suggested" in one step.

* :func:`waiting_groups` lists the groups that still wait, with what "as
  suggested" stores, in counts; groups with a delete come first; a tenant's
  old copy under a former product name is left out.
* :meth:`ReviewService.confirm_groups_as_suggested` stores the ticked
  groups in one transaction, with one audit row per group (``bulk: true``).
  A group that changed since the page was built stores nothing for any
  group: another copy of the connector, a group that is gone, an operation
  switched on or off, or an operation that joined the group. An agent login
  is refused.
* A group with an operation whose suggestion has no delete answer has no
  tick box, and a request that names it is refused before any write.
* The table selects the rows the list read selects: a row of a connector
  package that is not installed is in neither, and a click on a group with
  such a row stores nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.attribute_suggestion import FloorMarks, suggest_attributes
from meho_backplane.operations.ingest.bulk_confirm import WaitingGroup, waiting_groups
from meho_backplane.operations.ingest.group_attributes import (
    OP_CONFIRM_GROUP_ATTRIBUTES,
    AttributesNotConfirmableError,
    ConfirmNeedsPersonError,
    ConfirmNeedsTenantAdminError,
    refuse_unknown_deletes,
)
from meho_backplane.operations.ingest.imported_groups import imported_counts
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.policy.level import level_in_force
from meho_backplane.settings import get_settings

_PRODUCT = "bulkfixture"
_OLD_PRODUCT = "oldbulkfixture"
_VERSION = "1.0"
_IMPL_ID = "bulkfixture-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"
_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007890")
_SCOPE = ConnectorScope(product=_PRODUCT, version=_VERSION, impl_id=_IMPL_ID, tenant_id=_TENANT)
_LEVELS = ["safe", "caution", "dangerous", "destructive"]

#: Three groups: (group key, op ids, stored risk level).
_GROUPS = {
    "alpha": (("GET:/alpha", "GET:/alpha/{id}"), "safe"),
    "bravo": (("DELETE:/bravo/{id}",), "dangerous"),
    "charlie": (("POST:/charlie",), "caution"),
}


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator(
    *,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    kind: PrincipalKind = PrincipalKind.USER,
    platform_admin: bool = False,
) -> Operator:
    return Operator(
        sub="person-7890",
        name="Confirming Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=role,
        principal_kind=kind,
        platform_admin=platform_admin,
    )


def _descriptor(
    group: OperationGroup, op_id: str, level: str, *, deletes_at_import: bool | None
) -> EndpointDescriptor:
    method, path = op_id.split(":", 1)
    return EndpointDescriptor(
        tenant_id=group.tenant_id,
        product=group.product,
        version=_VERSION,
        impl_id=_IMPL_ID,
        op_id=op_id,
        source_kind="ingested",
        method=method,
        path=path,
        summary=op_id,
        group_id=group.id,
        tags=["test"],
        parameter_schema={"type": "object"},
        safety_level=level,
        requires_approval=False,
        is_enabled=method == "GET",
        deletes_at_import=deletes_at_import,
    )


async def _seed(
    product: str = _PRODUCT,
    *,
    tenant_id: uuid.UUID | None = _TENANT,
    unknown_deletes: frozenset[str] = frozenset(),
) -> None:
    """Seed the three groups. Each row holds the import's delete decision.

    The op ids in *unknown_deletes* leave it empty, as an import of an
    earlier release did.
    """
    async with get_sessionmaker()() as session, session.begin():
        for group_key, (op_ids, level) in _GROUPS.items():
            group = OperationGroup(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                product=product,
                version=_VERSION,
                impl_id=_IMPL_ID,
                group_key=group_key,
                name=group_key.title(),
                when_to_use=f"Use for {group_key}.",
                review_status="staged",
            )
            session.add(group)
            for op_id in op_ids:
                session.add(
                    _descriptor(
                        group,
                        op_id,
                        level,
                        deletes_at_import=None
                        if op_id in unknown_deletes
                        else op_id.startswith("DELETE:"),
                    )
                )


async def _waiting_in_order(scope: ConnectorScope = _SCOPE) -> list[WaitingGroup]:
    async with get_sessionmaker()() as session:
        return await waiting_groups(session, scope)


async def _waiting(scope: ConnectorScope = _SCOPE) -> dict[str, WaitingGroup]:
    return {group.group_key: group for group in await _waiting_in_order(scope)}


async def _state() -> dict[str, tuple[str | None, bool | None, str | None, str]]:
    """Per op id: (effect, deletes, confirmed by of its group, level in force)."""
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(EndpointDescriptor, OperationGroup).join(
                    OperationGroup, EndpointDescriptor.group_id == OperationGroup.id
                )
            )
        ).all()
        return {
            row.op_id: (
                row.effect,
                row.deletes,
                group.attributes_confirmed_by,
                level_in_force(row, high_risk=False).level,
            )
            for row, group in rows
        }


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(AuditLog).where(AuditLog.path == OP_CONFIRM_GROUP_ATTRIBUTES)
        )
        return list(found.scalars())


@pytest.mark.asyncio
async def test_waiting_groups_count_what_as_suggested_stores_and_put_deletes_first() -> None:
    await _seed()

    waiting = await _waiting_in_order()

    assert [g.group_key for g in waiting] == ["bravo", "alpha", "charlie"]
    alpha, bravo, charlie = (
        next(g for g in waiting if g.group_key == key) for key in ("alpha", "bravo", "charlie")
    )
    assert (alpha.imported_op_count, alpha.enabled_op_count) == (2, 2)
    assert (alpha.stores.read, alpha.stores.change, alpha.stores.deletes) == (2, 0, 0)
    assert (bravo.stores.change, bravo.stores.deletes, bravo.needs_care) == (1, 1, True)
    assert (charlie.stores.change, charlie.stores.deletes, charlie.needs_care) == (1, 0, False)
    assert (charlie.stores.credential, charlie.stores.caller_address) == (0, 0)


@pytest.mark.asyncio
async def test_an_old_copy_under_a_former_product_name_is_not_listed() -> None:
    await _seed(product=_OLD_PRODUCT)

    assert await _waiting() == {}


@pytest.mark.asyncio
async def test_two_ticked_groups_are_stored_and_the_third_stays_as_it_was() -> None:
    await _seed()
    waiting = await _waiting()
    before = await _state()

    confirmed = await ReviewService(_operator()).confirm_groups_as_suggested(
        _CONNECTOR_ID,
        {key: waiting[key].check for key in ("alpha", "bravo")},
        tenant_id=_TENANT,
    )

    assert confirmed.groups == {"alpha": 2, "bravo": 1}
    assert confirmed.ungrouped == 0
    state = await _state()
    assert state["GET:/alpha"][:3] == ("read", False, "person-7890")
    assert state["GET:/alpha/{id}"][:3] == ("read", False, "person-7890")
    assert state["DELETE:/bravo/{id}"][:3] == ("change", True, "person-7890")
    assert state["POST:/charlie"] == before["POST:/charlie"]
    for op_id, (_effect, _deletes, _by, level) in state.items():
        stored = _GROUPS[op_id.split("/")[1]][1]
        assert _LEVELS.index(level) >= _LEVELS.index(stored), (op_id, level, stored)
    assert await _waiting() == {"charlie": waiting["charlie"]}


@pytest.mark.asyncio
async def test_each_group_gets_its_own_audit_row_with_bulk_true() -> None:
    await _seed()
    waiting = await _waiting()

    await ReviewService(_operator()).confirm_groups_as_suggested(
        _CONNECTOR_ID,
        {key: waiting[key].check for key in ("alpha", "bravo")},
        tenant_id=_TENANT,
    )

    rows = sorted(await _audit_rows(), key=lambda row: str(row.payload["group_key"]))
    assert [row.payload["group_key"] for row in rows] == ["alpha", "bravo"]
    for row in rows:
        assert row.payload["bulk"] is True
        assert row.payload["as_suggested"] is True
        assert row.payload["connector_id"] == _CONNECTOR_ID
        assert row.operator_sub == "person-7890"
    assert [row.payload["operations_confirmed"] for row in rows] == [2, 1]


@pytest.mark.asyncio
async def test_a_group_that_changed_since_the_page_stores_nothing_for_any_group() -> None:
    await _seed()
    waiting = await _waiting()
    before = await _state()
    async with get_sessionmaker()() as session, session.begin():
        row = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == "POST:/charlie")
            )
        ).scalar_one()
        row.method = "DELETE"

    with pytest.raises(AttributesNotConfirmableError, match="groups changed since this page"):
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID,
            {key: group.check for key, group in waiting.items()},
            tenant_id=_TENANT,
        )

    assert await _state() == before
    assert await _audit_rows() == []


@pytest.mark.asyncio
async def test_a_group_confirmed_since_the_page_stores_nothing_for_any_group() -> None:
    await _seed()
    waiting = await _waiting()
    await ReviewService(_operator()).confirm_group_attributes(
        _CONNECTOR_ID, "charlie", tenant_id=_TENANT, answers=None
    )
    before = await _state()

    with pytest.raises(AttributesNotConfirmableError, match="groups changed since this page"):
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID,
            {key: group.check for key, group in waiting.items()},
            tenant_id=_TENANT,
        )

    assert await _state() == before


@pytest.mark.asyncio
async def test_a_group_that_is_gone_is_refused_as_changed_and_stores_nothing() -> None:
    await _seed()
    waiting = await _waiting()
    before = await _state()

    with pytest.raises(AttributesNotConfirmableError, match="groups changed since this page"):
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID,
            {"alpha": waiting["alpha"].check, "zulu": waiting["alpha"].check},
            tenant_id=_TENANT,
        )

    assert await _state() == before
    assert await _audit_rows() == []


@pytest.mark.asyncio
async def test_a_page_built_for_another_copy_of_the_connector_stores_nothing() -> None:
    """The page lists the install copy; a tenant copy with the same API file comes in."""
    install = ConnectorScope(product=_PRODUCT, version=_VERSION, impl_id=_IMPL_ID, tenant_id=None)
    await _seed(tenant_id=None)
    page = await _waiting(install)
    await _seed(tenant_id=_TENANT)
    assert {key: group.check for key, group in (await _waiting()).items()} != {
        key: group.check for key, group in page.items()
    }
    before = await _state()

    with pytest.raises(AttributesNotConfirmableError, match="groups changed since this page"):
        await ReviewService(_operator(platform_admin=True)).confirm_groups_as_suggested(
            _CONNECTOR_ID, {key: group.check for key, group in page.items()}, tenant_id=_TENANT
        )

    assert await _state() == before
    assert all(by is None for _effect, _deletes, by, _level in before.values())
    assert await _audit_rows() == []


@pytest.mark.asyncio
async def test_an_operation_switched_on_since_the_page_stores_nothing() -> None:
    await _seed()
    waiting = await _waiting()
    assert waiting["charlie"].enabled_op_count == 0
    async with get_sessionmaker()() as session, session.begin():
        row = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == "POST:/charlie")
            )
        ).scalar_one()
        row.is_enabled = True
    before = await _state()

    with pytest.raises(AttributesNotConfirmableError, match="groups changed since this page"):
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID,
            {key: group.check for key, group in waiting.items()},
            tenant_id=_TENANT,
        )

    assert await _state() == before
    assert await _audit_rows() == []


@pytest.mark.asyncio
async def test_an_operation_that_joined_the_group_since_the_page_stores_nothing() -> None:
    await _seed()
    waiting = await _waiting()
    assert waiting["charlie"].imported_op_count == 1
    async with get_sessionmaker()() as session, session.begin():
        group = (
            await session.execute(
                select(OperationGroup).where(OperationGroup.group_key == "charlie")
            )
        ).scalar_one()
        session.add(_descriptor(group, "PUT:/charlie/{id}", "caution", deletes_at_import=False))
    before = await _state()

    with pytest.raises(AttributesNotConfirmableError, match="groups changed since this page"):
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID, {"charlie": waiting["charlie"].check}, tenant_id=_TENANT
        )

    assert await _state() == before
    assert await _audit_rows() == []


@pytest.mark.asyncio
async def test_the_counts_and_the_check_come_from_the_same_rows() -> None:
    """Each count of a row is what the check value covers: the stored rows of the group."""
    await _seed()
    waiting = await _waiting()
    async with get_sessionmaker()() as session:
        rows = (
            (
                await session.execute(
                    select(EndpointDescriptor).where(EndpointDescriptor.product == _PRODUCT)
                )
            )
            .scalars()
            .all()
        )
    for group_key, group in waiting.items():
        mine = [row for row in rows if row.op_id.split("/")[1] == group_key]
        assert group.imported_op_count == len(mine)
        assert group.enabled_op_count == sum(1 for row in mine if row.is_enabled)


@pytest.mark.asyncio
async def test_a_group_with_no_delete_answer_has_no_tick_and_is_refused_by_name() -> None:
    await _seed(unknown_deletes=frozenset({"POST:/charlie"}))
    waiting = await _waiting()
    assert waiting["charlie"].unknown_deletes == ("POST:/charlie",)
    assert waiting["charlie"].confirmable is False
    assert waiting["alpha"].confirmable is True
    before = await _state()

    with pytest.raises(AttributesNotConfirmableError) as refused:
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID,
            {key: group.check for key, group in waiting.items()},
            tenant_id=_TENANT,
        )

    message = str(refused.value)
    assert "1 operation of group 'charlie'" in message
    assert "POST:/charlie" in message
    assert "Import the API file again" in message
    assert "send explicit answers for the group" in message
    assert await _state() == before
    assert await _audit_rows() == []

    confirmed = await ReviewService(_operator()).confirm_groups_as_suggested(
        _CONNECTOR_ID,
        {key: waiting[key].check for key in ("alpha", "bravo")},
        tenant_id=_TENANT,
    )
    assert confirmed.groups == {"alpha": 2, "bravo": 1}
    assert confirmed.ungrouped == 0


def test_the_refusal_for_unknown_delete_answers_counts_and_names_the_first_ten() -> None:
    facts = suggest_attributes(
        "POST", FloorMarks(credential=None, caller_address=False), deletes=None
    )
    suggested = [(f"POST:/op{index:02d}", facts) for index in range(12)]

    with pytest.raises(AttributesNotConfirmableError) as refused:
        refuse_unknown_deletes(suggested)

    message = str(refused.value)
    assert "whether 12 operations delete" in message
    assert "POST:/op09" in message
    assert "POST:/op10" not in message
    assert "and 2 more" in message


@pytest.mark.asyncio
async def test_no_ticked_group_is_refused() -> None:
    await _seed()

    with pytest.raises(AttributesNotConfirmableError, match="at least one line"):
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID, {}, tenant_id=_TENANT
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [PrincipalKind.AGENT, PrincipalKind.SERVICE, PrincipalKind.RUNNER])
async def test_an_agent_service_or_runner_login_is_refused(kind: PrincipalKind) -> None:
    await _seed()
    waiting = await _waiting()
    before = await _state()

    with pytest.raises(ConfirmNeedsPersonError):
        await ReviewService(_operator(kind=kind)).confirm_groups_as_suggested(
            _CONNECTOR_ID, {"alpha": waiting["alpha"].check}, tenant_id=_TENANT
        )

    assert await _state() == before


@pytest.mark.asyncio
async def test_an_operator_of_the_tenant_is_refused() -> None:
    await _seed()
    waiting = await _waiting()

    with pytest.raises(ConfirmNeedsTenantAdminError):
        await ReviewService(_operator(role=TenantRole.OPERATOR)).confirm_groups_as_suggested(
            _CONNECTOR_ID, {"alpha": waiting["alpha"].check}, tenant_id=_TENANT
        )


async def _hide_behind_a_missing_package(op_id: str) -> None:
    """Give the row *op_id* an owner package that is not installed."""
    async with get_sessionmaker()() as session, session.begin():
        row = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == op_id)
            )
        ).scalar_one()
        row.owner_package = "meho-connector-not-installed"


@pytest.mark.asyncio
async def test_the_table_and_the_list_read_leave_out_a_row_of_a_missing_package() -> None:
    await _seed()
    await _hide_behind_a_missing_package("POST:/charlie")

    waiting = await _waiting()
    async with get_sessionmaker()() as session:
        listed = await imported_counts(session, tenant_id=_TENANT, connector_id=_CONNECTOR_ID)

    assert sorted(waiting) == ["alpha", "bravo"]
    assert sorted(group.group_key for group in listed.groups) == ["alpha", "bravo"]
    for group in listed.groups:
        assert group.imported_op_count == waiting[group.group_key].imported_op_count
        assert group.enabled_op_count == waiting[group.group_key].enabled_op_count


@pytest.mark.asyncio
async def test_a_group_with_a_row_of_a_missing_package_stores_nothing() -> None:
    await _seed()
    await _hide_behind_a_missing_package("GET:/alpha/{id}")
    waiting = await _waiting()
    assert waiting["alpha"].imported_op_count == 1
    before = await _state()

    with pytest.raises(AttributesNotConfirmableError, match="group 'alpha': 1 operation of"):
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID,
            {key: group.check for key, group in waiting.items()},
            tenant_id=_TENANT,
        )

    assert await _state() == before
    assert await _audit_rows() == []
