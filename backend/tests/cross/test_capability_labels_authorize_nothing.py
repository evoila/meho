# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A capability label changes no decision about a call.

* Structure: only the modules that store, search or show the labels name
  them. The policy model, the grants and the approval rules are not in the list.
* Behaviour: the policy gate gives the same answer for the same operation
  with and without labels, also when the label is the one of an operation
  that a grant covers, and also when a grant names the label itself.
"""

from __future__ import annotations

import ast
import inspect
import uuid
from pathlib import Path

import pytest

import meho_backplane
from meho_backplane.auth.operator import PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict, ServicePrincipalGrant
from meho_backplane.operations._validate import policy_gate
from meho_backplane.operations.attribute_rules import OperationFacts
from meho_backplane.operations.dispatcher import dispatch
from meho_backplane.policy.model import decide
from tests._capability_label_helpers import LABEL, operator, register
from tests._targets_helpers import _settings_env  # noqa: F401

_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000ca1c")
_CONNECTOR = "labgate-1.x"
_GRANTED = "labgate.vm.restart"
_NOT_GRANTED = "labgate.vm.reset"

#: The modules that may name the labels: the column, the registration, the
#: search and what shows them. A module that decides about a call never joins.
_MAY_NAME_LABELS = {
    "connectors/_shared/typed_ops.py",
    "db/models/operations.py",
    "mcp/tools/_search_call_hints_schema.py",
    "mcp/tools/operations.py",
    "operations/_contract.py",
    "operations/_search.py",
    "operations/capability_labels.py",
    "operations/ingest/payload.py",
    "operations/ingest/service.py",
    "operations/meta_tools.py",
    "operations/typed_register.py",
    "policy/explain.py",
    "policy/explain_models.py",
    "ui/routes/connectors/review_drawer.py",
}


def _names_labels(tree: ast.Module) -> bool:
    """Does the module read, import or name the labels? A declaration of an operation does not."""
    for node in ast.walk(tree):
        text = (
            node.attr
            if isinstance(node, ast.Attribute)
            else node.id
            if isinstance(node, ast.Name)
            else node.module or ""
            if isinstance(node, ast.ImportFrom)
            else node.name
            if isinstance(node, ast.alias)
            else node.value
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            else ""
        )
        if "capability_labels" in text.lower():
            return True
    return False


def test_only_the_search_and_the_display_name_the_labels() -> None:
    package = Path(meho_backplane.__file__).parent
    found = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if "capability_labels" in (text := path.read_text(encoding="utf-8")).lower()
        and _names_labels(ast.parse(text))
    }
    assert found == _MAY_NAME_LABELS


def test_the_decision_takes_no_label_and_a_label_is_no_fact() -> None:
    assert not [name for name in inspect.signature(decide).parameters if "label" in name]
    assert not [name for name in OperationFacts.__dataclass_fields__ if "label" in name]


async def _grant(op_id: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalGrant(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                principal_sub="svc:label-test",
                op_id=op_id,
                connector_id=_CONNECTOR,
                target_id=None,
                reason="made-up unattended job",
                created_by_sub="op-admin",
                creator_role="Admin",
            )
        )


async def _verdict(
    op_id: str,
    labels: list[str] | None,
    *,
    level: str = "caution",
    kind: PrincipalKind = PrincipalKind.SERVICE,
    role: TenantRole = TenantRole.OPERATOR,
) -> tuple[PermissionVerdict, str | None]:
    row = EndpointDescriptor(
        product="labgate",
        version="1.x",
        impl_id="labgate",
        op_id=op_id,
        source_kind="typed",
        parameter_schema={"type": "object"},
        safety_level=level,
        requires_approval=False,
        capability_labels=labels,
    )
    return await policy_gate(
        operator=operator(_TENANT, kind, role),
        descriptor=row,
        target=None,
        connector_id=_CONNECTOR,
        params={},
        decide_only=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [TenantRole.READ_ONLY, TenantRole.OPERATOR])
@pytest.mark.parametrize("kind", [PrincipalKind.USER, PrincipalKind.AGENT, PrincipalKind.SERVICE])
@pytest.mark.parametrize("level", ["safe", "caution", "dangerous", "destructive"])
async def test_the_gate_answers_the_same_with_and_without_labels(
    level: str, kind: PrincipalKind, role: TenantRole
) -> None:
    plain = await _verdict(_NOT_GRANTED, None, level=level, kind=kind, role=role)
    for labels in ([LABEL], [_GRANTED], ["policy.allow", "safety.safe"]):
        assert await _verdict(_NOT_GRANTED, labels, level=level, kind=kind, role=role) == plain


@pytest.mark.asyncio
async def test_a_grant_covers_its_operation_and_not_another_one_with_the_same_label() -> None:
    await _grant(_GRANTED)
    # A stored grant that names a label (or a label pattern) covers no operation.
    await _grant(LABEL)
    await _grant("infra.*")
    assert (await _verdict(_GRANTED, [LABEL]))[0] is PermissionVerdict.AUTO_EXECUTE
    for labels in ([LABEL], [_GRANTED], [LABEL, _GRANTED]):
        assert (await _verdict(_NOT_GRANTED, labels))[0] is PermissionVerdict.NEEDS_APPROVAL


@pytest.mark.asyncio
async def test_a_real_call_with_the_label_of_a_granted_operation_still_waits() -> None:
    await _grant(_GRANTED)
    for op_id in (_GRANTED, _NOT_GRANTED):
        await register("labgate", op_id, level="caution", capability_labels=[LABEL])
    results = {
        op_id: await dispatch(
            operator=operator(_TENANT, PrincipalKind.SERVICE),
            connector_id=_CONNECTOR,
            op_id=op_id,
            target=None,
            params={},
        )
        for op_id in (_GRANTED, _NOT_GRANTED)
    }
    assert results[_NOT_GRANTED].status == "awaiting_approval"
    assert results[_GRANTED].status != "awaiting_approval"
