# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What a policy file loosens (``loosening`` in the plan), and the connector names of its rules.

Each kind of loosening is planned with the real operations, rules and grants
in the database. A stricter file has no ``loosening``. A second tenant's
policy, grants and connectors never show.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from meho_backplane.connectors.policy.apply import plan_as_text
from meho_backplane.connectors.policy.apply_card import (
    SHORT_LIST_ITEMS,
    diff_as_read,
    with_short_lists,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, ServicePrincipalGrant, Target, TenantPolicy
from meho_backplane.policy.service import PolicyPlan, build_plan

from . import _agent_rules_helpers as a
from . import _install_limits_helpers as h
from ._grant_rows import seed_grant_row
from ._install_limits_helpers import embedding_fixture  # noqa: F401
from ._targets_helpers import _settings_env  # noqa: F401

TENANT = h.TENANT
OTHER = uuid.UUID("00000000-0000-4000-8000-00000000b504")
READ, WRITE, CONNECTOR = "inslim.vm.list", "inslim.vm.restart", "inslim-1.x"
_EMPTY = "policy: v1\ndescription: empty\n"

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
async def _operations(_settings_env: None, embedding: AsyncMock) -> None:  # noqa: F811
    await h.setup_ops(embedding)


async def _store(document: dict[str, Any], tenant_id: uuid.UUID = TENANT) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(TenantPolicy(tenant_id=tenant_id, document=document, set_by_sub="fixture"))


async def _plan(content: str, *, scope: Any = "tenant", **options: Any) -> PolicyPlan:
    async with get_sessionmaker()() as session:
        return await build_plan(
            session, scope=scope, tenant_id=TENANT, content=content.encode(), **options
        )


async def _loosening(content: str, **options: Any) -> list[dict[str, Any]]:
    plan = await _plan(content, **options)
    assert plan.mistakes == []
    assert plan.diff is not None
    items: list[dict[str, Any]] = plan.diff.get("loosening", [])
    assert not items or next(iter(plan.diff)) == "loosening"
    return items


def _rule(
    name: str, up_to: str, *connectors: str, caller: str = "personal_agent"
) -> dict[str, Any]:
    rule: dict[str, Any] = {"name": name, "caller": caller, "roles": ["Admin"], "up_to": up_to}
    return {**rule, "connectors": list(connectors)} if connectors else rule


def _file(**parts: Any) -> str:
    return json.dumps({"policy": "v1", **parts})


def _wait(op_id: str, approver: str = "Admin", preview: bool = False) -> dict[str, Any]:
    return {"op_id": op_id, "approver": approver, "preview": preview}


async def _target(name: str, tenant_id: uuid.UUID = TENANT) -> uuid.UUID:
    target_id = uuid.uuid4()
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            Target(
                id=target_id,
                tenant_id=tenant_id,
                name=name,
                aliases=[],
                product="inslim",
                host="inslim.example.test",
                port=443,
                auth_model="shared_service_account",
                vpn_required=False,
                extras={},
            )
        )
    return target_id


async def _grant(principal: str, tenant_id: uuid.UUID = TENANT, **fields: Any) -> uuid.UUID:
    return await seed_grant_row(
        model=ServicePrincipalGrant,
        tenant_id=tenant_id,
        principal_sub=principal,
        op_id=WRITE,
        connector_id=CONNECTOR,
        **fields,
    )


# --- The approvals part ---------------------------------------------------------------


async def test_a_removed_requirement_shows_with_every_call_it_lets_run() -> None:
    """A safe read that always waited runs for every role, also for a service agent."""
    await _store({"approvals": {"operations": [_wait(READ, "Platform Admin")]}})
    items = await _loosening(_EMPTY)
    assert [i["kind"] for i in items].count("approval_requirement_removed") == 1
    removed = items[0]
    assert (removed["kind"], removed["op_id"]) == ("approval_requirement_removed", READ)
    assert "a Platform Admin approves it" in removed["text"]
    for section in ("runs_at_once", "service_agent_runs_at_once"):
        assert [i["role"] for i in items if i["kind"] == section], items


@pytest.mark.parametrize(
    ("before", "after", "kind"),
    [
        ({"levels": {"dangerous": "Admin"}}, {}, "approver_role_lowered"),
        (
            {"levels": {"caution": "Platform Admin"}},
            {"levels": {"caution": "Admin"}},
            "approver_role_lowered",
        ),
        (
            {"operations": [_wait(WRITE, "Admin")]},
            {"operations": [_wait(WRITE, "Operator")]},
            "approver_role_lowered",
        ),
        (
            {"operations": [_wait(WRITE, "Admin", preview=True)]},
            {"operations": [_wait(WRITE, "Admin")]},
            "approval_preview_removed",
        ),
    ],
)
async def test_a_looser_approval_shows_and_the_way_back_does_not(
    before: dict[str, Any], after: dict[str, Any], kind: str
) -> None:
    await _store({"approvals": before})
    assert [i["kind"] for i in await _loosening(_file(description="x", approvals=after))] == [kind]
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(TenantPolicy.__table__.delete())
    await _store({"approvals": after} if after else {})
    plan = await _plan(_file(description="x", approvals=before))
    assert plan.diff is not None and "loosening" not in plan.diff


async def test_the_installs_requirement_still_holds_so_nothing_is_loosened() -> None:
    await h.store_install({"approvals": {"operations": [_wait(WRITE, "Admin")]}})
    await _store({"approvals": {"operations": [_wait(WRITE, "Admin")]}})
    assert await _loosening(_EMPTY) == []


async def test_a_stored_part_that_cannot_be_read_says_every_call_waits_today() -> None:
    await _store({"approvals": {"levels": {"dangerous": 42}}})
    items = await _loosening(_EMPTY)
    assert items[0]["kind"] == "policy_readable_again"
    assert "this tenant cannot be read" in items[0]["text"]
    assert any(i["kind"] == "runs_at_once" for i in items)


# --- The agent rules ------------------------------------------------------------------


async def test_a_removed_restriction_names_the_broader_rule_that_counts_now() -> None:
    await a.set_limit("dangerous")
    wide, strict = _rule("wide", "dangerous"), _rule("strict", "safe", CONNECTOR)
    await _store({"agents": [wide, strict]})
    items = await _loosening(_file(agents=[wide]))
    restriction = next(i for i in items if i["kind"] == "restriction_removed")
    assert restriction["connectors"] == [CONNECTOR]
    assert "stricter rule strict" in restriction["text"]
    assert "broader rule wide counts there" in restriction["text"]
    assert (restriction["before"], restriction["after"]) == ("safe", "dangerous")
    assert [(i["role"], i["count"]) for i in items if i["kind"] == "runs_at_once"] == [("Admin", 1)]


@pytest.mark.parametrize("caller", ["personal_agent", "service_agent"])
async def test_a_raised_rule_shows_for_its_kind_of_agent(caller: str) -> None:
    await h.store_install({"limits": {caller: "dangerous"}})
    await _store({"agents": [_rule("r", "safe", caller=caller)]})
    items = await _loosening(_file(agents=[_rule("r", "caution", caller=caller)]))
    section = "runs_at_once" if caller == "personal_agent" else "service_agent_runs_at_once"
    assert [i["kind"] for i in items] == ["agent_rule_loosened", section]
    assert items[0]["every_other_connector"] is True


async def test_a_stricter_file_loosens_nothing() -> None:
    await a.set_limit("dangerous")
    await _store({"agents": [_rule("r", "dangerous")]})
    new = [_rule("r", "caution"), _rule("s", "safe", CONNECTOR)]
    waits = {"operations": [_wait(WRITE)]}
    assert await _loosening(_file(agents=new, approvals=waits)) == []


async def test_an_install_file_shows_the_raised_limit_and_names_no_tenant() -> None:
    await a.set_limit("safe")
    await _store({"agents": [_rule("r", "caution")]}, OTHER)
    items = await _loosening("policy: v1\nlimits: {personal_agent: dangerous}\n", scope="install")
    assert [i["kind"] for i in items] == ["limit_raised", "tenants_not_listed"]
    assert str(OTHER) not in json.dumps(items)


# --- The standing grants --------------------------------------------------------------


async def test_a_grant_that_starts_to_cover_calls_shows() -> None:
    await _store({"approvals": {"operations": [_wait(WRITE)]}})
    on_target = await _grant("svc-a", target_id=await _target("node-1"))
    no_target = await _grant("svc-b")
    ended = datetime.now(UTC) - timedelta(days=1)
    await _grant("svc-revoked", revoked_at=ended)
    await _grant("svc-ended", expires_at=ended)
    await _grant("svc-other-tenant", OTHER)
    items = [i for i in await _loosening(_EMPTY) if i["kind"] == "standing_grant_exposed"]
    assert {i["grant_id"]: i["target"] for i in items} == {
        str(on_target): "node-1",
        str(no_target): None,
    }
    assert "svc-a" in items[0]["text"] and "on one target" in items[0]["text"]
    # An MCP answer gets the short form: a session kept to some targets sees no target name.
    short = with_short_lists({"diff": {"loosening": items}})["diff"]["loosening"]
    assert short["count"] == 2 and "node-1" not in json.dumps(short)


@pytest.mark.parametrize(
    ("role", "shows"), [("Operator", True), ("Admin", False), (None, False), ("nobody", False)]
)
async def test_a_lower_approver_exposes_the_grant_its_maker_could_not_approve(
    role: str | None, shows: bool
) -> None:
    """An Admin's grant covered the call before; a grant with no known role never covers one."""
    await _store({"approvals": {"levels": {"caution": "Admin"}}})
    grant_id = await _grant("svc-a")
    async with get_sessionmaker()() as session, session.begin():
        grant = await session.get(ServicePrincipalGrant, grant_id)
        assert grant is not None
        grant.creator_role = role
    kinds = [i["kind"] for i in await _loosening(_EMPTY)]
    assert ("standing_grant_exposed" in kinds) is shows


# --- The approval holds for the list the approver saw ----------------------------------


async def test_the_approved_plan_text_holds_the_loosening() -> None:
    await _store({"approvals": {"levels": {"dangerous": "Admin"}}})
    plan = vars(await _plan(_EMPTY))
    shorter = {**plan, "diff": {k: v for k, v in plan["diff"].items() if k != "loosening"}}
    assert plan_as_text(plan) != plan_as_text(shorter)
    assert plan_as_text(plan) == plan_as_text(json.loads(json.dumps(plan, default=str)))


async def test_a_check_without_a_diff_works_out_no_loosening() -> None:
    await _store({"approvals": {"levels": {"dangerous": "Admin"}}})
    plan = await _plan(_EMPTY, runs_at_once=False)
    assert plan.diff is not None and "loosening" not in plan.diff


async def test_the_short_form_counts_every_loosening() -> None:
    items = [{"kind": "limit_raised", "text": str(n)} for n in range(SHORT_LIST_ITEMS + 2)]
    short = diff_as_read({"loosening": items}, whole=False)["loosening"]
    assert (short["count"], len(short["items"]), short["more"]) == (len(items), 50, "2 more")
    assert diff_as_read({"loosening": items}, whole=True)["loosening"] == items


# --- Connector names -------------------------------------------------------------------


async def test_a_mistyped_connector_of_a_new_rule_is_refused_with_a_hint() -> None:
    plan = await _plan(_file(agents=[_rule("r", "safe", "inslm-1.x")]))
    (mistake,) = plan.mistakes
    assert "`agents[0].connectors` (`r`) names `inslm-1.x`" in mistake
    assert f"Did you mean `{CONNECTOR}`?" in mistake
    assert plan.diff is None


async def test_a_connector_of_another_tenant_is_unknown_and_not_named() -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                tenant_id=OTHER,
                product="theirs",
                version="1.x",
                impl_id="theirs",
                op_id="theirs.read",
                source_kind="typed",
                summary="Fixture operation.",
                description="Fixture operation.",
                parameter_schema={"type": "object"},
                safety_level="safe",
                is_enabled=True,
            )
        )
    for name in ("theirs-1.x", "their-1.x"):
        (mistake,) = (await _plan(_file(agents=[_rule("r", "safe", name)]))).mistakes
        assert f"names `{name}`" in mistake and "no such connector" in mistake
        assert "Did you mean `theirs" not in mistake


async def test_an_unknown_connector_of_a_stored_rule_is_a_warning() -> None:
    """The connector can be gone since: another change of the file must still go through."""
    await _store({"agents": [_rule("r", "safe", "gone-1.x")]})
    plan = await _plan(_file(description="x", agents=[_rule("r", "safe", "gone-1.x", CONNECTOR)]))
    assert plan.mistakes == []
    (warning,) = plan.warnings
    assert "`gone-1.x`" in warning and "does not count" in warning
    # The same name on a new rule is refused, next to the stored rule.
    both = [_rule("r", "safe", "gone-1.x"), _rule("new", "safe", "gone-1.x")]
    (mistake,) = (await _plan(_file(agents=both))).mistakes
    assert "`agents[1].connectors` (`new`)" in mistake


@pytest.mark.parametrize("stored", ["text", [7, {"name": "r", "connectors": "x"}], None])
async def test_stored_rules_of_a_wrong_shape_name_no_connector(stored: Any) -> None:
    await _store({"agents": stored})
    (mistake,) = (await _plan(_file(agents=[_rule("r", "safe", "x")]))).mistakes
    assert "no such connector" in mistake
