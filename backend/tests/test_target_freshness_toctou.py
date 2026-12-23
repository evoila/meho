# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Target freshness check: an edit in the decision-to-handler window stops the call.

Covers all three operation kinds:
1. A typed operation on a persisted target;
2. An ingested (generic) HTTP operation on a persisted target;
3. ``targets.probe`` (a declared-target-param operation).

When an Admin edits a target's product, connector, connection settings, or
high-risk mark (or deletes it) between the dispatcher's decision and the
handler running, the call is refused with ``target_changed``, nothing is sent
to the handler or vendor, and exactly one audit row is written. For an
unchanged target (including when a second tenant edits its own same-named
target), the answer is unchanged.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.adapters.http import HttpConnector
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.connectors.targets.ops import TARGETS_REGISTRY_CONNECTOR_ID
from meho_backplane.connectors.targets.probe import (
    TARGETS_PROBE_OP_ID,
    register_targets_probe_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, Target
from meho_backplane.operations import dispatch
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.operations._target_freshness import (
    TARGET_CHANGED_CODE,
    TARGET_CHANGED_MESSAGE,
)
from meho_backplane.operations.typed_register import register_typed_operation
from tests._targets_helpers import _insert_target

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000b140")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b141")
_CONNECTOR_ID = "toctou-demo-1.0"
_OP_TYPED = "toctou.item.read"
_OP_INGESTED = "GET:/api/v1/items"

_HANDLER_CALLS: list[str] = []
_PROBE_CALLS: list[str] = []


class _DemoHttpConnector(HttpConnector):
    product = "toctou"
    version = "1.0"
    impl_id = "toctou-demo"
    supported_version_range = ">=1.0"
    accepts_ingested_operations = True

    def base_url(self, target: Any) -> str:
        port = target.port or 443
        return f"https://{target.host}:{port}"

    async def auth_headers(self, target: Any, operator: Any = None) -> dict[str, str]:
        return {}

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        _PROBE_CALLS.append(str(target.id))
        return FingerprintResult(
            vendor="Example",
            product="toctou",
            version="1.0",
            reachable=True,
            probed_at=datetime.now(UTC),
            probe_method="mock",
        )

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:
        raise NotImplementedError


class _OtherConnector(Connector):
    product = "other"
    version = "1.0"
    impl_id = "other-vendor"
    supported_version_range = ">=1.0"

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        _PROBE_CALLS.append(f"other:{target.id}")
        return FingerprintResult(
            vendor="Other",
            product="other",
            version="1.0",
            reachable=True,
            probed_at=datetime.now(UTC),
            probe_method="mock",
        )

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:
        raise NotImplementedError


async def _typed_read_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    _HANDLER_CALLS.append(f"{target.id}:{target.product}:{target.host}")
    return {"ok": True, "host": target.host}


def _operator(tenant_id: uuid.UUID = _TENANT_A, *, agent: bool = False) -> Operator:
    return Operator(
        sub="agent-toctou" if agent else "op-toctou",
        name="TOCTOU Caller",
        email="toctou@example.test",
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.AGENT if agent else PrincipalKind.USER,
    )


@pytest.fixture(autouse=True)
def _reset_toctou_world(monkeypatch: pytest.MonkeyPatch) -> Any:
    from meho_backplane.settings import get_settings

    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://kc.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-operator")
    get_settings.cache_clear()
    _HANDLER_CALLS.clear()
    _PROBE_CALLS.clear()
    clear_registry()
    register_connector_v2(
        product="toctou", version="1.0", impl_id="toctou-demo", cls=_DemoHttpConnector
    )
    register_connector_v2(product="toctou", version="", impl_id="", cls=_DemoHttpConnector)
    register_connector_v2(
        product="other", version="1.0", impl_id="other-vendor", cls=_OtherConnector
    )
    register_connector_v2(product="other", version="", impl_id="", cls=_OtherConnector)
    yield
    _HANDLER_CALLS.clear()
    _PROBE_CALLS.clear()
    clear_registry()
    get_settings.cache_clear()


async def _seed_ops() -> None:
    await register_typed_operation(
        product="toctou",
        version="1.0",
        impl_id="toctou-demo",
        op_id=_OP_TYPED,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        handler=_typed_read_handler,
        group_key="items",
        when_to_use="Read demo items.",
        summary="Read demo items.",
        description="Read demo items.",
        parameter_schema={"type": "object", "properties": {}, "additionalProperties": False},
        response_schema={"type": "object"},
        tags=["demo"],
        safety_level="safe",
        requires_approval=False,
    )
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=None,
                product="toctou",
                version="1.0",
                impl_id="toctou-demo",
                op_id=_OP_INGESTED,
                source_kind="ingested",
                method="GET",
                path="/api/v1/items",
                handler_ref=None,
                summary="List demo items.",
                description="List demo items.",
                group_id=None,
                tags=["demo"],
                parameter_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                response_schema=None,
                llm_instructions=None,
                safety_level="safe",
                requires_approval=False,
                is_enabled=True,
                embedding=None,
                custom_description=None,
                custom_notes=None,
                effect="read",
                deletes=False,
                cannot_be_undone=False,
                runs_caller_code=False,
                turns_off_safeguard=False,
                interrupts_service=False,
                credential="none",
                changes_rights=False,
                caller_address=False,
                created_at=now,
                updated_at=now,
            )
        )
    await register_targets_probe_operation()


async def _load_target(tenant_id: uuid.UUID, target_id: uuid.UUID) -> Target:
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(Target).where(Target.id == target_id, Target.tenant_id == tenant_id)
            )
        ).scalar_one_or_none()
    assert row is not None
    return row


async def _mutate_target(target_id: uuid.UUID, **fields: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(update(Target).where(Target.id == target_id).values(**fields))


async def _audit_rows(op_id: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        all_rows = list((await session.execute(select(AuditLog))).scalars().all())
    return [row for row in all_rows if (row.payload or {}).get("op_id") == op_id]


@pytest.mark.parametrize(
    ("label", "changes"),
    [
        ("product_changed", {"product": "other", "preferred_impl_id": "other-vendor"}),
        ("host_changed", {"host": "evil.example.test", "connection_changed_at": datetime.now(UTC)}),
        ("high_risk_marked", {"high_risk": True, "high_risk_source": "admin"}),
        ("soft_deleted", {"deleted_at": datetime.now(UTC)}),
    ],
)
async def test_typed_op_refuses_when_target_changes_before_handler(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    changes: dict[str, Any],
) -> None:
    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name=f"typed-{label}",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )
    target = await _load_target(_TENANT_A, inserted.id)

    # Simulate an Admin editing the target right after Step 4 decides and before Step 6 runs.
    async def _edit_in_window(_target: Any) -> bool:
        await _mutate_target(inserted.id, **changes)
        return False

    monkeypatch.setattr(
        "meho_backplane.operations._dispatch.connector_step.forget_target_if_changed",
        _edit_in_window,
    )

    result = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id=_OP_TYPED,
        target=target,
        params={},
    )
    assert result.status == "denied", result
    assert result.extras.get("reason_code") == TARGET_CHANGED_CODE
    assert TARGET_CHANGED_MESSAGE in (result.error or "")
    assert _HANDLER_CALLS == []
    rows = await _audit_rows(_OP_TYPED)
    assert len(rows) == 1
    assert rows[0].payload.get("result_status") == "denied"


async def test_typed_op_succeeds_unchanged_even_when_second_tenant_edits_same_name() -> None:
    await _seed_ops()
    target_a = await _insert_target(
        tenant_id=_TENANT_A,
        name="shared-name",
        product="toctou",
        host="a.example.test",
        preferred_impl_id="toctou-demo",
    )
    target_b = await _insert_target(
        tenant_id=_TENANT_B,
        name="shared-name",
        product="toctou",
        host="b.example.test",
        preferred_impl_id="toctou-demo",
    )
    loaded_a = await _load_target(_TENANT_A, target_a.id)
    await _mutate_target(target_b.id, product="other", high_risk=True)

    result = await dispatch(
        operator=_operator(_TENANT_A),
        connector_id=_CONNECTOR_ID,
        op_id=_OP_TYPED,
        target=loaded_a,
        params={},
    )
    assert result.status == "ok", result
    assert result.result == {"ok": True, "host": "a.example.test"}
    assert len(_HANDLER_CALLS) == 1


async def test_ingested_op_refuses_when_target_changes_before_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name="ingested-target",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )
    target = await _load_target(_TENANT_A, inserted.id)

    async def _edit_in_window(_target: Any) -> bool:
        await _mutate_target(
            inserted.id,
            product="other",
            preferred_impl_id="other-vendor",
            host="other.example.test",
        )
        return False

    monkeypatch.setattr(
        "meho_backplane.operations._dispatch.connector_step.forget_target_if_changed",
        _edit_in_window,
    )

    with respx.mock(assert_all_called=False) as mock:
        route = mock.get("https://good.example.test:443/api/v1/items").mock(
            return_value=httpx.Response(200, json={"items": []})
        )
        result = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id=_OP_INGESTED,
            target=target,
            params={},
        )
    assert result.status == "denied", result
    assert result.extras.get("reason_code") == TARGET_CHANGED_CODE
    assert TARGET_CHANGED_MESSAGE in (result.error or "")
    assert not route.called
    rows = await _audit_rows(_OP_INGESTED)
    assert len(rows) == 1
    assert rows[0].payload.get("result_status") == "denied"


async def test_ingested_op_succeeds_when_target_is_unchanged() -> None:
    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name="ingested-unchanged",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )
    target = await _load_target(_TENANT_A, inserted.id)

    with respx.mock(assert_all_called=False) as mock:
        route = mock.get("https://good.example.test:443/api/v1/items").mock(
            return_value=httpx.Response(200, json={"items": ["a"]})
        )
        result = await dispatch(
            operator=_operator(),
            connector_id=_CONNECTOR_ID,
            op_id=_OP_INGESTED,
            target=target,
            params={},
        )
    assert result.status == "ok", result
    assert result.result == {"items": ["a"]}
    assert route.called


async def test_targets_probe_refuses_when_target_changes_in_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name="probe-target",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )

    async def _edit_in_window(_target: Any) -> bool:
        await _mutate_target(inserted.id, high_risk=True, high_risk_source="admin")
        return False

    monkeypatch.setattr(
        "meho_backplane.operations._dispatch.connector_step.forget_target_if_changed",
        _edit_in_window,
    )

    result = await dispatch(
        operator=_operator(),
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_PROBE_OP_ID,
        target=None,
        params={"name": "probe-target"},
    )
    assert result.status == "denied", result
    assert result.extras.get("reason_code") == TARGET_CHANGED_CODE
    assert TARGET_CHANGED_MESSAGE in (result.error or "")
    assert _PROBE_CALLS == []
    rows = await _audit_rows(TARGETS_PROBE_OP_ID)
    assert len(rows) == 1
    assert rows[0].payload.get("result_status") == "denied"


async def test_targets_probe_hides_target_when_it_leaves_connector_limit_in_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name="limited-target",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )

    async def _move_outside_limit(_target: Any) -> bool:
        await _mutate_target(inserted.id, product="other", preferred_impl_id="other-vendor")
        return False

    monkeypatch.setattr(
        "meho_backplane.operations._dispatch.connector_step.forget_target_if_changed",
        _move_outside_limit,
    )

    with connector_limit(frozenset({TARGETS_REGISTRY_CONNECTOR_ID, _CONNECTOR_ID})):
        result = await dispatch(
            operator=_operator(),
            connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
            op_id=TARGETS_PROBE_OP_ID,
            target=None,
            params={"name": "limited-target"},
        )
    assert result.status == "error", result
    assert result.extras.get("error_code") == "no_target"
    assert _PROBE_CALLS == []
    rows = await _audit_rows(TARGETS_PROBE_OP_ID)
    assert len(rows) == 1
    assert rows[0].target_id is None


async def test_targets_probe_refuses_when_target_changes_after_step5_before_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if an edit lands after Step 5's check and before targets_probe's DB read, refuse."""
    from meho_backplane.connectors.targets import probe as probe_mod

    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name="probe-late-edit",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )
    orig_row_of = probe_mod._row_of

    async def _row_of_after_edit(session: Any, op: Any, target: Any, name: str) -> Any:
        await _mutate_target(inserted.id, host="changed-late.example.test")
        return await orig_row_of(session, op, target, name)

    monkeypatch.setattr(probe_mod, "_row_of", _row_of_after_edit)
    result = await dispatch(
        operator=_operator(),
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_PROBE_OP_ID,
        target=None,
        params={"name": "probe-late-edit"},
    )
    assert result.status == "denied", result
    assert result.extras.get("reason_code") == TARGET_CHANGED_CODE
    assert TARGET_CHANGED_MESSAGE in (result.error or "")
    assert _PROBE_CALLS == []
    rows = await _audit_rows(TARGETS_PROBE_OP_ID)
    assert len(rows) == 1
    assert rows[0].payload.get("result_status") == "denied"


async def test_targets_probe_succeeds_when_target_is_unchanged() -> None:
    await _seed_ops()
    await _insert_target(
        tenant_id=_TENANT_A,
        name="probe-unchanged",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )
    result = await dispatch(
        operator=_operator(),
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_PROBE_OP_ID,
        target=None,
        params={"name": "probe-unchanged"},
    )
    assert result.status == "ok", result
    assert result.result["product"] == "toctou"
    assert len(_PROBE_CALLS) == 1


async def test_typed_op_with_recorded_host_override_allows_unchanged_and_catches_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meho_backplane.operations.approval_resume_checks import apply_recorded_host

    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name="host-override-target",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )
    target = await _load_target(_TENANT_A, inserted.id)
    apply_recorded_host(target, "per-call.example.test")

    ok = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id=_OP_TYPED,
        target=target,
        params={},
    )
    assert ok.status == "ok", ok

    async def _bump_conn_time(_target: Any) -> bool:
        await _mutate_target(
            inserted.id,
            fqdn="edited.example.test",
            connection_changed_at=datetime.now(UTC),
        )
        return False

    monkeypatch.setattr(
        "meho_backplane.operations._dispatch.connector_step.forget_target_if_changed",
        _bump_conn_time,
    )
    denied = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id=_OP_TYPED,
        target=target,
        params={},
    )
    assert denied.status == "denied", denied
    assert denied.extras.get("reason_code") == TARGET_CHANGED_CODE


async def test_target_freshness_db_error_returns_structured_audited_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name="db-err-target",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )
    target = await _load_target(_TENANT_A, inserted.id)

    async def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("target lookup database error")

    monkeypatch.setattr("meho_backplane.operations._target_freshness.resolve_target_by_id", _boom)

    result = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id=_OP_TYPED,
        target=target,
        params={},
    )
    assert result.status == "error", result
    assert result.extras.get("error_code") == "target_freshness_check_failed"
    assert _HANDLER_CALLS == []
    rows = await _audit_rows(_OP_TYPED)
    assert len(rows) == 1
    assert rows[0].payload.get("result_status") == "error"


async def test_targets_probe_gone_answer_db_error_returns_structured_audited_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_ops()
    inserted = await _insert_target(
        tenant_id=_TENANT_A,
        name="gone-err-target",
        product="toctou",
        host="good.example.test",
        preferred_impl_id="toctou-demo",
    )

    async def _delete_in_window(_target: Any) -> bool:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get(Target, inserted.id)
            assert row is not None
            await session.delete(row)
        return False

    async def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("gone_answer database error")

    monkeypatch.setattr(
        "meho_backplane.operations._dispatch.connector_step.forget_target_if_changed",
        _delete_in_window,
    )
    monkeypatch.setattr("meho_backplane.operations._dispatch.connector_step.gone_answer", _boom)

    result = await dispatch(
        operator=_operator(),
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_PROBE_OP_ID,
        target=None,
        params={"name": "gone-err-target"},
    )
    assert result.status == "error", result
    assert result.extras.get("error_code") == "target_freshness_check_failed"
    assert _PROBE_CALLS == []
    rows = await _audit_rows(TARGETS_PROBE_OP_ID)
    assert len(rows) == 1
    assert rows[0].payload.get("result_status") == "error"


async def test_recorded_host_override_affecting_high_risk_does_not_false_deny(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meho_backplane.operations.approval_resume_checks import apply_recorded_host
    from meho_backplane.settings import get_settings
    from meho_backplane.targets.high_risk import is_high_risk

    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://login.example.test/realms/meho")
    get_settings.cache_clear()
    try:
        register_connector_v2(
            cls=_DemoHttpConnector, product="keycloak", version="1.0", impl_id="keycloak-demo"
        )
        await register_typed_operation(
            product="keycloak",
            version="1.0",
            impl_id="keycloak-demo",
            op_id="keycloak.demo.read",
            effect="read",
            deletes=False,
            cannot_be_undone=False,
            runs_caller_code=False,
            turns_off_safeguard=False,
            interrupts_service=False,
            credential="none",
            changes_rights=False,
            caller_address=False,
            handler=_typed_read_handler,
            group_key="items",
            when_to_use="Read demo items.",
            summary="Read demo items.",
            description="Read demo items.",
            parameter_schema={"type": "object", "properties": {}, "additionalProperties": False},
            response_schema={"type": "object"},
            tags=["demo"],
            safety_level="safe",
            requires_approval=False,
        )
        inserted = await _insert_target(
            tenant_id=_TENANT_A,
            name="kc-override-target",
            product="keycloak",
            version="1.0",
            host="192.0.2.1",
            fqdn="stored.example.test",
            preferred_impl_id="keycloak-demo",
        )
        await _mutate_target(inserted.id, high_risk=False, high_risk_source="admin")
        target = await _load_target(_TENANT_A, inserted.id)
        apply_recorded_host(target, "login.example.test")
        assert is_high_risk(target) is True
        assert is_high_risk(await _load_target(_TENANT_A, inserted.id)) is False

        result = await dispatch(
            operator=_operator(),
            connector_id="keycloak-demo-1.0",
            op_id="keycloak.demo.read",
            target=target,
            params={},
        )
        assert result.status == "ok", result
    finally:
        get_settings.cache_clear()
