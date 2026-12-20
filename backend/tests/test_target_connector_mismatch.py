# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A connector-bound op called on a target of another kind (#5948).

``dispatch`` refuses it with ``target_connector_mismatch`` right after the
target check, before the policy gate and any wait for approval, and writes
one audit row. ``preview_dispatch`` gives the same answer without an audit
row, and in the same place: before the version check of a multi-step
operation and before the check that runs before the wait for approval. A
handler on a base class, or a subclass instance of the handler's class,
still runs. The ``target_required`` and ``no_connector`` answers do not
change.

The connectors, the products and the targets here are made up.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, EndpointDescriptor
from meho_backplane.operations import dispatch, register_typed_operation, reset_dispatcher_caches
from meho_backplane.operations._audit import policy_rule_var
from meho_backplane.operations._park_check import register_park_check
from meho_backplane.operations._preview import PreviewContext
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations._target_connector_match import (
    TARGET_CONNECTOR_MISMATCH,
    target_connector_mismatch,
)
from meho_backplane.operations.composite import composite_depth_var
from meho_backplane.policy.stamp import RuleStamp
from meho_backplane.settings import get_settings

_TENANT = UUID("00000000-0000-0000-0000-00000000c5c5")

#: The handlers that ran, so a test can prove a refused call ran nothing.
_RUNS: list[str] = []


class _ShellBase(Connector):
    """Made-up base class shared by the two shell connectors."""

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError

    async def uptime(self, target: Any, params: dict[str, Any]) -> dict[str, Any]:
        del target, params
        _RUNS.append(f"{type(self).__name__}.uptime")
        return {"uptime_s": 1}


class _HostConnector(_ShellBase):
    product = "hostos"
    version = "1.0"
    impl_id = "hostos-ssh"
    composite_supported_version_range = ">=1.0,<2.0"

    async def about(self, target: Any, params: dict[str, Any]) -> dict[str, Any]:
        del target, params
        _RUNS.append(f"{type(self).__name__}.about")
        return {"kind": "hostos"}

    async def restart_all(
        self, operator: Operator, target: Any, params: dict[str, Any], dispatch_child: Any
    ) -> dict[str, Any]:
        """A multi-step operation of the host connector. Runs no step."""
        del operator, target, params, dispatch_child
        _RUNS.append(f"{type(self).__name__}.restart_all")
        return {"restarted": 0}


class _ClusterConnector(_ShellBase):
    product = "clusteros"
    version = "1.0"
    impl_id = "clusteros-ssh"


class _SeededHostConnector(_HostConnector):
    """The test-seeding pattern: a subclass registered under the parent's key."""


class _HostAgentConnector(_ShellBase):
    """A second connector of the same product, picked by ``preferred_impl_id``."""

    product = "hostos"
    version = "1.0"
    impl_id = "hostos-agent"


async def _module_level_op(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    del target, params
    _RUNS.append("module_level_op")
    return {"ok": True}


class _Target:
    def __init__(self, product: str, *, preferred_impl_id: str | None = None) -> None:
        self.id = uuid.uuid4()
        self.tenant_id = _TENANT
        self.name = f"{product}-target-a"
        self.host = f"{product}-a.example.invalid"
        self.port = 22
        self.auth_model = "shared_service_account"
        self.product = product
        self.preferred_impl_id = preferred_impl_id
        self.fingerprint = None
        self.version = None


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _registry() -> Iterator[None]:
    reset_dispatcher_caches()
    clear_registry()
    _RUNS.clear()
    register_connector_v2(product="hostos", version="1.0", impl_id="hostos-ssh", cls=_HostConnector)
    register_connector_v2(
        product="clusteros", version="1.0", impl_id="clusteros-ssh", cls=_ClusterConnector
    )
    yield
    reset_dispatcher_caches()
    clear_registry()
    _RUNS.clear()


def _operator() -> Operator:
    return Operator(
        sub="op-mismatch",
        name="Mismatch Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )


async def _register(op_id: str, handler: Any, *, requires_approval: bool = False) -> None:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await register_typed_operation(
        product="hostos",
        version="1.0",
        impl_id="hostos-ssh",
        op_id=op_id,
        handler=handler,
        summary=f"{op_id} summary.",
        description=f"{op_id} description.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level="caution" if requires_approval else "safe",
        requires_approval=requires_approval,
        embedding_service=embedding,
    )


async def _add_composite(op_id: str) -> None:
    """Store a multi-step operation whose handler is a method of the host connector."""
    now = datetime.now(UTC)
    async with get_sessionmaker()() as s:
        s.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=None,
                product="hostos",
                version="1.0",
                impl_id="hostos-ssh",
                op_id=op_id,
                source_kind="composite",
                method=None,
                path=None,
                handler_ref=f"{__name__}._HostConnector.restart_all",
                summary=f"{op_id} summary.",
                description=f"{op_id} description.",
                tags=[],
                parameter_schema={"type": "object"},
                response_schema=None,
                llm_instructions=None,
                safety_level="safe",
                requires_approval=False,
                is_enabled=True,
                embedding=[0.1] * 384,
                custom_description=None,
                custom_notes=None,
                created_at=now,
                updated_at=now,
            )
        )
        await s.commit()


async def _always_refuse(ctx: PreviewContext) -> str | None:
    """A check before the wait for approval that refuses every call."""
    del ctx
    return "param 'password' is a secret; give it as a reference, not as a plain value"


async def _call(op_id: str, target: Any, params: dict[str, Any] | None = None) -> Any:
    return await dispatch(
        operator=_operator(),
        connector_id="hostos-ssh-1.0",
        op_id=op_id,
        target=target,
        params=params or {},
    )


async def _preview(op_id: str, target: Any, params: dict[str, Any] | None = None) -> Any:
    return await preview_dispatch(
        operator=_operator(),
        connector_id="hostos-ssh-1.0",
        op_id=op_id,
        target=target,
        params=params or {},
    )


async def _audit_statuses(op_id: str) -> list[Any]:
    async with get_sessionmaker()() as s:
        rows = (await s.execute(select(AuditLog).where(AuditLog.path == op_id))).scalars().all()
    return [row.payload.get("result_status") for row in rows]


async def _approval_rows() -> int:
    async with get_sessionmaker()() as s:
        rows = (
            (await s.execute(select(ApprovalRequest).where(ApprovalRequest.tenant_id == _TENANT)))
            .scalars()
            .all()
        )
    return len(rows)


@pytest.mark.asyncio
async def test_host_op_on_cluster_target_is_refused_with_a_clear_message() -> None:
    await _register("hostos.about", _HostConnector.about)
    result = await _call("hostos.about", _Target("clusteros"))
    assert result.status == "error"
    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert result.extras["target_product"] == "clusteros"
    assert result.extras["operation_product"] == "hostos"
    assert result.extras["target_connector_id"] == "clusteros-ssh-1.0"
    assert result.extras["operation_connector_id"] == "hostos-ssh-1.0"
    assert result.error is not None
    assert result.error.startswith(f"{TARGET_CONNECTOR_MISMATCH}: ")
    assert "is of kind clusteros" in result.error
    assert "needs a target of kind hostos" in result.error
    assert "still unbound" not in result.error
    assert _RUNS == []
    assert await _audit_statuses("hostos.about") == [TARGET_CONNECTOR_MISMATCH]
    assert result.audit_id is not None


@pytest.mark.asyncio
async def test_refused_step_does_not_write_the_parent_rule() -> None:
    """#6044: a step refused before its own policy gate names no policy rule.

    The parent's rule is bound while the step runs. The step's audit row
    must not take it, and the parent gets its rule back after the step.
    """
    await _register("hostos.about", _HostConnector.about)
    parent_rule = RuleStamp(source="default", rule_id="person.safe", text="a safe call runs")
    rule_token = policy_rule_var.set(parent_rule)
    depth_token = composite_depth_var.set(1)
    try:
        result = await _call("hostos.about", _Target("clusteros"))
        assert policy_rule_var.get() is parent_rule
    finally:
        composite_depth_var.reset(depth_token)
        policy_rule_var.reset(rule_token)

    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    async with get_sessionmaker()() as s:
        row = (
            await s.execute(select(AuditLog).where(AuditLog.path == "hostos.about"))
        ).scalar_one()
    assert (row.policy_rule, row.policy_version) == (None, None)


@pytest.mark.asyncio
async def test_write_that_needs_approval_is_refused_before_any_wait() -> None:
    await _register("hostos.reboot", _HostConnector.about, requires_approval=True)
    result = await _call("hostos.reboot", _Target("clusteros"))
    assert result.status == "error"
    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert await _approval_rows() == 0
    assert _RUNS == []


@pytest.mark.asyncio
async def test_approved_resume_gets_the_same_refusal() -> None:
    await _register("hostos.reboot", _HostConnector.about, requires_approval=True)
    result = await dispatch(
        operator=_operator(),
        connector_id="hostos-ssh-1.0",
        op_id="hostos.reboot",
        target=_Target("clusteros"),
        params={},
        _approved=True,
    )
    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert _RUNS == []


@pytest.mark.asyncio
async def test_matching_target_still_runs() -> None:
    await _register("hostos.about", _HostConnector.about)
    result = await _call("hostos.about", _Target("hostos"))
    assert result.status == "ok", result.error
    assert _RUNS == ["_HostConnector.about"]


@pytest.mark.asyncio
async def test_handler_on_a_base_class_runs_on_each_subclass() -> None:
    await _register("hostos.uptime", _HostConnector.uptime)
    result = await _call("hostos.uptime", _Target("clusteros"))
    assert result.status == "ok", result.error
    assert _RUNS == ["_ClusterConnector.uptime"]


@pytest.mark.asyncio
async def test_subclass_instance_under_the_parent_key_still_runs() -> None:
    clear_registry()
    register_connector_v2(
        product="hostos", version="1.0", impl_id="hostos-ssh", cls=_SeededHostConnector
    )
    await _register("hostos.about", _HostConnector.about)
    result = await _call("hostos.about", _Target("hostos"))
    assert result.status == "ok", result.error
    assert _RUNS == ["_SeededHostConnector.about"]


@pytest.mark.asyncio
async def test_other_connector_of_the_same_product_names_both_connectors() -> None:
    register_connector_v2(
        product="hostos", version="1.0", impl_id="hostos-agent", cls=_HostAgentConnector
    )
    await _register("hostos.about", _HostConnector.about)
    result = await _call("hostos.about", _Target("hostos", preferred_impl_id="hostos-agent"))
    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert result.extras["target_connector_id"] == "hostos-agent-1.0"
    assert result.error is not None
    assert "runs on connector hostos-agent-1.0" in result.error
    assert "preferred_impl_id to hostos-ssh" in result.error
    assert _RUNS == []


class _RangedHostConnector(_HostConnector):
    """The host connector with a version range that leaves out version 1.0."""

    supported_version_range = ">=2.0,<3.0"


@pytest.mark.asyncio
@pytest.mark.parametrize("preferred", ["hostos-ssh", "hostos-ssh-1.0"])
async def test_preferred_connector_out_of_range_names_the_range(preferred: str) -> None:
    clear_registry()
    register_connector_v2(
        product="hostos", version="1.0", impl_id="hostos-ssh", cls=_RangedHostConnector
    )
    register_connector_v2(
        product="hostos", version="1.0", impl_id="hostos-agent", cls=_HostAgentConnector
    )
    await _register("hostos.about", _HostConnector.about)
    target = _Target("hostos", preferred_impl_id=preferred)
    target.version = "1.0"
    result = await _call("hostos.about", target)
    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert result.error is not None
    assert "version 1.0 is outside that connector's range >=2.0,<3.0" in result.error
    assert "Set the target's version to one inside >=2.0,<3.0" in result.error
    assert "Set the target's preferred_impl_id" not in result.error
    assert _RUNS == []


class _WideRangedHostConnector(_HostConnector):
    """The host connector with a wider range that includes version 1.5."""

    supported_version_range = ">=1.0,<3.0"


class _NarrowHostAgentConnector(_HostAgentConnector):
    """The agent connector with a narrower range that beats wider/unbounded connectors for 1.5."""

    supported_version_range = ">=1.0,<2.0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host_cls",
    [_HostConnector, _WideRangedHostConnector],
    ids=["no-range", "in-range-beaten-by-narrower"],
)
async def test_preferred_connector_without_range_or_in_range_keeps_usual_advice(
    host_cls: type[_HostConnector],
) -> None:
    clear_registry()
    register_connector_v2(product="hostos", version="1.0", impl_id="hostos-ssh", cls=host_cls)
    register_connector_v2(
        product="hostos", version="1.0", impl_id="hostos-agent", cls=_NarrowHostAgentConnector
    )
    await _register("hostos.about", _HostConnector.about)
    target = _Target("hostos", preferred_impl_id="hostos-ssh")
    target.version = "1.5"
    result = await _call("hostos.about", target)
    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert result.error is not None
    assert "outside that connector's range" not in result.error
    assert _RUNS == []


@pytest.mark.asyncio
async def test_no_target_answer_does_not_change() -> None:
    await _register("hostos.about", _HostConnector.about)
    result = await _call("hostos.about", None)
    assert result.extras["error_code"] == "target_required"


@pytest.mark.asyncio
async def test_no_connector_answer_does_not_change() -> None:
    await _register("hostos.about", _HostConnector.about)
    result = await _call("hostos.about", _Target("unknownos"))
    assert result.extras["error_code"] == "no_connector"
    assert _RUNS == []


@pytest.mark.asyncio
async def test_module_level_handler_is_never_refused() -> None:
    await _register("hostos.module_op", _module_level_op)
    result = await _call("hostos.module_op", _Target("clusteros"))
    assert result.status == "ok", result.error
    assert _RUNS == ["module_level_op"]


@pytest.mark.asyncio
async def test_preview_gives_the_same_refusal_without_an_audit_row() -> None:
    await _register("hostos.reboot", _HostConnector.about, requires_approval=True)
    preview = await _preview("hostos.reboot", _Target("clusteros"))
    assert preview["status"] == "error"
    assert preview["extras"]["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert "is of kind clusteros" in preview["error"]
    assert await _audit_statuses("hostos.reboot") == []


@pytest.mark.asyncio
async def test_preview_refuses_the_mismatch_before_the_check_before_approval() -> None:
    """The op has a check before the wait for approval that would refuse the params.

    The call refuses the mismatch first. The preview must do the same, not
    answer ``refused_before_approval``.
    """
    await _register("hostos.smtp.update", _HostConnector.about, requires_approval=True)
    register_park_check("hostos.smtp.update", _always_refuse)
    params = {"password": "made-up-plain-password"}
    preview = await _preview("hostos.smtp.update", _Target("clusteros"), params)
    assert preview["extras"]["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert "is of kind clusteros" in preview["error"]
    result = await _call("hostos.smtp.update", _Target("clusteros"), params)
    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert await _approval_rows() == 0
    assert _RUNS == []


@pytest.mark.asyncio
async def test_preview_refuses_the_mismatch_before_the_composite_version_check() -> None:
    """The target has no known version, so the version check of a multi-step op would refuse.

    The call refuses the mismatch first. The preview must do the same, not
    answer ``unqualified_target_version``.
    """
    await _add_composite("hostos.restart_all")
    preview = await _preview("hostos.restart_all", _Target("clusteros"))
    assert preview["extras"]["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert "is of kind clusteros" in preview["error"]
    result = await _call("hostos.restart_all", _Target("clusteros"))
    assert result.extras["error_code"] == TARGET_CONNECTOR_MISMATCH
    assert await _audit_statuses("hostos.restart_all") == [TARGET_CONNECTOR_MISMATCH]
    assert _RUNS == []


def test_unimportable_handler_is_left_to_the_run_step() -> None:
    descriptor = AsyncMock()
    descriptor.source_kind = "typed"
    descriptor.handler_ref = "no_such_module_for_test.Thing.about"
    assert target_connector_mismatch(descriptor, _Target("clusteros")) is None
    descriptor.source_kind = "ingested"
    descriptor.handler_ref = f"{__name__}._HostConnector.about"
    assert target_connector_mismatch(descriptor, _Target("clusteros")) is None
