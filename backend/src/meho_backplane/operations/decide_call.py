# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The one decision for a call: run, wait for a person, or refuse.

:func:`decide_call` is what ``policy_gate`` asks after its own three
refusals (a revoked agent, a caller who may not ask, an MCP profile). It
reads the facts of one call (:class:`CallFacts`) and answers with a
:class:`~meho_backplane.db.models.PermissionVerdict` and a reason.

The order:

1. **Role refusals.** A person below the operation's role floor is refused
   (rule ``model:role_floor``). An agent login and a service login are not
   checked here: they wait or run by the model, and the person who approves
   is checked at the approval. In a hosted agent run the person's floor
   counts when the run's agent would run the call. An agent grant that
   refuses the call refuses it (``model:agent_grant_refused``); one that
   makes a ``safe`` call wait still does (``model:agent_grant_waits``). A call on a
   high-risk target of an imported operation whose facts nobody confirmed
   and that has no preview is refused (``model:unconfirmed_on_high_risk``).
2. **The level in force**
   (:func:`~meho_backplane.operations.call_level.call_level`): the level the operation was
   registered with, the stored raises of the install and the tenant, the
   declared steps, the high-risk mark of the target
   (:func:`~meho_backplane.targets.high_risk.is_high_risk`) and the preview
   fact (:func:`~meho_backplane.operations._preview.has_blast_radius_preview`).
   The fact "has a preview" comes from what the server registered, never
   from the call.
3. **Run or wait** (:func:`~meho_backplane.policy.model.decide`): the level,
   the caller column, the role, the agent rules, the outer limits and the
   operation rules of the stored policy files.
4. **A cover.** A waiting call of a service login may run under a live
   standing grant or a live run approval, by level only: never at
   ``destructive``. A Keycloak write in MEHO's own login realm is the one
   exception (:func:`~meho_backplane.operations.grant_cover_check.grant_cover_refusal`).

An **open row** is a typed or multi-step operation that leaves out one of
the nine facts (:func:`~meho_backplane.operations.attribute_rules.leaves_out_a_fact`).
Every connector package operation is one today. For an open row the code's
approval mark, a credential op class, an address parameter and the root
shell mark make the level at least ``dangerous``; no agent rule counts; and
a standing grant or a run approval covers it exactly as before this model,
also with the refusal of a fixed rule
(:func:`~meho_backplane.policy.fixed_rules.fixed_rule_for`).

A call with a rule for the call itself always waits, with no cover: one
that sets a parameter marked "wait when set", and one that handles a
credential by its input or by its connector's mark (for example a read
inside a guest machine through a generic call). A call whose input makes it
a delete counts at least as ``dangerous``.

A hosted agent run asks twice: once for the caller, once for the run's
agent in the ``service_agent`` column; the stricter answer wins.

Every answer keeps the rule that decided (``model:<rule>``) for the audit
row (:func:`~meho_backplane.policy.stamp.keep_rule`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final, cast

import structlog

from meho_backplane.auth.caller_kind import caller_kind
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole, is_human_principal
from meho_backplane.auth.permissions import resolve_verdict
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict
from meho_backplane.operations._preview import has_blast_radius_preview
from meho_backplane.operations.call_level import call_level, is_open_row
from meho_backplane.operations.role_floors import role_floor_denial
from meho_backplane.policy.approvals_part import Role, operation_rule_for
from meho_backplane.policy.fixed_rules import fixed_rule_for
from meho_backplane.policy.level import LevelInForce
from meho_backplane.policy.model import (
    AgentLimits,
    Cover,
    ModelAnswer,
    PolicyCells,
    cells_of,
    column_of,
    decide,
    stricter,
)
from meho_backplane.policy.stamp import RuleStamp, keep_rule
from meho_backplane.targets.high_risk import is_high_risk

__all__ = [
    "RULE_TEXTS",
    "CallFacts",
    "decide_call",
    "model_role",
]

_log = structlog.get_logger(__name__)

#: One plain sentence for each rule that can decide a call.
RULE_TEXTS: Final[dict[str, str]] = {
    "model:role_floor": "the caller's role is below the role this operation needs",
    "model:agent_grant_refused": "an agent grant refuses this call",
    "model:agent_grant_waits": "an agent grant makes this call wait for a person",
    "model:unconfirmed_on_high_risk": (
        "the target is high risk, and nobody has confirmed the facts of this imported "
        "operation, which has no preview; a person confirms them in the review drawer first"
    ),
    "model:read_scope": "the call is outside the read scope of this service login",
    "model:destructive_waits": "a destructive operation always waits for a person's approval",
    "model:always_waits": "every call of this operation waits for a person's approval",
    "model:operation_waits": "the policy file says this operation always waits for approval",
    "model:safe_runs": "a safe operation runs at once",
    "model:person_runs_caution": "a person in the web console runs a caution operation at once",
    "model:waits_for_person": "a person approves this call",
    "model:agent_cell_runs": "the agent rules let this kind of caller run this level",
    "model:above_limit_waits": (
        "the agent rules let it run, but the level is above the limit for this caller, "
        "so a person approves it"
    ),
    "model:standing_grant_runs": "a standing grant covers this call",
    "model:run_approval_runs": "a run approval covers this call",
    "model:console_rights_change": "an Admin's own change of rights in the web console",
}

_ROLE_OF: Final[dict[TenantRole, Role]] = {
    TenantRole.READ_ONLY: "Reader",
    TenantRole.OPERATOR: "Operator",
    TenantRole.TENANT_ADMIN: "Admin",
}


@dataclass(frozen=True)
class CallFacts:
    """What ``policy_gate`` knows about one call."""

    operator: Operator
    descriptor: EndpointDescriptor
    target: Any
    connector_id: str | None
    preview_hash: str | None = None
    params: dict[str, Any] | None = None
    decide_only: bool = False


def model_role(operator: Operator) -> Role:
    """The caller's role in the words of the model; a platform admin is ``Platform Admin``."""
    if operator.platform_admin:
        return "Platform Admin"
    return _ROLE_OF.get(operator.tenant_role, "Reader")


async def _policy_documents(operator: Operator) -> tuple[Any, Any]:
    """The install's and the tenant's stored policy files; the default file for the install."""
    from meho_backplane.policy.service import builtin_install_document
    from meho_backplane.policy.store import _documents

    async with get_sessionmaker()() as session:
        install, tenant = await _documents(session, operator.tenant_id)
    install_document = install.document if install is not None else builtin_install_document()
    return install_document, tenant.document if tenant is not None else None


def _unconfirmed_on_high_risk(descriptor: EndpointDescriptor, target: Any) -> bool:
    """An imported operation with facts nobody confirmed, no preview, on a high-risk target."""
    if descriptor.source_kind != "ingested" or target is None or not is_high_risk(target):
        return False
    if has_blast_radius_preview(descriptor.op_id):
        return False
    return descriptor.effect is None


@dataclass(frozen=True)
class _Inputs:
    level: LevelInForce
    role: Role
    cells: PolicyCells
    limits: AgentLimits
    op_rule: Any


def _ask(inputs: _Inputs, column: str, cover: Cover | None = None) -> ModelAnswer:
    return decide(
        inputs.level.level,
        cast("Any", column),
        inputs.role,
        inputs.cells,
        inputs.limits,
        inputs.op_rule,
        cover,
        always_waits=inputs.level.always_waits,
    )


def _reason(rule: str, level: LevelInForce) -> str:
    text = RULE_TEXTS.get(rule, rule)
    return f"{text} (level in force: {level.level}; {', '.join(level.reasons)}; rule {rule})"


def _stamp(rule: str, verdict: str) -> None:
    source, _, rule_id = rule.partition(":")
    keep_rule(
        RuleStamp(
            source=source,
            rule_id=rule_id,
            text=RULE_TEXTS.get(rule, rule),
            decided=True,
            verdict=verdict,
        )
    )


def _refuse(rule: str, reason: str) -> tuple[PermissionVerdict, str]:
    _stamp(rule, "deny")
    return PermissionVerdict.DENY, reason


def _agents(operator: Operator, actor_sub: str | None) -> list[Operator]:
    """The agent logins of a call: the caller when it is an agent, and a hosted run's agent."""
    agents: list[Operator] = []
    if operator.principal_kind is PrincipalKind.AGENT:
        agents.append(operator)
    if actor_sub is not None:
        agents.append(
            operator.model_copy(
                update={
                    "sub": actor_sub,
                    "principal_kind": PrincipalKind.AGENT,
                    "client_id": actor_sub,
                }
            )
        )
    return agents


async def _agent_grant_verdict(
    operator: Operator, descriptor: EndpointDescriptor, target: Any
) -> tuple[PermissionVerdict, str]:
    """The answer of the agent grant rows for an agent login."""
    target_id = getattr(target, "id", target) if target is not None else None
    async with get_sessionmaker()() as session:
        return await resolve_verdict(
            session=session,
            operator=operator,
            op_id=descriptor.op_id,
            safety_level=descriptor.safety_level,
            target_id=target_id,
        )


async def _agent_grant_waits(facts: CallFacts, actor_sub: str | None) -> bool:
    """True when an agent grant row makes a ``safe`` call wait, as before the policy model."""
    for agent in _agents(facts.operator, actor_sub):
        verdict, _ = await _agent_grant_verdict(agent, facts.descriptor, facts.target)
        if verdict is PermissionVerdict.NEEDS_APPROVAL:
            return True
    return False


async def _first_refusal(facts: CallFacts, actor_sub: str | None) -> tuple[str, str] | None:
    operator, descriptor = facts.operator, facts.descriptor
    for agent in _agents(operator, actor_sub):
        verdict, reason = await _agent_grant_verdict(agent, descriptor, facts.target)
        if verdict is PermissionVerdict.DENY:
            label = (
                f"agent {agent.sub} acting for {operator.sub}: " if agent is not operator else ""
            )
            return "model:agent_grant_refused", f"{label}{reason}"
    if _unconfirmed_on_high_risk(descriptor, facts.target):
        return "model:unconfirmed_on_high_risk", RULE_TEXTS["model:unconfirmed_on_high_risk"]
    return None


def _person_role_floor(facts: CallFacts) -> str | None:
    """Why a person below the operation's role may not run it, or ``None``.

    The floor holds for people. An agent login waits or is refused by its
    grant rows, and a service login waits or runs under a cover a person
    made; the person who approves is checked at the approval.
    """
    operator = facts.operator
    if not is_human_principal(operator):
        return None
    denial = role_floor_denial(facts.descriptor.op_id, operator.tenant_role)
    if denial is None:
        return None
    _log.info(
        "policy_gate_role_floor_denied",
        operator_sub=operator.sub,
        tenant_id=str(operator.tenant_id),
        op_id=facts.descriptor.op_id,
        actual_role=operator.tenant_role.value,
    )
    return f"{denial} (rule model:role_floor)"


async def _cover(facts: CallFacts, inputs: _Inputs) -> tuple[Cover, str] | None:
    """A live standing grant or run approval that covers a waiting service call."""
    from meho_backplane.operations._validate import _grant_or_run_approval
    from meho_backplane.operations.grant_cover_check import grant_cover_refusal

    if facts.connector_id is None:
        return None
    if is_open_row(facts.descriptor) and fixed_rule_for(facts.descriptor, facts.operator):
        # As before the policy model: no grant covers a fixed rule of an open row.
        return None
    if await grant_cover_refusal(
        facts.operator, facts.descriptor, facts.target, facts.connector_id, facts.params
    ):
        return None
    target_id_str = str(getattr(facts.target, "id", None)) if facts.target is not None else None
    cleared = await _grant_or_run_approval(
        operator=facts.operator,
        descriptor=facts.descriptor,
        target=facts.target,
        connector_id=facts.connector_id,
        target_id_str=target_id_str,
        preview_hash=facts.preview_hash,
        params=facts.params,
        decide_only=facts.decide_only,
    )
    return cleared


def _coverable(answer: ModelAnswer) -> bool:
    return answer.answer == "wait" and answer.rule not in (
        "model:destructive_waits",
        "model:always_waits",
        "model:operation_waits",
    )


async def _caller_answer(
    facts: CallFacts, inputs: _Inputs, column: str
) -> tuple[ModelAnswer, str | None]:
    """The caller's own answer, with a cover for a waiting service login."""
    answer = _ask(inputs, column)
    if (
        column == "service_agent"
        and facts.operator.principal_kind is PrincipalKind.SERVICE
        and _coverable(answer)
    ):
        found = await _cover(facts, inputs)
        if found is not None:
            covered = _ask(inputs, column, found[0])
            if covered.answer == "run":
                return covered, found[1]
    return answer, None


async def _answer(
    facts: CallFacts, inputs: _Inputs, own_column: str, actor_sub: str | None
) -> tuple[ModelAnswer, str | None]:
    """The model's answer; a hosted agent run takes the stricter of two answers."""
    if actor_sub is None:
        return await _caller_answer(facts, inputs, own_column)
    answer = _ask(inputs, "service_agent")
    if answer.answer == "wait" and facts.operator.principal_kind is not PrincipalKind.AGENT:
        return answer, None
    own, cover_reason = await _caller_answer(facts, inputs, own_column)
    return stricter(answer, own), cover_reason


async def _console_answer(
    facts: CallFacts, answer: ModelAnswer, level: LevelInForce
) -> tuple[PermissionVerdict, str | None] | None:
    """An Admin's own change of rights in the web console: run at once, refuse, or ``None``."""
    from meho_backplane.operations._validate import _console_rights_verdict

    console = await _console_rights_verdict(
        facts.operator,
        facts.descriptor,
        facts.target,
        facts.connector_id,
        facts.params,
        _reason(answer.rule, level),
    )
    if console is None:
        return None
    if console[0] is PermissionVerdict.DENY:
        return _refuse("model:role_floor", console[1] or "")
    _stamp("model:console_rights_change", "run")
    return console


async def _run(
    facts: CallFacts, answer: ModelAnswer, cover_reason: str | None
) -> tuple[PermissionVerdict, str | None]:
    from meho_backplane.operations._validate import _service_read_scope_denial

    if facts.operator.principal_kind is PrincipalKind.SERVICE and cover_reason is None:
        denial = await _service_read_scope_denial(operator=facts.operator, target=facts.target)
        if denial is not None:
            return _refuse("model:read_scope", denial)
    _stamp(answer.rule, "run")
    return PermissionVerdict.AUTO_EXECUTE, cover_reason


async def _wait(
    facts: CallFacts, answer: ModelAnswer, level: LevelInForce
) -> tuple[PermissionVerdict, str | None]:
    from meho_backplane.operations._validate import CREDENTIAL_WAIT_NOTE, _null_target_park_hint

    reason = _reason(answer.rule, level)
    if "credential_call" in level.reasons:
        reason = f"{reason}; {CREDENTIAL_WAIT_NOTE}"
    if (
        facts.operator.principal_kind is PrincipalKind.SERVICE
        and facts.connector_id is not None
        and _coverable(answer)
    ):
        hint = await _null_target_park_hint(
            operator=facts.operator,
            descriptor=facts.descriptor,
            target=facts.target,
            connector_id=facts.connector_id,
        )
        if hint is not None:
            reason = f"{reason}; {hint}"
    _stamp(answer.rule, "wait")
    return PermissionVerdict.NEEDS_APPROVAL, reason


async def _inputs(facts: CallFacts) -> _Inputs:
    machine = (
        facts.operator.principal_kind in (PrincipalKind.AGENT, PrincipalKind.SERVICE)
        or resolve_actor_sub() is not None
    )
    level = await call_level(
        facts.operator.tenant_id, facts.descriptor, facts.target, facts.params, machine=machine
    )
    install_document, tenant_document = await _policy_documents(facts.operator)
    cells, limits, _ = cells_of(install_document, tenant_document)
    return _Inputs(
        level=level,
        role=model_role(facts.operator),
        cells=PolicyCells.default() if is_open_row(facts.descriptor) else cells,
        limits=limits,
        op_rule=operation_rule_for(facts.descriptor.op_id, install_document, tenant_document),
    )


async def decide_call(facts: CallFacts) -> tuple[PermissionVerdict, str | None]:
    """Run, wait or refuse for one call; see the module text."""
    operator = facts.operator
    actor_sub = resolve_actor_sub()
    refusal = await _first_refusal(facts, actor_sub)
    if refusal is not None:
        return _refuse(*refusal)
    inputs = await _inputs(facts)
    own_column = column_of(caller_kind(operator, None)) or "personal_agent"
    floor = _person_role_floor(facts)
    if floor is not None and (actor_sub is None or _ask(inputs, "service_agent").answer == "run"):
        # A hosted agent run whose agent waits keeps waiting; the person who approves is checked.
        return _refuse("model:role_floor", floor)
    answer, cover_reason = await _answer(facts, inputs, own_column, actor_sub)
    if answer.answer == "wait" and own_column == "person" and actor_sub is None:
        console = await _console_answer(facts, answer, inputs.level)
        if console is not None:
            return console
    _log.info(
        "policy_gate_decided",
        operator_sub=operator.sub,
        principal_kind=operator.principal_kind.value,
        tenant_id=str(operator.tenant_id),
        op_id=facts.descriptor.op_id,
        level_in_force=inputs.level.level,
        level_reasons=list(inputs.level.reasons),
        answer=answer.answer,
        rule=answer.rule,
    )
    if (
        answer.answer == "run"
        and inputs.level.level == "safe"
        and await _agent_grant_waits(facts, actor_sub)
    ):
        answer = ModelAnswer("wait", "model:agent_grant_waits")
    if answer.answer == "run":
        return await _run(facts, answer, cover_reason)
    return await _wait(facts, answer, inputs.level)
