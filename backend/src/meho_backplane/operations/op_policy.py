# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Operator overrides of an operation's risk level and approval flag (#4711).

The value in code (typed operations) or in the API description (ingested
operations) stays on :class:`~meho_backplane.db.models.EndpointDescriptor`.
That value is the *classification*. An operator's choice is kept apart, in
:class:`~meho_backplane.db.models.OperationPolicyOverride`, so a start or a
new ingest never overwrites it.

The rules:

* **Risk level.** The effective level is the highest of the
  classification and every override that applies. An edit can never set a
  level below the classification; that needs a pull request.
* **Approval.** Approval is required when the classification says so or
  an override requires it. The one way to turn it off is an override with
  ``requires_approval=False`` that a platform admin sets with a reason, for
  the whole install or for one tenant's own copy of the operation. The REST
  API and the CLI also need a fresh sign-in; the web console accepts the
  admin's signed-in session. Every edit that ends
  approval (also removing an override) passes these checks. A destructive operation always waits
  for approval. This edit also ends the per-call wait of an operation that a
  connector marked with ``declare_per_call_approval``: a ``caution``
  operation then runs at once for a person in the web console, a
  ``dangerous`` operation still waits because of its risk level, and a
  change of rights is refused. A credential write or mint keeps its
  approval (see below).
* **Scope.** A tenant admin's override (``tenant_id`` = the tenant) applies
  to that tenant only. A platform admin's override on a built-in operation
  (``tenant_id IS NULL``) applies to the whole install. Each scope's
  override is stored on its own, against the classification: a tenant's
  choice stays when an install-wide override that said the same goes away.
* **Removal.** :func:`remove_override` deletes one scope's override. A
  platform admin can remove any tenant's; a tenant admin only their own.
  Ending approval this way passes the same checks as turning it off.
* **Reach.** An install-wide override also applies to a tenant's own copy
  of the operation (a tenant row with the same name), whose
  classification may differ from the built-in one. Before an install-wide
  override is lowered or removed, every tenant it reaches is checked: when
  approval ends for any of them, the approval-off checks apply, and the
  audit row names those tenants. An install-wide "require approval" is
  kept when any tenant copy needs it.
* **One at a time.** Edits and removals of the same operation run one
  after the other, across all scopes: both take a transaction-level
  PostgreSQL advisory lock on the operation name before they read any
  override (:func:`_lock_operation`). So the checks always see what the
  edit before them wrote, also when two requests arrive at once.

* **Caller address.** An operation with a parameter that holds an address
  MEHO connects to (:mod:`meho_backplane.operations.caller_address`) is at
  least ``caution`` and waits for approval. No override removes this.
* **Credential read.** An operation that shows a secret value
  (:mod:`meho_backplane.operations.credential_read`) is at least
  ``caution`` and waits for approval. No override removes this.
* **Credential write or mint.** An operation that writes or makes a
  credential (class ``credential_write`` or ``credential_mint``) always
  waits for approval, also when its connector registered it without the
  approval flag. No override removes it.
* **Fixed rules.** With the switch ``CUSTOM_POLICY`` on, approval cannot be
  turned off for an operation that any fixed rule holds
  (:func:`~meho_backplane.policy.fixed_rules.fixed_rule_of_operation`); the
  error names the rule id. With the switch on, an operation whose own
  definition says it changes rights in a target system (``changes_rights``)
  waits for approval.

* **Classification.** With the ``POLICY_CLASSIFICATION`` switch on, an
  operation also gets a category, labels and the rule that set them, and
  a classification entry can raise its risk level or make it always wait
  (:mod:`meho_backplane.policy.classification`). It is applied after the
  overrides and before the floors, so it can never lower a level below
  the code's value or end a wait that a floor needs. With the switch off
  nothing of it is read, and ``category``, ``labels`` and ``rule_ref`` stay
  empty.

* **Plain mark.** With the ``CUSTOM_POLICY`` switch on, the code's plain
  approval mark (:func:`has_plain_mark`) no longer makes an operation wait
  by itself. The level does: a ``safe`` or ``caution`` operation with the
  plain mark counts as ``dangerous``, and the mark is taken out of the
  approval flag. A ``dangerous`` or ``destructive`` operation keeps its
  level. When a platform admin turned approval off, the operation keeps
  its level. An override that turns approval on still makes it wait. With
  the switch off nothing of it is read.

Dispatch, preview, search and the operation contract all read the
effective values through :func:`apply_effective_policy` /
:func:`effective_policy_map`, so they always agree.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import and_, or_, select, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.broadcast.events import resolve_op_class
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationPolicyOverride
from meho_backplane.op_classes import (
    CREDENTIAL_CHANGE_OP_CLASSES,
    is_credential_capable,
    needs_per_call_approval,
)
from meho_backplane.operations.caller_address import (
    has_caller_address,
    raise_for_caller_address,
)
from meho_backplane.operations.change_reason import reason_refusal
from meho_backplane.operations.credential_read import raise_for_credential_read
from meho_backplane.operations.grant_approval import is_rights_change_op
from meho_backplane.operations.preview_needs_switch import LEVEL_MOVE_OPS
from meho_backplane.operations.switch_params import (
    checked_parameter_schema,
    visible_llm_instructions,
    visible_parameter_schema,
)
from meho_backplane.policy.classification import Classification
from meho_backplane.policy.fixed_rules import (
    CALLER_ADDRESS_WAITS,
    DESTRUCTIVE_WAITS,
    FIXED_RULES,
    POLICY_CHANGE_WAITS,
    RIGHTS_CHANGE_WAITS,
    changes_rights_in_force,
    fixed_rule_of_operation,
)
from meho_backplane.policy.store import (
    InvalidStoredPolicyError,
    classification_enabled,
    classify_rows,
    classify_step,
    connector_id_of,
)
from meho_backplane.policy.switches import custom_policy_on
from meho_backplane.settings import get_settings

__all__ = [
    "CLASSIFICATION_FIELDS",
    "SAFETY_RANK",
    "EffectivePolicy",
    "OpKey",
    "OpPolicyEditError",
    "OverrideNotFoundError",
    "PolicyEditResult",
    "apply_effective_policy",
    "apply_policy_edit",
    "apply_step_policy",
    "approval_classification",
    "effective_policy",
    "effective_policy_map",
    "has_plain_mark",
    "hidden_classification_fields",
    "list_overrides",
    "load_overrides",
    "plain_mark_counts_as_level",
    "policy_in_force",
    "register_policy_repair_op",
    "remove_override",
    "writes_a_credential",
]

#: Order of the four risk levels, lowest first.
SAFETY_RANK: Final[dict[str, int]] = {"safe": 0, "caution": 1, "dangerous": 2, "destructive": 3}

#: The fields of a search hit and of the call contract that show the
#: classification. They are left out while the ``POLICY_CLASSIFICATION``
#: switch is off, so those answers stay exactly as they were.
CLASSIFICATION_FIELDS: Final[frozenset[str]] = frozenset({"category", "labels"})

#: The classes of an operation that writes or makes a credential. Such an
#: operation always waits for approval: no connector and no override turns it off.
_CREDENTIAL_CHANGE_CLASSES: Final[frozenset[str]] = CREDENTIAL_CHANGE_OP_CLASSES


def writes_a_credential(op_id: str, declared: str | None = None) -> bool:
    """True when *op_id* writes or makes a credential (its resolved class)."""
    return resolve_op_class(op_id, declared) in _CREDENTIAL_CHANGE_CLASSES


def hidden_classification_fields() -> set[str]:
    """The fields to leave out of an answer: all of them while the switch is off."""
    return set() if classification_enabled() else set(CLASSIFICATION_FIELDS)


def approval_classification(row: EndpointDescriptor) -> dict[str, Any]:
    """The classification an approval request carries, or ``{}`` while the switch is off.

    ``category``, ``labels`` and ``classification_rule`` (the entry that
    set them) of *row*, as :func:`apply_effective_policy` or
    :func:`apply_step_policy` set them. ``category`` is ``None``
    when two entries conflict. A classified row always has a rule; a row
    has none when the switch was off at lookup, so this reads no setting.
    """
    if row.policy_rule_ref is None:
        return {}
    return {
        "category": row.policy_category,
        "labels": dict(row.policy_labels),
        "classification_rule": row.policy_rule_ref,
    }


#: What the edit tools say when a risk level would go below the classification.
_PULL_REQUEST_HINT: Final[str] = (
    "An edit can only raise the risk level. To lower the classification, "
    "open a pull request that changes it in the code."
)

PolicyEditErrorCode = Literal[
    "risk_level_below_classification",
    "edit_tool_cannot_loosen",
    "approval_off_destructive",
    "approval_off_caller_address",
    "approval_off_rights_change",
    "approval_off_fixed_rule",
    "approval_off_needs_platform_admin",
    "approval_off_needs_reason",
    "reason_looks_like_secret",
    "approval_off_needs_fresh_sign_in",
    "approval_required_for_install",
]


class OpPolicyEditError(ValueError):
    """A risk level or approval edit that the rules refuse.

    A :class:`ValueError` so every edit surface that already maps
    ``ValueError`` to a caller error (REST ``400``, MCP ``-32602``, console
    panel) keeps working. ``code`` lets REST pick ``403`` / ``401`` for the
    two cases that are about who is asking, not about the value.
    """

    def __init__(self, code: PolicyEditErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: PolicyEditErrorCode = code


class OverrideNotFoundError(LookupError):
    """There is no override of the operation in the asked scope."""

    def __init__(self, op_id: str, tenant_id: UUID | None) -> None:
        scope = "the whole install" if tenant_id is None else f"tenant {tenant_id}"
        super().__init__(f"{op_id!r} has no override for {scope}.")


@dataclass(frozen=True)
class OpKey:
    """The name of one operation, the key overrides are stored under."""

    product: str
    version: str
    impl_id: str
    op_id: str

    @classmethod
    def of(cls, row: EndpointDescriptor) -> OpKey:
        """Return the key of a descriptor row."""
        return cls(row.product, row.version, row.impl_id, row.op_id)


@dataclass(frozen=True)
class EffectivePolicy:
    """The risk level and approval flag that apply after overrides.

    ``category``, ``labels``, ``rule_ref`` (the classification entry
    that set them) and ``always_wait`` are filled only with the
    ``POLICY_CLASSIFICATION`` switch on; otherwise they are ``None``,
    empty, ``None`` and ``False``. ``always_wait`` is ``True`` when a
    classification entry makes the operation always wait, or two entries
    conflict: then a person approves each call, and no standing grant or
    run approval clears it. ``install_category`` is the category the
    install's entries alone give (the install's approver routing uses it).
    """

    safety_level: str
    requires_approval: bool
    category: str | None = None
    install_category: str | None = None
    labels: Mapping[str, str] = field(default_factory=dict)
    rule_ref: str | None = None
    always_wait: bool = False


def _approval(code_approval: bool, overrides: Iterable[OperationPolicyOverride]) -> bool:
    """Return the approval flag from the classification and *overrides*.

    Any override that requires approval wins. An override that turned
    approval off removes the classification's requirement. The destructive
    rule is applied by the caller.
    """
    flags = [o.requires_approval for o in overrides if o.requires_approval is not None]
    if True in flags:
        return True
    return code_approval and False not in flags


def _max_level(levels: Iterable[str]) -> str:
    return max(levels, key=lambda level: SAFETY_RANK.get(level, 0))


def effective_policy(
    code_safety: str,
    code_approval: bool,
    overrides: Iterable[OperationPolicyOverride | None],
    *,
    plain_mark: bool = False,
) -> EffectivePolicy:
    """Return the stricter of the classification and *overrides*.

    *plain_mark* is :func:`plain_mark_counts_as_level` of the row. When it
    is ``True`` and approval is still on after the overrides (no platform
    admin turned it off), :func:`_level_for_plain_mark` sets the level.
    """
    present = [o for o in overrides if o is not None]
    safety = _max_level([code_safety, *(o.safety_level for o in present if o.safety_level)])
    approval = _approval(code_approval, present)
    if plain_mark and approval:
        return _level_for_plain_mark(safety, present)
    return EffectivePolicy(
        safety_level=safety, requires_approval=approval or safety == "destructive"
    )


def _level_for_plain_mark(
    safety: str, overrides: Iterable[OperationPolicyOverride]
) -> EffectivePolicy:
    """The one rule for the code's plain approval mark, with ``CUSTOM_POLICY`` on.

    The level is at least ``dangerous``, so the operation waits because of
    its level. The plain mark itself no longer sets the approval flag. An
    override that turns approval on still does, and a ``destructive``
    level always waits.
    """
    level = _max_level([safety, "dangerous"])
    approval = any(o.requires_approval is True for o in overrides) or level == "destructive"
    return EffectivePolicy(safety_level=level, requires_approval=approval)


def plain_mark_counts_as_level(row: EndpointDescriptor) -> bool:
    """True when ``CUSTOM_POLICY`` is on and *row* has the plain mark (:func:`has_plain_mark`).

    Then the level decides, not the mark (:func:`_level_for_plain_mark`).
    With the switch off it is always ``False`` and reads nothing else.
    """
    return custom_policy_on(get_settings()) and has_plain_mark(row)


def has_plain_mark(descriptor: EndpointDescriptor) -> bool:
    """Return ``True`` when *descriptor* waits only because of the code's plain approval mark.

    Plain means: the code (or the import) turns ``requires_approval`` on,
    and the operation has none of these reasons to wait: a credential
    call, a field with an address the caller gives, a change of rights,
    "approve each call", or a delete sign (the ``destructive`` level of
    the code, the HTTP verb ``DELETE``, the ``destructive`` tag, a delete
    name, and with ``CUSTOM_POLICY`` on ``hard_to_undo``). It reads the
    code's own values (``code_requires_approval``, ``code_safety_level``,
    ``code_parameter_schema``), so an admin's edit
    or a switch that hides a field never looks like the code's mark.

    It reads the delete names from the one setting
    ``SERVICE_GRANT_DELETE_SHAPED_PATTERNS``, as every other reader of
    that setting does. No database.

    ``has_plain_mark`` is read only where ``CUSTOM_POLICY`` is on; a
    reader with the switch off is a fault.
    """
    from meho_backplane.operations.service_grants import (
        delete_grant_reason,
        descriptor_credential_reason,
    )

    code_approval = descriptor.code_requires_approval
    if code_approval is None:
        code_approval = descriptor.requires_approval
    code_safety = descriptor.code_safety_level or descriptor.safety_level
    schema = descriptor.code_parameter_schema
    if schema is None:
        schema = descriptor.parameter_schema
    op_id = descriptor.op_id
    patterns = get_settings().service_grant_delete_shaped_patterns
    delete_sign = (
        code_safety == "destructive"
        or (descriptor.method or "").upper() == "DELETE"
        or "destructive" in (descriptor.tags or [])
        or delete_grant_reason(op_id, patterns) is not None
        or (custom_policy_on(get_settings()) and descriptor.hard_to_undo is not None)
    )
    return bool(code_approval) and not (
        delete_sign
        or descriptor_credential_reason(descriptor) is not None
        or has_caller_address(schema)
        or is_rights_change_op(op_id)
        or needs_per_call_approval(
            op_id, getattr(descriptor, "product", None), getattr(descriptor, "impl_id", None)
        )
    )


def _visible_scope(tenant_id: UUID | None) -> Any:
    """Overrides that apply to *tenant_id*: the install-wide ones plus its own."""
    install = OperationPolicyOverride.tenant_id.is_(None)
    if tenant_id is None:
        return install
    return or_(install, OperationPolicyOverride.tenant_id == tenant_id)


async def load_overrides(
    session: AsyncSession,
    *,
    tenant_id: UUID | None,
    keys: Iterable[OpKey],
) -> dict[OpKey, list[OperationPolicyOverride]]:
    """Load the overrides that apply to *tenant_id* for *keys*.

    One query, filtered by the connectors the keys belong to. The table
    holds one row per operator choice, so it stays small.
    """
    wanted = set(keys)
    if not wanted:
        return {}
    triples = {(k.product, k.version, k.impl_id) for k in wanted}
    stmt = select(OperationPolicyOverride).where(
        _visible_scope(tenant_id),
        or_(
            *(
                and_(
                    OperationPolicyOverride.product == product,
                    OperationPolicyOverride.version == version,
                    OperationPolicyOverride.impl_id == impl_id,
                )
                for product, version, impl_id in triples
            )
        ),
    )
    found: dict[OpKey, list[OperationPolicyOverride]] = {}
    for row in (await session.execute(stmt)).scalars().all():
        key = OpKey(row.product, row.version, row.impl_id, row.op_id)
        if key in wanted:
            found.setdefault(key, []).append(row)
    return found


#: Built-in operations that replace a stored policy, as ``(impl_id, op_id)``.
_POLICY_REPAIR_OPS: set[tuple[str, str]] = set()


def register_policy_repair_op(impl_id: str, op_id: str) -> None:
    """Let the built-in *op_id* run while a stored policy document is not valid.

    Such an operation is the way to replace the bad document, so it must
    not need that document to be classified. Its own checks (its risk
    level, its approval, the role and second-person rules) still apply.
    """
    _POLICY_REPAIR_OPS.add((impl_id, op_id))


def _is_policy_repair_op(row: EndpointDescriptor) -> bool:
    return row.tenant_id is None and (row.impl_id, row.op_id) in _POLICY_REPAIR_OPS


async def effective_policy_map(
    session: AsyncSession,
    *,
    tenant_id: UUID | None,
    rows: Sequence[EndpointDescriptor],
    group_keys: Mapping[UUID, str | None] | None = None,
) -> dict[OpKey, EffectivePolicy]:
    """Return the effective policy of every row in *rows* for *tenant_id*.

    The order: the overrides and, with ``CUSTOM_POLICY`` on, the rule for
    the code's plain mark (:func:`effective_policy`), then the
    classification (with the ``POLICY_CLASSIFICATION`` switch on), and
    the floors last: a credential
    read and an operation with a parameter that holds an address MEHO
    connects to stay at least ``caution`` with approval, and a change of
    rights keeps approval, also when an override turned approval off, and
    also for a row stored before the floor existed.

    *group_keys* maps a row id to its group key when the caller already
    joined the group; the classification loads the others. It is not
    used with the switch off.
    """
    overrides = await load_overrides(session, tenant_id=tenant_id, keys=map(OpKey.of, rows))
    policies = [
        effective_policy(
            row.safety_level,
            row.requires_approval,
            overrides.get(OpKey.of(row), []),
            plain_mark=plain_mark_counts_as_level(row),
        )
        for row in rows
    ]
    if classification_enabled():
        try:
            classified = await classify_rows(
                session,
                tenant_id=tenant_id,
                rows=rows,
                overrides=[overrides.get(OpKey.of(row), []) for row in rows],
                group_keys=group_keys,
            )
        except InvalidStoredPolicyError:
            if not rows or not all(_is_policy_repair_op(row) for row in rows):
                raise
            # The import that replaces the bad document runs without it.
            return {
                OpKey.of(row): _with_floors(row, p) for row, p in zip(rows, policies, strict=True)
            }
        policies = [_with_classification(p, c) for p, c in zip(policies, classified, strict=True)]
    return {
        OpKey.of(row): _with_floors(row, policy) for row, policy in zip(rows, policies, strict=True)
    }


def _with_classification(policy: EffectivePolicy, classified: Classification) -> EffectivePolicy:
    """Add the classification to *policy*: it can only raise the level or add a wait.

    The level stays at least the one after the overrides (so never below
    the code's), and ``always_wait: false`` leaves the approval as it is.
    A destructive level always waits.
    """
    safety = _max_level([policy.safety_level, classified.risk or "safe"])
    approval = policy.requires_approval or classified.always_wait or safety == "destructive"
    return EffectivePolicy(
        safety_level=safety,
        requires_approval=approval,
        category=classified.category,
        install_category=classified.install_category,
        labels=dict(classified.labels),
        rule_ref=classified.rule_ref,
        always_wait=classified.always_wait,
    )


def policy_in_force(
    row: EndpointDescriptor,
    overrides: Iterable[OperationPolicyOverride],
    classified: Classification,
) -> EffectivePolicy:
    """The policy of *row* with *classified* in place of its stored classification.

    The same order as :func:`effective_policy_map`: the code's value, the
    overrides, the classification, then the floors. The dry run of a
    classification edit shows it for the values before and after.
    """
    base = effective_policy(
        row.safety_level,
        row.requires_approval,
        overrides,
        plain_mark=plain_mark_counts_as_level(row),
    )
    return _with_floors(row, _with_classification(base, classified))


def _with_floors(row: EndpointDescriptor, policy: EffectivePolicy) -> EffectivePolicy:
    """Raise *policy* for a credential call, a caller-address parameter and a change of rights.

    A change of rights (an operation registered with
    :func:`~meho_backplane.operations.grant_approval.register_rights_change_op`
    or :func:`~meho_backplane.operations.grant_approval.register_grant_op`)
    always waits for approval, also when an older override turned it off.
    An operation that writes or makes a credential always waits for
    approval: also when its connector registered it without the approval
    flag, and also when an install or tenant override turns it off. An
    operation a connector marked with
    :func:`~meho_backplane.op_classes.declare_credential_capable` keeps the
    approval its code turns on; each of its calls waits anyway
    (:func:`~meho_backplane.operations.wait_when_set.raise_descriptor_for_params`).
    """
    stored_op_class = getattr(row, "op_class", None)
    safety_level, requires_approval = raise_for_credential_read(
        row.op_id,
        safety_level=policy.safety_level,
        requires_approval=policy.requires_approval,
        stored_op_class=stored_op_class,
    )
    if writes_a_credential(row.op_id, stored_op_class) or (
        row.requires_approval and is_credential_capable(row.op_id)
    ):
        requires_approval = True
    safety_level, requires_approval = raise_for_caller_address(
        row.parameter_schema,
        safety_level=safety_level,
        requires_approval=requires_approval,
    )
    if is_rights_change_op(row.op_id) or _target_rights_waits(row):
        requires_approval = True
    return replace(policy, safety_level=safety_level, requires_approval=requires_approval)


def _target_rights_waits(row: EndpointDescriptor) -> bool:
    """True when the switch ``CUSTOM_POLICY`` is on and *row* changes rights in a target system."""
    return changes_rights_in_force(row) and custom_policy_on(get_settings())


async def apply_effective_policy(
    session: AsyncSession,
    *,
    tenant_id: UUID | None,
    row: EndpointDescriptor,
    group_keys: Mapping[UUID, str | None] | None = None,
) -> EndpointDescriptor:
    """Detach *row* from *session* and set its effective risk level and approval.

    The row is expunged first, so the changed values are never written
    back: the stored row keeps the classification. *group_keys* is passed
    to :func:`effective_policy_map`. ``row.policy_always_wait`` (not a
    column) gets :attr:`EffectivePolicy.always_wait`, so the grant checks
    see it. ``row.policy_category``, ``policy_install_category``,
    ``policy_labels`` and ``policy_rule_ref`` (not columns either) get the
    classification, so approver routing can match the category and the
    call contract and the approval request can show it.
    ``row.parameter_schema`` gets the shown schema and
    ``row.parameter_check_schema`` (not a column) the schema a call is
    checked against, and ``row.llm_instructions`` loses the examples and
    hints that name a hidden parameter (``operations/switch_params.py``).
    """
    before = None
    if (connector_id_of(row), row.op_id) in LEVEL_MOVE_OPS:
        before = await _copy_with_mark_before_move(
            session, tenant_id=tenant_id, row=row, group_keys=group_keys
        )
    policies = await effective_policy_map(
        session, tenant_id=tenant_id, rows=[row], group_keys=group_keys
    )
    policy = policies[OpKey.of(row)]
    session.expunge(row)
    _keep_code_values(row)
    row.safety_level = policy.safety_level
    row.requires_approval = policy.requires_approval
    row.parameter_check_schema = checked_parameter_schema(row.parameter_schema)
    row.llm_instructions = visible_llm_instructions(row.llm_instructions, row.parameter_schema)
    row.parameter_schema = visible_parameter_schema(row.parameter_schema)
    _set_classification(row, policy)
    row.preview_row_before_move = before
    return row


async def _copy_with_mark_before_move(
    session: AsyncSession,
    *,
    tenant_id: UUID | None,
    row: EndpointDescriptor,
    group_keys: Mapping[UUID, str | None] | None,
) -> EndpointDescriptor:
    """A copy of *row* with the code's approval mark from before the level move, and its policy.

    The copy is never added to *session*. Its code has no approval mark (the
    ops of :data:`~meho_backplane.operations.preview_needs_switch.LEVEL_MOVE_OPS`
    had none), and every other input is the row's: the overrides, the
    classification and the floors give its effective values, as for the row.
    """
    copy = EndpointDescriptor(
        **{attr.key: getattr(row, attr.key) for attr in sa_inspect(EndpointDescriptor).column_attrs}
    )
    copy.requires_approval = False
    policies = await effective_policy_map(
        session, tenant_id=tenant_id, rows=[copy], group_keys=group_keys
    )
    policy = policies[OpKey.of(copy)]
    _keep_code_values(copy)
    copy.safety_level = policy.safety_level
    copy.requires_approval = policy.requires_approval
    _set_classification(copy, policy)
    return copy


async def apply_step_policy(
    *, tenant_id: UUID | None, step: EndpointDescriptor
) -> EndpointDescriptor:
    """Apply the override rows and the classification to *step*.

    *step* is the in-memory row of a write step of a multi-step operation,
    built from the step's declared risk level and approval flag. The step
    gate and the step preview both call this, so they give the same answer.

    The override rows of the step's operation (install-wide plus the
    tenant's, :func:`load_overrides`) apply like for a direct call
    (:func:`effective_policy`): the highest risk level wins, and an
    override that sets the approval flag makes the step wait. They only
    make a step stricter: an override that turns approval off leaves the
    step's own approval flag as it is. This holds with every policy switch.

    With the ``POLICY_CLASSIFICATION`` switch on, the classification then
    raises the level or adds a wait the same way :func:`_with_classification`
    does for a stored row, and sets ``step.policy_always_wait``, so no
    standing grant and no approval of the run clears an "always wait"
    step. The category and labels of an override row count too, so the
    step's approval request is routed like a direct call's.

    With ``CUSTOM_POLICY`` on, a step with the code's plain approval mark
    gets the same level as a direct call (:func:`_level_for_plain_mark`).
    No override turns a step's approval off, so the rule always applies.

    A step whose operation writes or makes a credential (class
    ``credential_write`` or ``credential_mint``) always gets the approval
    flag, the same as :func:`_with_floors` gives it to a called operation.
    Its risk level stays as it is.
    """
    key = OpKey.of(step)
    plain_mark = plain_mark_counts_as_level(step)
    async with get_sessionmaker()() as session:
        overrides = (await load_overrides(session, tenant_id=tenant_id, keys=[key])).get(key, [])
        classified = (
            await classify_step(session, tenant_id=tenant_id, step=step, overrides=overrides)
            if classification_enabled()
            else None
        )
    policy = EffectivePolicy(
        safety_level=step.safety_level, requires_approval=step.requires_approval
    )
    if overrides:
        raised = effective_policy(step.safety_level, step.requires_approval, overrides)
        policy = replace(
            raised, requires_approval=step.requires_approval or raised.requires_approval
        )
    if plain_mark:
        policy = _level_for_plain_mark(policy.safety_level, overrides)
    if classified is not None:
        policy = _with_classification(policy, classified)
    if writes_a_credential(step.op_id, getattr(step, "op_class", None)):
        policy = replace(policy, requires_approval=True)
    _keep_code_values(step)
    step.safety_level = policy.safety_level
    step.requires_approval = policy.requires_approval
    _set_classification(step, policy)
    return step


def _keep_code_values(row: EndpointDescriptor) -> None:
    """Keep the code's own risk level, approval flag and stored schema before they change."""
    row.code_safety_level = row.safety_level
    row.code_requires_approval = row.requires_approval
    row.code_parameter_schema = row.parameter_schema


def _set_classification(row: EndpointDescriptor, policy: EffectivePolicy) -> None:
    """Copy the classification of *policy* to the attributes of *row* that are not columns."""
    row.policy_always_wait = policy.always_wait
    row.policy_category = policy.category
    row.policy_install_category = policy.install_category
    row.policy_labels = dict(policy.labels)
    row.policy_rule_ref = policy.rule_ref


# ---------------------------------------------------------------------------
# One editor at a time per operation
# ---------------------------------------------------------------------------


def _lock_key(key: OpKey) -> int:
    """Map an operation name to a stable, non-negative 63-bit advisory-lock key.

    A blake2b digest of the four name parts, masked to 63 bits so it fits
    the ``bigint`` that ``pg_advisory_xact_lock`` takes without touching
    the sign bit. The same shape as the other advisory-lock keys in the
    code base.
    """
    label = "\0".join(("meho:operation-policy", key.product, key.version, key.impl_id, key.op_id))
    digest = hashlib.blake2b(label.encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") & 0x7FFF_FFFF_FFFF_FFFF


async def _lock_operation(session: AsyncSession, key: OpKey) -> None:
    """Make edits and removals of *key* run one at a time, across all scopes.

    Takes a transaction-level PostgreSQL advisory lock on the operation
    name, before any override is read. A second editor waits until the
    first commits or rolls back, and then reads what it wrote. Without
    this, two removals in different scopes could each see the other's
    row, both pass the approval-off checks, and leave the operation
    without approval. PostgreSQL releases the lock with the transaction,
    so a crash never leaves it behind. On other databases (the
    single-writer SQLite test path) it does nothing.
    """
    conn = await session.connection()
    if conn.dialect.name != "postgresql":
        return
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _lock_key(key)})


# ---------------------------------------------------------------------------
# Edits
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PolicyEditResult:
    """What an edit changed, for the audit row.

    ``approval_ended_for_tenants`` names the tenants whose own copy of the
    operation lost its approval requirement through an install-wide
    change, while the built-in operation kept it.
    """

    changes: dict[str, dict[str, Any]]
    scope: Literal["tenant", "install"]
    approval_ended_for_tenants: tuple[UUID, ...] = ()


@dataclass(frozen=True)
class _TenantScope:
    """One tenant that an install-wide override reaches, with that tenant's values."""

    tenant_id: UUID
    code_safety: str
    code_approval: bool
    own: list[OperationPolicyOverride]
    #: The tenant's own copy of the operation; ``None`` when it has none.
    copy_row: EndpointDescriptor | None = None


def _key_clause(model: type[EndpointDescriptor] | type[OperationPolicyOverride], key: OpKey) -> Any:
    return and_(
        model.product == key.product,
        model.version == key.version,
        model.impl_id == key.impl_id,
        model.op_id == key.op_id,
    )


async def _tenant_scopes(
    session: AsyncSession, key: OpKey, *, code_safety: str, code_approval: bool
) -> list[_TenantScope]:
    """Return every tenant an install-wide override of *key* reaches.

    A tenant with its own copy of the operation keeps that copy's
    classification. A tenant with only its own override keeps the
    built-in one (*code_safety*, *code_approval*).
    """
    copies: dict[UUID, EndpointDescriptor] = {}
    for row in (
        await session.execute(
            select(EndpointDescriptor).where(
                _key_clause(EndpointDescriptor, key), EndpointDescriptor.tenant_id.is_not(None)
            )
        )
    ).scalars():
        if row.tenant_id is not None:
            copies[row.tenant_id] = row
    own: dict[UUID, list[OperationPolicyOverride]] = {}
    for override in (
        await session.execute(
            select(OperationPolicyOverride).where(
                _key_clause(OperationPolicyOverride, key),
                OperationPolicyOverride.tenant_id.is_not(None),
            )
        )
    ).scalars():
        if override.tenant_id is not None:
            own.setdefault(override.tenant_id, []).append(override)
    scopes: list[_TenantScope] = []
    for tenant_id in sorted(copies.keys() | own.keys()):
        copy = copies.get(tenant_id)
        scopes.append(
            _TenantScope(
                tenant_id=tenant_id,
                code_safety=copy.safety_level if copy is not None else code_safety,
                code_approval=copy.requires_approval if copy is not None else code_approval,
                own=own.get(tenant_id, []),
                copy_row=copy,
            )
        )
    return scopes


def _tenants_losing_approval(
    scopes: Sequence[_TenantScope],
    *,
    before: OperationPolicyOverride | None,
    after: OperationPolicyOverride | None,
) -> tuple[UUID, ...]:
    """The tenants in *scopes* where approval ends when *before* becomes *after*."""
    lost: list[UUID] = []
    for scope in scopes:
        plain = scope.copy_row is not None and plain_mark_counts_as_level(scope.copy_row)
        old = effective_policy(
            scope.code_safety, scope.code_approval, [before, *scope.own], plain_mark=plain
        )
        new = effective_policy(
            scope.code_safety, scope.code_approval, [after, *scope.own], plain_mark=plain
        )
        if old.requires_approval and not new.requires_approval:
            lost.append(scope.tenant_id)
    return tuple(lost)


def _refuse_unless_may_end_approval(
    row: EndpointDescriptor | None,
    op_id: str,
    *,
    old: EffectivePolicy,
    new: EffectivePolicy,
    lost: Sequence[UUID],
    who: _Requester,
    tenants: Sequence[_TenantScope] = (),
) -> None:
    """Run the approval-off checks when approval ends in any scope the edit reaches.

    That is the edited scope itself (*old* to *new*) or a tenant in
    *lost*. A level of ``destructive`` always keeps approval, so when
    approval ends anywhere, *new* is not destructive. *row* is the
    operation's row, or ``None`` when it is gone. The fixed rules are also
    asked for the own copy of each tenant in *lost* (from *tenants*).
    """
    if not (old.requires_approval and not new.requires_approval) and not lost:
        return
    if who.tighten_only:
        raise _edit_tool_cannot_loosen()
    if row is not None:
        _refuse_for_fixed_rule(row)
    for scope in tenants:
        if scope.tenant_id in lost and scope.copy_row is not None:
            _refuse_for_fixed_rule(scope.copy_row)
    _check_may_turn_approval_off(op_id, new.safety_level, who)


def _split(
    overrides: list[OperationPolicyOverride], scope_tenant_id: UUID | None
) -> tuple[OperationPolicyOverride | None, list[OperationPolicyOverride]]:
    mine = next((o for o in overrides if o.tenant_id == scope_tenant_id), None)
    return mine, [o for o in overrides if o is not mine]


def _new_safety_field(
    *,
    row: EndpointDescriptor,
    old: EffectivePolicy,
    requested: str,
    tighten_only: bool,
) -> str | None:
    """Check a requested risk level; return the value to store (``None`` = no override).

    The stored value is measured against the classification only, not
    against the other scopes' overrides: a tenant's choice must still hold
    when an install-wide override that said the same is removed.
    """
    if SAFETY_RANK[requested] < SAFETY_RANK[row.safety_level]:
        raise OpPolicyEditError(
            "risk_level_below_classification",
            f"safety_level {requested!r} is lower than the classification of "
            f"{row.op_id!r} ({row.safety_level!r}). {_PULL_REQUEST_HINT}",
        )
    if tighten_only and SAFETY_RANK[requested] < SAFETY_RANK[old.safety_level]:
        raise _edit_tool_cannot_loosen()
    return None if SAFETY_RANK[requested] <= SAFETY_RANK[row.safety_level] else requested


def _edit_tool_cannot_loosen() -> OpPolicyEditError:
    return OpPolicyEditError(
        "edit_tool_cannot_loosen",
        "meho_connector_edit_op can only make an operation stricter. It cannot "
        "turn approval off or lower a risk level. To turn approval off, a "
        "platform admin uses the console or the CLI (`meho connector edit-op "
        "--no-requires-approval --reason ...`). To lower a risk level, open a "
        "pull request that changes the classification in the code.",
    )


@dataclass(frozen=True)
class _Requester:
    """Who asks for the edit, and how."""

    operator: Operator
    reason: str | None
    person_present: bool
    tighten_only: bool
    max_age_seconds: int


def _new_approval_field(
    *,
    row: EndpointDescriptor,
    others: list[OperationPolicyOverride],
    tenants: Sequence[_TenantScope],
    requested: bool,
    new_safety: str,
    who: _Requester,
) -> bool | None:
    """Check a requested approval flag; return the value to store (``None`` = no override).

    ``True`` is stored unless the classification requires approval, no
    other scope's override turns it off, and every tenant in *tenants*
    requires it on its own: by its copy's classification or by its own
    override. Like the risk level, the choice is kept apart from the
    other scopes' overrides.
    """
    base = _approval(row.requires_approval, others)
    if requested:
        turned_off = any(o.requires_approval is False for o in others)
        needed_by_a_tenant = any(
            not effective_policy(
                t.code_safety,
                t.code_approval,
                t.own,
                plain_mark=t.copy_row is not None and plain_mark_counts_as_level(t.copy_row),
            ).requires_approval
            for t in tenants
        )
        code_flag = row.requires_approval and not plain_mark_counts_as_level(row)
        return None if code_flag and not turned_off and not needed_by_a_tenant else True
    if who.tighten_only:
        raise _edit_tool_cannot_loosen()
    _refuse_for_fixed_rule(row)
    if has_caller_address(row.parameter_schema):
        raise OpPolicyEditError(
            "approval_off_caller_address",
            f"approval cannot be turned off for {row.op_id!r}: a parameter holds an "
            "address that MEHO or the target connects to, and such an operation "
            "always waits for approval.",
        )
    if is_rights_change_op(row.op_id):
        raise OpPolicyEditError(
            "approval_off_rights_change",
            f"approval cannot be turned off for {row.op_id!r}: it is a change of "
            "rights. A call of it with a token always waits until an admin approves it "
            "in the web console.",
        )
    if not base:
        return None
    if not row.requires_approval:
        raise OpPolicyEditError(
            "approval_required_for_install",
            f"approval for {row.op_id!r} is required by a setting for the whole "
            "install. Only a platform admin can remove that setting.",
        )
    _check_may_turn_approval_off(row.op_id, new_safety, who)
    return False


#: The error code of an approval-off refusal for each fixed rule that had
#: its own code before the fixed rules were named. Every other rule gets
#: ``approval_off_fixed_rule``.
_FIXED_RULE_CODES: Final[Mapping[str, PolicyEditErrorCode]] = {
    DESTRUCTIVE_WAITS: "approval_off_destructive",
    CALLER_ADDRESS_WAITS: "approval_off_caller_address",
    RIGHTS_CHANGE_WAITS: "approval_off_rights_change",
    POLICY_CHANGE_WAITS: "approval_off_rights_change",
}


def _refuse_for_fixed_rule(row: EndpointDescriptor) -> None:
    """With the switch ``CUSTOM_POLICY`` on, refuse "approval off" when a fixed rule holds *row*.

    The error names the rule id. With the switch off this refuses nothing;
    the checks of today decide.
    """
    if not custom_policy_on(get_settings()):
        return
    rule = fixed_rule_of_operation(row)
    if rule is None:
        return
    raise OpPolicyEditError(
        _FIXED_RULE_CODES.get(rule, "approval_off_fixed_rule"),
        f"approval cannot be turned off for {row.op_id!r}: the fixed rule {rule} holds. "
        f"{FIXED_RULES[rule]} No policy and no admin can lower a fixed rule.",
    )


def _check_may_turn_approval_off(op_id: str, new_safety: str, who: _Requester) -> None:
    """Refuse turning approval off unless every condition of the rule holds."""
    if new_safety == "destructive":
        raise OpPolicyEditError(
            "approval_off_destructive",
            f"approval cannot be turned off for {op_id!r}: it is a destructive "
            "operation, and a destructive operation always waits for approval.",
        )
    if not who.operator.platform_admin:
        raise OpPolicyEditError(
            "approval_off_needs_platform_admin",
            f"only a platform admin can turn approval off for {op_id!r}. A tenant "
            "admin can only make an operation stricter.",
        )
    if not (who.reason and who.reason.strip()):
        raise OpPolicyEditError(
            "approval_off_needs_reason",
            f"turning approval off for {op_id!r} needs a reason. Pass a non-empty `reason`.",
        )
    if not who.person_present:
        minutes = max(who.max_age_seconds // 60, 1)
        raise OpPolicyEditError(
            "approval_off_needs_fresh_sign_in",
            "turning approval off needs a person with a fresh sign-in. Sign in "
            f"again (`meho login`) and retry within {minutes} minutes, or use the "
            "console. An API token, a service principal or an agent cannot do it.",
        )


async def apply_policy_edit(
    session: AsyncSession,
    *,
    row: EndpointDescriptor,
    scope_tenant_id: UUID | None,
    operator: Operator,
    safety_level: str | None,
    requires_approval: bool | None,
    reason: str | None,
    person_present: bool,
    tighten_only: bool,
    max_age_seconds: int,
) -> PolicyEditResult:
    """Check one risk level / approval edit and store it as an override.

    *row* holds the classification; it is never changed. *scope_tenant_id*
    is where the override is stored: a tenant UUID (that tenant only) or
    ``None`` (the whole install). Raises :class:`OpPolicyEditError` when a
    rule refuses the edit; nothing is written then. Edits of the same
    operation run one at a time (:func:`_lock_operation`), so the checks
    see the edit before them.
    """
    if (refusal := reason_refusal(reason)) is not None:
        raise OpPolicyEditError("reason_looks_like_secret", refusal)
    key = OpKey.of(row)
    await _lock_operation(session, key)
    overrides = (await load_overrides(session, tenant_id=scope_tenant_id, keys=[key])).get(key, [])
    mine, others = _split(overrides, scope_tenant_id)
    old = effective_policy(row.safety_level, row.requires_approval, overrides)
    who = _Requester(operator, reason, person_present, tighten_only, max_age_seconds)
    tenants: list[_TenantScope] = []
    if scope_tenant_id is None:
        tenants = await _tenant_scopes(
            session, key, code_safety=row.safety_level, code_approval=row.requires_approval
        )

    safety_field = mine.safety_level if mine is not None else None
    if safety_level is not None:
        safety_field = _new_safety_field(
            row=row, old=old, requested=safety_level, tighten_only=tighten_only
        )
    new_safety = effective_policy(
        row.safety_level, row.requires_approval, [*others, _probe(safety_field)]
    ).safety_level
    approval_field = mine.requires_approval if mine is not None else None
    if requires_approval is not None:
        approval_field = _new_approval_field(
            row=row,
            others=others,
            tenants=tenants,
            requested=requires_approval,
            new_safety=new_safety,
            who=who,
        )
    candidate = OperationPolicyOverride(safety_level=safety_field, requires_approval=approval_field)
    new = effective_policy(row.safety_level, row.requires_approval, [*others, candidate])
    # Every edit that ends approval passes the same checks, also one that
    # only removes an override or lowers a raised risk level, and one that
    # ends approval for a tenant's own copy of a built-in operation.
    lost = _tenants_losing_approval(tenants, before=mine, after=candidate)
    _refuse_unless_may_end_approval(
        row, row.op_id, old=old, new=new, lost=lost, who=who, tenants=tenants
    )
    await _store(
        session,
        key=key,
        mine=mine,
        scope_tenant_id=scope_tenant_id,
        safety_field=safety_field,
        approval_field=approval_field,
        reason=reason,
        operator=operator,
        approval_edited=requires_approval is not None,
    )
    return PolicyEditResult(
        changes=_changes(
            old,
            new,
            safety_touched=safety_level is not None,
            approval_touched=requires_approval is not None,
        ),
        scope=_scope_label(scope_tenant_id),
        approval_ended_for_tenants=lost,
    )


def _scope_label(scope_tenant_id: UUID | None) -> Literal["tenant", "install"]:
    return "install" if scope_tenant_id is None else "tenant"


def _changes(
    old: EffectivePolicy, new: EffectivePolicy, *, safety_touched: bool, approval_touched: bool
) -> dict[str, dict[str, Any]]:
    """The old and new effective values for the audit row."""
    changes: dict[str, dict[str, Any]] = {}
    if safety_touched or new.safety_level != old.safety_level:
        changes["safety_level"] = {"old": old.safety_level, "new": new.safety_level}
    if approval_touched or new.requires_approval != old.requires_approval:
        changes["requires_approval"] = {"old": old.requires_approval, "new": new.requires_approval}
    return changes


async def remove_override(
    session: AsyncSession,
    *,
    key: OpKey,
    scope_tenant_id: UUID | None,
    operator: Operator,
    reason: str | None,
    person_present: bool,
    max_age_seconds: int,
) -> PolicyEditResult:
    """Delete the override of one scope; return what changed there.

    *scope_tenant_id* names the override: a tenant UUID or ``None`` for
    the install-wide one. The caller checks that *operator* may act on
    that scope. When the removal ends approval in that scope, or for a
    tenant that an install-wide override reaches, it passes the same
    checks as turning approval off. Raises :class:`OverrideNotFoundError`
    when the scope has no override. Removals and edits of the same
    operation run one at a time (:func:`_lock_operation`), also across
    scopes, so two removals cannot both pass on each other's row.
    """
    if (refusal := reason_refusal(reason)) is not None:
        raise OpPolicyEditError("reason_looks_like_secret", refusal)
    await _lock_operation(session, key)
    overrides = (await load_overrides(session, tenant_id=scope_tenant_id, keys=[key])).get(key, [])
    mine, others = _split(overrides, scope_tenant_id)
    if mine is None:
        raise OverrideNotFoundError(key.op_id, scope_tenant_id)
    descriptor = await _scope_descriptor(session, key, scope_tenant_id)
    code_safety, code_approval = _classification_of(descriptor)
    old = effective_policy(code_safety, code_approval, overrides)
    new = effective_policy(code_safety, code_approval, others)
    tenants: list[_TenantScope] = []
    if scope_tenant_id is None:
        tenants = await _tenant_scopes(
            session, key, code_safety=code_safety, code_approval=code_approval
        )
    lost = _tenants_losing_approval(tenants, before=mine, after=None)
    who = _Requester(operator, reason, person_present, False, max_age_seconds)
    _refuse_unless_may_end_approval(
        descriptor, key.op_id, old=old, new=new, lost=lost, who=who, tenants=tenants
    )
    await session.delete(mine)
    await session.flush()
    return PolicyEditResult(
        changes=_changes(
            old,
            new,
            safety_touched=mine.safety_level is not None,
            approval_touched=mine.requires_approval is not None,
        ),
        scope=_scope_label(scope_tenant_id),
        approval_ended_for_tenants=lost,
    )


def _probe(safety_field: str | None) -> OperationPolicyOverride:
    """A throw-away override carrying only *safety_field*, for computing a level."""
    return OperationPolicyOverride(safety_level=safety_field, requires_approval=None)


async def _store(
    session: AsyncSession,
    *,
    key: OpKey,
    mine: OperationPolicyOverride | None,
    scope_tenant_id: UUID | None,
    safety_field: str | None,
    approval_field: bool | None,
    reason: str | None,
    operator: Operator,
    approval_edited: bool,
) -> None:
    """Write, update or delete the override of this scope.

    A row that keeps a category or labels is kept, also when the edit
    leaves no risk level and no approval in it.
    """
    if safety_field is None and approval_field is None:
        if mine is not None and mine.category is None and not mine.labels:
            await session.delete(mine)
            return
        if mine is None:
            return
    if mine is None:
        mine = OperationPolicyOverride(
            tenant_id=scope_tenant_id,
            product=key.product,
            version=key.version,
            impl_id=key.impl_id,
            op_id=key.op_id,
        )
        session.add(mine)
    elif not approval_edited and approval_field is False and mine.requires_approval is False:
        # This edit did not touch the approval exception. Keep who turned
        # approval off, when, and why; the audit row records this edit.
        mine.safety_level = safety_field
        await session.flush()
        return
    mine.safety_level = safety_field
    mine.requires_approval = approval_field
    mine.reason = reason.strip() if reason and reason.strip() else None
    mine.set_by_sub = operator.sub
    mine.set_at = datetime.now(UTC)
    await session.flush()


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


async def list_overrides(
    session: AsyncSession,
    *,
    operator: Operator,
    reduced_approval_only: bool,
) -> list[tuple[OperationPolicyOverride, EffectivePolicy]]:
    """Return the overrides *operator* may see, each with its effective policy.

    A tenant admin sees the install-wide overrides and their own tenant's.
    A platform admin sees every tenant's too. The effective policy of a row
    is what applies in the row's scope: the classification plus every
    override visible there. ``reduced_approval_only`` keeps only the
    overrides that turned approval off and where approval is really off.
    """
    stmt = select(OperationPolicyOverride)
    if not operator.platform_admin:
        stmt = stmt.where(_visible_scope(operator.tenant_id))
    if reduced_approval_only:
        stmt = stmt.where(OperationPolicyOverride.requires_approval.is_(False))
    stmt = stmt.order_by(
        OperationPolicyOverride.impl_id,
        OperationPolicyOverride.version,
        OperationPolicyOverride.op_id,
        OperationPolicyOverride.set_at,
    )
    rows = list((await session.execute(stmt)).scalars().all())
    report = [(row, await _scope_policy(session, row)) for row in rows]
    if reduced_approval_only:
        report = [(row, policy) for row, policy in report if not policy.requires_approval]
    return report


async def _scope_policy(session: AsyncSession, row: OperationPolicyOverride) -> EffectivePolicy:
    """Return the effective policy of *row*'s operation in *row*'s scope.

    The same steps as dispatch (:func:`effective_policy_map`): the
    overrides, then the classification (with the ``POLICY_CLASSIFICATION``
    switch on), then the floors. So the report never lists approval as off
    for an operation that a classification entry or a floor still makes
    wait, and ``rule_ref`` says which entry decided it. With no descriptor
    (the operation is gone) the lowest values apply, so only the overrides
    count.
    """
    key = OpKey(row.product, row.version, row.impl_id, row.op_id)
    descriptor = await _scope_descriptor(session, key, row.tenant_id)
    if descriptor is None:
        overrides = await load_overrides(session, tenant_id=row.tenant_id, keys=[key])
        return effective_policy("safe", False, overrides.get(key, []))
    policies = await effective_policy_map(session, tenant_id=row.tenant_id, rows=[descriptor])
    return policies[key]


def _classification_of(descriptor: EndpointDescriptor | None) -> tuple[str, bool]:
    """Return the classification of *descriptor*, the row of one scope.

    With no descriptor (the operation is gone) the lowest values apply, so
    only the overrides count.
    """
    if descriptor is None:
        return "safe", False
    return descriptor.safety_level, descriptor.requires_approval


async def _scope_descriptor(
    session: AsyncSession, key: OpKey, tenant_id: UUID | None
) -> EndpointDescriptor | None:
    """Return the descriptor row of *key* as seen from *tenant_id*'s scope.

    That is the scope's own descriptor row when the tenant has one, else
    the built-in row, else ``None``.
    """
    descriptors = (
        (
            await session.execute(
                select(EndpointDescriptor).where(
                    _key_clause(EndpointDescriptor, key),
                    or_(
                        EndpointDescriptor.tenant_id.is_(None),
                        EndpointDescriptor.tenant_id == tenant_id,
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    return next(
        (d for d in descriptors if d.tenant_id is not None),
        next(iter(descriptors), None),
    )
