# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the tiered-triage investigator wiring (#2507).

Initiative #2416 (parent goal #221), Task #2507. Coverage:

* **Transition detection** -- the ``last_rollup_state`` memo compare-and-set,
  the worsening-transition matrix, and equality suppression.
* **Correlation** -- topology forward-closure + union-find grouping (with
  ``find_dependencies`` stubbed, since the recursive CTE is PG-only and the
  correlation *logic* is what this Task owns), determinism, and the
  ``NodeNotFoundError`` singleton fallback.
* **Events** -- one event per cause group; an agent starts only through an
  event trigger of the same tenant, and reads the Dashboard's own text.
* **Known noise** -- the stored finding of a cause sets ``known_noise``.
* **Containment** -- a crash never reaches the runner's persist path.
* **Diagnose-only** -- the module imports no operations dispatcher.

Agent starts are recorded by a stub, so no model is hit; the memory and DB
layers are real against the SQLite engine from :mod:`tests.conftest`.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

import meho_backplane.checks.investigate as inv
import meho_backplane.checks.notify as notify
from meho_backplane.agent.invocation import (
    reset_agent_invoker_for_testing,
)
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.checks.investigate import (
    investigate_on_transition,
    run_investigation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    CheckDashboard,
    CheckDashboardSensor,
    EventOutbox,
    ScheduledTrigger,
    Sensor,
    Tenant,
)
from meho_backplane.events.drain import run_one_drain_tick
from meho_backplane.memory.schemas import MemoryScope
from meho_backplane.memory.service import MemoryService
from meho_backplane.scheduler.credentials import _env_var_name_for
from meho_backplane.settings import get_settings
from meho_backplane.topology.query import TopologyNode
from meho_backplane.topology.resolvers import NodeNotFoundError
from meho_backplane.untrusted_text import BLOCK_END

_TENANT = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_OTHER_TENANT = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")

_ASSERTION: dict[str, Any] = {
    "select": {"path": "$.count"},
    "compare": {"type": "threshold", "op": "lt", "critical": 10},
}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the env :class:`Settings` requires so ``get_settings()`` constructs."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://kc.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("SENSOR_RUNNER_ENABLED", "false")
    # The finding-mail notifier pre-screens recipients against this floor
    # (#2764); allowlist the ``example.test`` domain these tests mail to.
    monkeypatch.setenv("MAIL_RECIPIENT_ALLOWLIST", "example.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_investigator() -> Iterator[None]:
    """Clear the invoker singleton + the in-flight task sets per test.

    ``_NOTIFICATIONS`` is cleared here too -- *cleared*, not drained: since
    #2721 a closed-loop run schedules a finding mail, and a task left in the
    module-global set would otherwise be visible to the next test's
    ``_await_pending_notifications()`` and its set assertions. Draining is the
    test's own job: every test that schedules a send awaits
    ``notify._await_pending_notifications()`` before asserting on the
    transport. This teardown is synchronous and runs after the function-scoped
    event loop is closed, so it can neither await the drain seam nor
    ``cancel()`` a straggler -- cancelling a pending task whose loop is closed
    raises ``RuntimeError: Event loop is closed``. Mirrors
    ``test_checks_notify._reset_notifications``.
    """
    yield
    reset_agent_invoker_for_testing(None)
    inv._INVESTIGATIONS.clear()
    notify._NOTIFICATIONS.clear()


# ---------------------------------------------------------------------------
# Seeding helpers
# ---------------------------------------------------------------------------


async def _seed_tenant(tenant_id: UUID = _TENANT) -> None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        if await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:6]}", name="Tenant"))
            await session.commit()


async def _seed_sensor(
    *,
    name: str,
    last_state: str = "critical",
    severity: str = "critical",
    for_seconds: int = 0,
    status: str = "active",
    tenant_id: UUID = _TENANT,
    target: dict[str, object] | None = None,
) -> UUID:
    """Insert an active Sensor whose projection folds to *last_state* on read."""
    now = datetime.now(UTC)
    sensor_id = uuid4()
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        session.add(
            Sensor(
                id=sensor_id,
                tenant_id=tenant_id,
                name=name,
                connector_id="vmware-rest-9.0",
                op_id="vmware.vm.list",
                target=target,
                params={},
                assertion=_ASSERTION,
                status=status,
                cadence_kind="interval",
                interval_seconds=60,
                cron_expr=None,
                timezone="UTC",
                next_fire_at=now + timedelta(seconds=60),
                severity=severity,
                for_seconds=for_seconds,
                last_state=last_state,
                last_value=None,
                last_evidence=None,
                last_evaluated_at=now - timedelta(seconds=30),
                state_since=now - timedelta(hours=1),
                identity_sub="__sensor__",
                created_by_sub="op-admin",
            )
        )
        await session.commit()
    return sensor_id


async def _seed_dashboard(
    *,
    name: str,
    sensor_ids: list[UUID],
    last_rollup_state: str | None = None,
    tenant_id: UUID = _TENANT,
) -> UUID:
    """Insert a Dashboard + memberships with an explicit memo state."""
    dashboard_id = uuid4()
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        session.add(
            CheckDashboard(
                id=dashboard_id,
                tenant_id=tenant_id,
                name=name,
                description=None,
                last_rollup_state=last_rollup_state,
                created_by_sub="op-admin",
            )
        )
        for sid in sensor_ids:
            session.add(CheckDashboardSensor(dashboard_id=dashboard_id, sensor_id=sid))
        await session.commit()
    return dashboard_id


async def _seed_definition(
    *,
    name: str = "checks-investigator",
    enabled: bool = True,
    tenant_id: UUID = _TENANT,
) -> None:
    await _seed_tenant(tenant_id)
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        session.add(
            AgentDefinition(
                tenant_id=tenant_id,
                name=name,
                identity_ref=f"agent:{name}",
                model_tier="standard",
                system_prompt="You investigate check dashboards.",
                toolset={},
                turn_budget=5,
                output_schema=None,
                enabled=enabled,
                created_by_sub="seed-admin",
            )
        )
        await session.commit()


async def _memo(dashboard_id: UUID) -> str | None:
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        row = await session.get(CheckDashboard, dashboard_id)
        assert row is not None
        return row.last_rollup_state


def _admin_operator(tenant_id: UUID = _TENANT) -> Operator:
    return Operator(
        sub="op-admin",
        name=None,
        email=None,
        raw_jwt="",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


def _node(kind: str, name: str, depth: int) -> TopologyNode:
    return TopologyNode(
        id=uuid4(),
        kind=kind,
        name=name,
        source="auto",
        properties={},
        depth=depth,
        via_edge_kind=None,
    )


def _member(
    name: str,
    *,
    target: dict[str, object] | None = None,
    effective: str = "critical",
    last_value: object = None,
    last_evidence: dict[str, object] | None = None,
) -> inv._MemberSnapshot:
    return inv._MemberSnapshot(
        sensor_id=uuid4(),
        name=name,
        connector_id="vmware-rest-9.0",
        op_id="vmware.vm.list",
        target=target,
        severity="critical",
        effective_state=effective,
        last_value=last_value,
        last_evidence=last_evidence,
    )


def _dash(
    *,
    name: str = "prod",
    prev: str = "ok",
    cur: str = "critical",
    investigator_prompt: str | None = None,
) -> inv._DashboardSnapshot:
    return inv._DashboardSnapshot(
        dashboard_id=uuid4(),
        name=name,
        previous_state=prev,
        current_state=cur,
        investigator_prompt=investigator_prompt,
    )


# ---------------------------------------------------------------------------
# Transition detection + memo
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_memo_maintained_and_equality_suppresses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Memo tracks the computed state; a second identical evaluation is a no-op."""
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    await _seed_tenant()
    sid = await _seed_sensor(name="crit", last_state="critical")
    dash = await _seed_dashboard(name="prod", sensor_ids=[sid], last_rollup_state=None)

    await investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
    assert await _memo(dash) == "critical"
    assert len(fired) == 1

    fired.clear()
    await investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
    assert await _memo(dash) == "critical"
    assert fired == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous", "last_state", "expected_current", "should_fire"),
    [
        pytest.param(None, "critical", "critical", True, id="null-to-critical-fires"),
        pytest.param("ok", "degraded", "degraded", True, id="ok-to-degraded-fires"),
        pytest.param("degraded", "critical", "critical", True, id="degraded-to-critical-fires"),
        pytest.param("critical", "degraded", "degraded", False, id="critical-to-degraded-no-fire"),
        pytest.param("ok", "ok", "ok", False, id="ok-to-ok-no-fire"),
    ],
)
async def test_transition_matrix(
    monkeypatch: pytest.MonkeyPatch,
    previous: str | None,
    last_state: str,
    expected_current: str,
    should_fire: bool,
) -> None:
    """The worsening-transition matrix fires only on a green->worse-non-green edge."""
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    await _seed_tenant()
    sid = await _seed_sensor(name="s", last_state=last_state)
    dash = await _seed_dashboard(name="d", sensor_ids=[sid], last_rollup_state=previous)

    await investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)

    assert await _memo(dash) == expected_current
    assert (len(fired) == 1) is should_fire


@pytest.mark.asyncio
async def test_concurrent_transitions_coalesce_to_one_investigation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two interleaved outcomes on one Dashboard schedule exactly one investigation.

    Regression for #2575: the memo transition is an atomic compare-and-swap, so
    two Sensor persists that land together (raced here via ``asyncio.gather``)
    coalesce -- exactly one caller wins the swap and schedules the investigation,
    and its member set covers **both** failing Sensors (correlated over the
    settled membership, not a partial pre-commit view).
    """
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="critical")
    await _seed_dashboard(name="prod", sensor_ids=[sid_a, sid_b], last_rollup_state=None)

    await asyncio.gather(
        investigate_on_transition(sensor_id=sid_a, tenant_id=_TENANT),
        investigate_on_transition(sensor_id=sid_b, tenant_id=_TENANT),
    )

    assert len(fired) == 1
    # The single investigation correlates over the full, settled member set.
    assert {m.name for m in fired[0]["members"]} == {"sensor-a", "sensor-b"}


@pytest.mark.asyncio
async def test_lost_swap_caller_does_not_reschedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller that already sees the transitioned memo makes no new claim.

    The sequential companion to the raced test: once the memo is `critical`, a
    later outcome on the same Dashboard reads `current == previous` and issues no
    compare-and-swap, so it neither re-fires nor rewrites the memo.
    """
    fired: list[dict[str, Any]] = []
    monkeypatch.setattr(inv, "_schedule_investigation", lambda **kw: fired.append(kw))
    await _seed_tenant()
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical")
    sid_b = await _seed_sensor(name="sensor-b", last_state="critical")
    dash = await _seed_dashboard(name="prod", sensor_ids=[sid_a, sid_b], last_rollup_state=None)

    await investigate_on_transition(sensor_id=sid_a, tenant_id=_TENANT)
    assert len(fired) == 1
    assert await _memo(dash) == "critical"

    fired.clear()
    await investigate_on_transition(sensor_id=sid_b, tenant_id=_TENANT)
    assert fired == []
    assert await _memo(dash) == "critical"


# ---------------------------------------------------------------------------
# Correlation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_correlation_two_groups_and_determinism(monkeypatch: pytest.MonkeyPatch) -> None:
    """A + B share a dependency node, C does not -> two groups; keys deterministic."""
    a = _member("a", target={"name": "anchor-a"})
    b = _member("b", target={"name": "anchor-b"})
    c = _member("c", target={"name": "anchor-c"})

    closures = {
        "anchor-a": [_node("target", "anchor-a", 0), _node("datastore", "shared", 1)],
        "anchor-b": [_node("target", "anchor-b", 0), _node("datastore", "shared", 1)],
        "anchor-c": [_node("target", "anchor-c", 0), _node("datastore", "other", 1)],
    }

    async def _fake_deps(operator: Operator, name: str, *, kind: str | None = None, **_: Any):
        return closures[name]

    monkeypatch.setattr(inv, "find_dependencies", _fake_deps)
    operator = _admin_operator()

    groups = await inv._correlate(operator, [a, b, c])
    assert len(groups) == 2
    grouped_names = {frozenset(m.name for m in g.members) for g in groups}
    assert grouped_names == {frozenset({"a", "b"}), frozenset({"c"})}

    keys_first = [g.key for g in groups]
    keys_second = [g.key for g in await inv._correlate(operator, [a, b, c])]
    assert keys_first == keys_second
    # The A+B group is keyed on the deepest shared node, with a digest of the
    # (kind, name) identity appended so slug-colliding causes stay distinct.
    ab_group = next(g for g in groups if {m.name for m in g.members} == {"a", "b"})
    assert ab_group.key == f"datastore-shared-{inv._identity_digest('datastore', 'shared')}"


@pytest.mark.asyncio
async def test_correlation_untracked_anchor_is_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """A member whose anchor raises NodeNotFoundError is keyed on its own slug."""
    m = _member("lonely-vm", target={"name": "untracked"})

    async def _fake_deps(operator: Operator, name: str, *, kind: str | None = None, **_: Any):
        raise NodeNotFoundError(name)

    monkeypatch.setattr(inv, "find_dependencies", _fake_deps)

    groups = await inv._correlate(_admin_operator(), [m])
    assert len(groups) == 1
    assert groups[0].key == inv._sensor_group_key(m)


def test_slug_colliding_identities_get_distinct_keys() -> None:
    """Slug-lossy identities must not share a suppression/work key: the identity
    digest disambiguates causes that ``_slugify`` collapses to the same string."""
    # `prod/db` and `prod db` both slugify to `prod-db`; names made only of
    # out-of-alphabet characters both collapse to the `node` fallback -- the
    # digest keeps all of them distinct.
    assert inv._slugify("prod/db") == inv._slugify("prod db")
    assert inv._slugify("///") == inv._slugify("@@@") == "node"
    assert inv._identity_digest("host", "prod/db") != inv._identity_digest("host", "prod db")
    assert inv._identity_digest("host", "///") != inv._identity_digest("host", "@@@")
    # Stable across calls (deterministic keys).
    assert inv._identity_digest("host", "prod/db") == inv._identity_digest("host", "prod/db")


# ---------------------------------------------------------------------------
# Invocation path
# ---------------------------------------------------------------------------


async def _seed_event_trigger(
    agent_name: str,
    *,
    status: str = "active",
    kind: str = "event",
    tenant_id: UUID = _TENANT,
) -> None:
    """Insert one trigger for the agent with this name (its definition must exist)."""
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        definition = (
            await session.execute(
                select(AgentDefinition).where(
                    AgentDefinition.tenant_id == tenant_id, AgentDefinition.name == agent_name
                )
            )
        ).scalar_one()
        session.add(
            ScheduledTrigger(
                id=uuid4(),
                tenant_id=tenant_id,
                agent_definition_id=definition.id,
                kind=kind,
                cron_expr="*/5 * * * *" if kind == "cron" else None,
                timezone="UTC",
                fire_at=None,
                event_filter={"event": "check.dashboard.changed"} if kind == "event" else None,
                next_fire_at=datetime.now(UTC) + timedelta(hours=1) if kind == "cron" else None,
                status=status,
                in_flight_policy="fail_into_audit",
                inputs=None,
                identity_sub="__scheduler__",
                created_by_sub="seed-admin",
            )
        )
        await session.commit()


# ---------------------------------------------------------------------------
# Events: the only way a Dashboard change reaches an agent
# ---------------------------------------------------------------------------


class _RecordingInvoker:
    """Records each agent start; it never runs a model."""

    def __init__(self) -> None:
        self.calls: list[SimpleNamespace] = []

    async def run_scheduled(self, name: str, inputs: str, **kwargs: Any) -> Any:
        self.calls.append(SimpleNamespace(name=name, inputs=inputs, **kwargs))
        return SimpleNamespace(run_id=uuid4(), status="succeeded")


@pytest.fixture
def invoker(monkeypatch: pytest.MonkeyPatch) -> _RecordingInvoker:
    """One recorder for both a direct start and a start through the event drain."""

    # A real secret in the environment, so a start is stopped only by the code
    # under test, never by a missing login.
    for name in ("checks-investigator", "my-investigator"):
        monkeypatch.setenv(_env_var_name_for(f"agent:{name}", _TENANT), "test-secret")
    monkeypatch.setenv(_env_var_name_for("agent:other-investigator", _OTHER_TENANT), "test-secret")
    recorder = _RecordingInvoker()
    reset_agent_invoker_for_testing(recorder)  # type: ignore[arg-type]
    return recorder


async def _events(tenant_id: UUID = _TENANT) -> list[dict[str, Any]]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(EventOutbox)
            .where(
                EventOutbox.tenant_id == tenant_id,
                EventOutbox.event_kind == "check.dashboard.changed",
            )
            .order_by(EventOutbox.event_id)
        )
        return [row.payload for row in rows.scalars()]


def _share_one_cause(monkeypatch: pytest.MonkeyPatch) -> str:
    """Give every anchor the same datastore; return the group key of that cause."""
    shared = _node("datastore", "shared", 1)

    async def _fake_deps(operator: Operator, name: str, *, kind: str | None = None, **_: Any):
        return [_node("target", name, 0), shared]

    monkeypatch.setattr(inv, "find_dependencies", _fake_deps)
    return f"datastore-shared-{inv._identity_digest('datastore', 'shared')}"


async def _turn_critical(*sensors: str, prompt: str | None = None) -> None:
    """Report one failing result for a stored Dashboard of these Sensors."""
    ids = [
        await _seed_sensor(name=name, last_state="critical", target={"name": f"anchor-{name}"})
        for name in sensors
    ]
    dashboard_id = await _seed_dashboard(name="prod", sensor_ids=ids, last_rollup_state="ok")
    async with get_sessionmaker()() as session:
        dashboard = await session.get(CheckDashboard, dashboard_id)
        assert dashboard is not None
        dashboard.investigator_prompt = prompt
        await session.commit()
    await investigate_on_transition(sensor_id=ids[0], tenant_id=_TENANT)
    await inv._await_pending_investigations()


async def _store_noise(slug: str, *, re_escalate: bool, tenant_id: UUID = _TENANT) -> None:
    await MemoryService().remember(
        _admin_operator(tenant_id),
        MemoryScope.TENANT,
        "verdict: benign\n",
        slug=slug,
        metadata={"source": "checks-investigator", "re_escalate": re_escalate},
    )


@pytest.mark.asyncio
async def test_no_dashboard_publishes_nothing() -> None:
    """A Sensor in no Dashboard produces no work (the runner-tick common case)."""
    await _seed_tenant()
    sid = await _seed_sensor(name="lonely", last_state="critical")
    await investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
    await inv._await_pending_investigations()
    assert await _events() == []


@pytest.mark.asyncio
async def test_concurrent_transitions_publish_one_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two results at once with one shared cause give one event (#2575)."""
    await _seed_tenant()
    group_key = _share_one_cause(monkeypatch)
    sid_a = await _seed_sensor(name="sensor-a", last_state="critical", target={"name": "anchor-a"})
    sid_b = await _seed_sensor(name="sensor-b", last_state="critical", target={"name": "anchor-b"})
    await _seed_dashboard(name="prod", sensor_ids=[sid_a, sid_b], last_rollup_state=None)

    await asyncio.gather(
        investigate_on_transition(sensor_id=sid_a, tenant_id=_TENANT),
        investigate_on_transition(sensor_id=sid_b, tenant_id=_TENANT),
    )
    await inv._await_pending_investigations()

    (event,) = await _events()
    assert event["cause_group"]["key"] == group_key
    assert {m["name"] for m in event["cause_group"]["members"]} == {"sensor-a", "sensor-b"}


@pytest.mark.asyncio
async def test_an_agent_with_the_old_name_and_no_trigger_is_not_started(
    invoker: _RecordingInvoker,
) -> None:
    """The agent name ``checks-investigator`` has no special meaning.

    An enabled agent with that name used to start by itself. The change is
    still published, and with no trigger no agent starts.
    """
    await _seed_definition(name="checks-investigator")

    await _turn_critical("solo")
    assert len(await _events()) == 1
    assert await run_one_drain_tick(invoker=invoker) == 1  # type: ignore[arg-type]

    assert invoker.calls == []


@pytest.mark.asyncio
async def test_a_trigger_starts_the_agent_once_with_the_dashboards_text(
    invoker: _RecordingInvoker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One cause, one start; the agent reads the Dashboard's own text."""
    await _seed_definition(name="my-investigator")
    await _seed_event_trigger("my-investigator")
    _share_one_cause(monkeypatch)
    prompt = "Ask the SAN team before paging anyone."

    await _turn_critical("a", "b", "c", prompt=prompt)
    await run_one_drain_tick(invoker=invoker)  # type: ignore[arg-type]

    (call,) = invoker.calls
    assert call.name == "my-investigator"
    assert call.inputs.index(BLOCK_END) < call.inputs.index(prompt)
    assert "op: vmware-rest-9.0 vmware.vm.list" in call.inputs


@pytest.mark.asyncio
async def test_a_trigger_of_another_tenant_starts_nothing(invoker: _RecordingInvoker) -> None:
    """The change of one tenant starts no agent, and shows no text, in another tenant."""
    await _seed_tenant()
    await _seed_definition(name="other-investigator", tenant_id=_OTHER_TENANT)
    await _seed_event_trigger("other-investigator", tenant_id=_OTHER_TENANT)

    await run_investigation(
        tenant_id=_TENANT,
        dashboard=_dash(investigator_prompt="Tenant A text."),
        members=[_member("solo")],
    )
    await run_one_drain_tick(invoker=invoker)  # type: ignore[arg-type]

    assert invoker.calls == []
    assert await _events(_OTHER_TENANT) == []


# ---------------------------------------------------------------------------
# Known noise
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("re_escalate", [False, True])
async def test_known_noise_follows_the_stored_finding(re_escalate: bool) -> None:
    await _seed_tenant()
    member = _member("solo")
    await _store_noise(f"checks-noise-{inv._sensor_group_key(member)}", re_escalate=re_escalate)

    await run_investigation(tenant_id=_TENANT, dashboard=_dash(), members=[member])

    (event,) = await _events()
    assert event["known_noise"] is not re_escalate


@pytest.mark.asyncio
async def test_known_noise_of_another_tenant_does_not_count() -> None:
    await _seed_tenant()
    await _seed_tenant(_OTHER_TENANT)
    member = _member("solo")
    slug = f"checks-noise-{inv._sensor_group_key(member)}"
    await _store_noise(slug, re_escalate=False, tenant_id=_OTHER_TENANT)

    await run_investigation(tenant_id=_TENANT, dashboard=_dash(), members=[member])

    (event,) = await _events()
    assert event["known_noise"] is False


@pytest.mark.asyncio
async def test_known_noise_exact_lookup_survives_substring_collisions() -> None:
    """Many entries whose slug contains the key do not hide the exact entry."""
    await _seed_tenant()
    member = _member("solo")
    exact_slug = f"checks-noise-{inv._sensor_group_key(member)}"
    await _store_noise(exact_slug, re_escalate=False)
    for i in range(30):
        await _store_noise(f"{exact_slug}-decoy-{i:02d}", re_escalate=True)

    await run_investigation(tenant_id=_TENANT, dashboard=_dash(), members=[member])

    (event,) = await _events()
    assert event["known_noise"] is True


# ---------------------------------------------------------------------------
# Containment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_crash_is_contained_and_the_memo_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed noise lookup never reaches the caller and never reads as "no noise"."""

    async def _boom(*_: object) -> bool:
        raise RuntimeError("memory down")

    monkeypatch.setattr(inv, "_is_suppressed", _boom)
    await _seed_tenant()
    sid = await _seed_sensor(name="crit", last_state="critical")
    dash = await _seed_dashboard(name="prod", sensor_ids=[sid], last_rollup_state="ok")

    with capture_logs() as logs:
        await investigate_on_transition(sensor_id=sid, tenant_id=_TENANT)
        await inv._await_pending_investigations()

    assert await _memo(dash) == "critical"
    assert any(e["event"] == "checks_investigation_failed" for e in logs)
    assert await _events() == []


# ---------------------------------------------------------------------------
# The checks code starts no agent
# ---------------------------------------------------------------------------


def test_no_checks_module_starts_an_agent() -> None:
    """No file under ``checks/`` can reach the agent start (the trigger does it)."""
    checks_dir = Path(inspect.getfile(inv)).parent
    modules = sorted(checks_dir.rglob("*.py"))
    assert len(modules) > 10
    for module in modules:
        text = module.read_text(encoding="utf-8")
        assert "run_scheduled(" not in text, module.name
        assert "get_agent_invoker" not in text, module.name


# ---------------------------------------------------------------------------
# Diagnose-only + settings guards
# ---------------------------------------------------------------------------


def test_module_never_imports_operations_dispatcher() -> None:
    """The CRUX security property: this wiring imports no execution seam."""
    source = inspect.getsource(inv)
    assert "operations.dispatcher" not in source
    assert "import dispatch" not in source


def test_investigator_gets_no_mail_tool() -> None:
    """#2721's binding contract: the wrapper mails, the agent has no mail tool.

    The finding email must not be reachable by *widening the agent surface*.
    This module may import the checks notifier (a deterministic wrapper
    seam); no agent toolset may gain a mail capability.
    """
    toolset_dir = Path(inspect.getfile(inv)).parent.parent / "agent"
    for module in sorted(toolset_dir.glob("toolset*.py")):
        assert "mail" not in module.read_text(), (
            f"{module.name} must not expose a mail capability to agents; "
            "ad-hoc agent email goes through call_operation on the mail connector"
        )
