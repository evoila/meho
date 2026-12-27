# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What a policy file loosens: the ``loosening`` part of the import diff.

A file loosens the policy when a call that waits today can run, or when a
lower role can approve it. Such a change can hide in the file: a removed
rule can look strict and still let more run. So the plan lists each one as
``{"kind", "text", ...}``, and the preview, the approval window and the
command line show the list first:

* ``policy_readable_again``: a stored part cannot be read, so every call
  waits today; after the import the rules of the file count.
* ``stored_rules_not_readable``: MEHO cannot read a stored part that may hold
  rules or limits, so it cannot tell everything that the file loosens.
* ``approval_requirement_removed``: the rule that makes every call of an
  operation wait goes.
* ``approver_role_lowered``: a lower role may approve a level, or the rule of
  an operation asks for a lower role.
* ``approval_preview_removed``: the rule of an operation asks for no preview.
* ``restriction_removed``: a stricter agent rule goes, and a broader rule
  that is there today counts in its place.
* ``agent_rule_loosened``: an agent rule lets a kind of agent run more.
* ``limit_raised``: the install's outer limit for a kind of agent rises.
* ``runs_at_once`` and ``service_agent_runs_at_once``: how many operations
  start to run at once for a role. The operations are in the diff parts
  with the same names.
* ``standing_grant_exposed``: a standing grant that covers no call today can
  cover calls after the import, with the role its maker had at the create or
  with a lower role that they can have now.
* ``tenants_not_listed``: an install's file loosens something for every
  tenant, and the plan does not work out what that does in each one.

The list is a part of the plan's ``diff``. So an approval holds only for
the list the approver saw: the click and the run plan again and compare the
whole diff (:func:`~meho_backplane.connectors.policy.apply.plan_as_text`).

The line of an operation says what its rule asks for, not who may approve in
the end: the risk level of a call, which depends on the target and the
values, can need a higher role or make every call wait by itself.

The entries of ``classifications``, ``routing`` and ``bindings`` decide no
call, so a change of them loosens nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, ServicePrincipalGrant, Target
from meho_backplane.operations.attribute_rules import LEVELS
from meho_backplane.policy.agent_rules import (
    ROLE_LIMITS,
    RULE_CALLERS,
    RULE_ROLES,
    AgentRule,
    rule_for,
    rules_from_document,
)
from meho_backplane.policy.approvals_part import (
    DEFAULT_APPROVER,
    ROLES,
    OperationRule,
    Role,
    not_readable_in,
    operation_rules,
    stricter_approvals,
)
from meho_backplane.policy.approve_rule import role_with_article, roles_in_words
from meho_backplane.policy.classification import Scope
from meho_backplane.policy.limits import LIMIT_LEVELS, agent_limit
from meho_backplane.policy.model import AgentLimits, PolicyCells, decide
from meho_backplane.policy.store import connector_id_of

if TYPE_CHECKING:
    from meho_backplane.operations.decide_call import PolicyDocuments
    from meho_backplane.policy.level import LevelInForce

__all__ = ["exposed_grants", "loosening_items"]

#: Stands for every connector that no rule names. No connector id has this text.
_ANY_OTHER: Final[str] = "\0"

_CALLER_TEXT: Final[Mapping[str, str]] = {
    "personal_agent": "a personal agent",
    "service_agent": "a service agent",
}

_RUN_LISTS: Final[tuple[tuple[str, str], ...]] = (
    ("runs_at_once", "personal_agent"),
    ("service_agent_runs_at_once", "service_agent"),
)

_TENANTS_NOT_LISTED: Final[str] = (
    "This changes the policy of every tenant. This list does not say which operations of a "
    "tenant then run at once, and which standing grants of a tenant then cover calls."
)


_PLACE: Final[Mapping[Scope, str]] = {"install": "the install", "tenant": "this tenant"}


def _item(kind: str, text: str, **facts: Any) -> dict[str, Any]:
    return {"kind": kind, "text": text, **facts}


def _role_first(role: str) -> str:
    """The role with its article at the start of a sentence: ``An Operator``."""
    words = role_with_article(role)
    return words[0].upper() + words[1:]


# ---------------------------------------------------------------------------
# The approvals part
# ---------------------------------------------------------------------------


def _level_items(before: PolicyDocuments, after: PolicyDocuments) -> list[dict[str, Any]]:
    """Each risk level that a lower role may approve after the import."""
    old, new = stricter_approvals(*before).levels, stricter_approvals(*after).levels
    rules = operation_rules(*after).values()
    items: list[dict[str, Any]] = []
    for level in LEVELS:
        was = old.get(level, DEFAULT_APPROVER[level])
        now = new.get(level, DEFAULT_APPROVER[level])
        if ROLES.index(now) < ROLES.index(was):
            higher = any(ROLES.index(rule.approver) > ROLES.index(now) for rule in rules)
            items.append(
                _item(
                    "approver_role_lowered",
                    f"{_role_first(now)} may approve a {level} call. "
                    f"Today it needs {role_with_article(was)}."
                    + (" The rule of one operation can still need a higher role." * higher),
                    level=level,
                    before=was,
                    after=now,
                )
            )
    return items


def _operation_item(was: OperationRule, now: OperationRule | None) -> list[dict[str, Any]]:
    """What *now* loosens in the rule *was* of one operation.

    The text names only what the rule asks for. The level of a call is not
    known here, and it can need a higher role or make the call wait by itself.
    """
    if now is None:
        return [
            _item(
                "approval_requirement_removed",
                f"The approval rule of {was.op_id} goes. Today it makes every call wait and "
                f"asks for at least {role_with_article(was.approver)}. After the import only "
                "the risk level and the other rules decide. They can still make a call wait.",
                op_id=was.op_id,
                before=was.approver,
            )
        ]
    items: list[dict[str, Any]] = []
    if ROLES.index(now.approver) < ROLES.index(was.approver):
        items.append(
            _item(
                "approver_role_lowered",
                f"The approval rule of {was.op_id} asks for at least "
                f"{role_with_article(now.approver)}, today for at least "
                f"{role_with_article(was.approver)}. The risk level of a call can still need "
                "a higher role.",
                op_id=was.op_id,
                before=was.approver,
                after=now.approver,
            )
        )
    if was.preview and not now.preview:
        items.append(
            _item(
                "approval_preview_removed",
                f"The approval rule of {was.op_id} no longer asks for a preview on the card.",
                op_id=was.op_id,
            )
        )
    return items


def _approval_items(before: PolicyDocuments, after: PolicyDocuments) -> list[dict[str, Any]]:
    place = not_readable_in(*before)
    if place:
        return [
            _item(
                "policy_readable_again",
                f"The stored policy of {place} cannot be read, so today every call waits and "
                "only a Platform Admin approves. After the import the rules of this file count.",
            )
        ]
    items = _level_items(before, after)
    new_rules = operation_rules(*after)
    for op_id, rule in sorted(operation_rules(*before).items()):
        items.extend(_operation_item(rule, new_rules.get(op_id)))
    return items


# ---------------------------------------------------------------------------
# The agent rules and their limits
# ---------------------------------------------------------------------------


def _runs_up_to(rule: AgentRule | None, role: str, limit: str) -> str:
    """The highest level *rule* lets run, inside the outer limit and the limit of *role*."""
    if rule is None:
        return LIMIT_LEVELS[0]
    return min((rule.up_to, limit, ROLE_LIMITS[role]), key=LIMIT_LEVELS.index)


def _rule_change(
    caller: str, role: str, connector: str, sides: tuple[Any, ...]
) -> tuple[Any, ...] | None:
    """The key of one loosening, or ``None``: who, the two rules, the two levels, the kind."""
    old_rules, new_rules, old_limit, new_limit = sides
    was = rule_for(old_rules, role, connector, caller=caller)
    now = rule_for(new_rules, role, connector, caller=caller)
    up_to_was, up_to_now = _runs_up_to(was, role, old_limit), _runs_up_to(now, role, new_limit)
    if now is None or LIMIT_LEVELS.index(up_to_now) <= LIMIT_LEVELS.index(up_to_was):
        return None
    broader = was is not None and was.name != now.name and now in old_rules
    kind = "restriction_removed" if broader else "agent_rule_loosened"
    return kind, caller, role, was.name if was else None, now.name, up_to_was, up_to_now


def _rule_item(key: tuple[Any, ...], connectors: list[str]) -> dict[str, Any]:
    kind, caller, role, was, now, up_to_was, up_to_now = key
    named = [connector for connector in connectors if connector != _ANY_OTHER]
    places = ([", ".join(named)] if named else []) + (
        ["every connector that no rule names"] if _ANY_OTHER in connectors else []
    )
    who, where = f"{_CALLER_TEXT[caller]} of {role_with_article(role)}", " and ".join(places)
    if kind == "restriction_removed":
        text = (
            f"The stricter rule {was} no longer holds for {who} on {where}. The broader rule "
            f"{now} counts there: calls run at once up to {up_to_now}, today up to {up_to_was}."
        )
    else:
        text = (
            f"The rule {now} lets {who} run calls at once up to {up_to_now} on {where}. "
            f"Today they run up to {up_to_was}."
        )
    return _item(
        kind,
        text,
        caller=caller,
        role=role,
        rule=now,
        before=up_to_was,
        after=up_to_now,
        connectors=named,
        every_other_connector=_ANY_OTHER in connectors,
    )


def _agent_rule_items(before: PolicyDocuments, after: PolicyDocuments) -> list[dict[str, Any]]:
    """Each role and connector where the agent rules let more run after the import."""
    old_rules, new_rules = rules_from_document(before.tenant), rules_from_document(after.tenant)
    named = {name for rule in (*old_rules, *new_rules) for name in rule.connectors}
    found: dict[tuple[Any, ...], list[str]] = {}
    for caller in RULE_CALLERS:
        limits = (agent_limit(before.install, caller), agent_limit(after.install, caller))
        for role in RULE_ROLES:
            for connector in (*sorted(named), _ANY_OTHER):
                key = _rule_change(caller, role, connector, (old_rules, new_rules, *limits))
                if key is not None:
                    found.setdefault(key, []).append(connector)
    return [_rule_item(key, connectors) for key, connectors in found.items()]


def _limit_items(before: PolicyDocuments, after: PolicyDocuments) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for caller in RULE_CALLERS:
        was, now = agent_limit(before.install, caller), agent_limit(after.install, caller)
        if LIMIT_LEVELS.index(now) > LIMIT_LEVELS.index(was):
            items.append(
                _item(
                    "limit_raised",
                    f"The rules of a tenant may let {_CALLER_TEXT[caller]} run calls at once up "
                    f"to {now}. Today the limit is {was}.",
                    caller=caller,
                    before=was,
                    after=now,
                )
            )
    return items


def _run_list_items(sections: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One line for each role whose list of operations that start to run is not empty."""
    items: list[dict[str, Any]] = []
    for section, caller in _RUN_LISTS:
        lists = sections.get(section) or {}
        for role in RULE_ROLES:
            count = len(lists.get(role) or [])
            if count:
                what = "1 operation starts" if count == 1 else f"{count} operations start"
                who = f"{_CALLER_TEXT[caller]} of {role_with_article(role)}"
                items.append(
                    _item(section, f"{what} to run at once for {who}.", role=role, count=count)
                )
    return items


def _not_readable_item(scope: Scope) -> dict[str, Any]:
    return _item(
        "stored_rules_not_readable",
        f"MEHO cannot read the whole stored policy of {_PLACE[scope]}, so this list can miss "
        "something. A rule or a limit that MEHO cannot read can be stricter than this file.",
    )


def loosening_items(
    scope: Scope,
    before: PolicyDocuments,
    after: PolicyDocuments,
    *,
    sections: Mapping[str, Any],
    grants: Iterable[dict[str, Any]] = (),
    hides_rules: bool = False,
) -> list[dict[str, Any]]:
    """Every change from *before* to *after* that lets more run or a lower role approve.

    *sections* are the diff parts of the agent rules, with the run lists.
    *grants* are the lines of :func:`exposed_grants`. *hides_rules* is true
    when MEHO cannot read a stored part that may hold rules or limits: the list
    then says that it can miss something. The list is empty when the file
    loosens nothing.
    """
    unknown = [_not_readable_item(scope)] if hides_rules else []
    approvals = _approval_items(before, after)
    if scope == "install":
        items = [*unknown, *_limit_items(before, after), *approvals]
        return [*items, _item("tenants_not_listed", _TENANTS_NOT_LISTED)] if items else []
    return [
        *unknown,
        *approvals,
        *_agent_rule_items(before, after),
        *_run_list_items(sections),
        *grants,
    ]


# ---------------------------------------------------------------------------
# The standing grants
# ---------------------------------------------------------------------------


async def _live_grants(
    session: AsyncSession, tenant_id: uuid.UUID
) -> list[tuple[ServicePrincipalGrant, Target | None]]:
    """The live standing grants of the tenant, each with its target.

    A grant on a target that is gone, and a grant with the target selector
    of an older release, covers no call, so it is left out.
    """
    model = ServicePrincipalGrant
    stmt = (
        select(model, Target)
        .outerjoin(
            Target,
            and_(
                Target.id == model.target_id,
                Target.tenant_id == tenant_id,
                Target.deleted_at.is_(None),
            ),
        )
        .where(
            model.tenant_id == tenant_id,
            model.revoked_at.is_(None),
            or_(model.expires_at.is_(None), model.expires_at > datetime.now(UTC)),
            model.target_product.is_(None),
            model.target_name_pattern.is_(None),
            or_(model.target_id.is_(None), Target.id.is_not(None)),
        )
        .order_by(model.op_id, model.principal_sub, model.id)
    )
    return [(grant, target) for grant, target in (await session.execute(stmt)).tuples()]


def _never_covered(row: EndpointDescriptor) -> bool:
    """True when no standing grant covers *row*, whatever the policy says."""
    from meho_backplane.operations.call_level import is_open_row
    from meho_backplane.operations.service_grants import (
        never_covered_reason,
        per_call_approval_grant_reason,
    )

    if is_open_row(row):
        return never_covered_reason(row) is not None
    return per_call_approval_grant_reason(row.op_id, row) is not None


def _covers(
    grant: ServicePrincipalGrant,
    level: LevelInForce,
    documents: PolicyDocuments,
    rules: Mapping[str, OperationRule],
    role: Role,
) -> bool:
    """True when *grant* covers a call at *level* under *documents*, by the checks of a call.

    *role* is the role that the person who made the grant has at the call.
    """
    from meho_backplane.operations.approval_queue import ApprovePolicy
    from meho_backplane.operations.grant_creator import may_approve_call

    if not_readable_in(*documents):
        return False
    answer = decide(
        level.level,
        "service_agent",
        "Operator",
        PolicyCells.default(),
        AgentLimits(),
        rules.get(grant.op_id),
        "standing_grant",
        always_waits=level.always_waits,
    )
    return answer.rule == "model:standing_grant_runs" and may_approve_call(
        role, level.level, grant.op_id, ApprovePolicy(*documents)
    )


def _exposed_roles(
    grant: ServicePrincipalGrant,
    level: LevelInForce,
    before: tuple[PolicyDocuments, Mapping[str, OperationRule]],
    after: tuple[PolicyDocuments, Mapping[str, OperationRule]],
) -> list[Role]:
    """The roles of the maker with which *grant* covers calls after the import and not before.

    A call counts the maker with their role of now, never above the role
    stored at the create. So each role up to the stored one can be the one
    that counts. MEHO does not read the role of now here: the approve click
    and the run compare the plan, and a sign-in realm that does not answer
    must not change it. A grant with no known stored role covers no call.
    """
    if grant.creator_role not in ROLES:
        return []
    return [
        role
        for role in ROLES[: ROLES.index(grant.creator_role) + 1]
        if _covers(grant, level, *after, role) and not _covers(grant, level, *before, role)
    ]


def _grant_item(
    grant: ServicePrincipalGrant, target: Target | None, roles: list[Role]
) -> dict[str, Any]:
    place = "on one target" if target is not None else "with no target"
    text = f"The standing grant of {grant.principal_sub} for {grant.op_id} {place} can let calls "
    if grant.creator_role in roles:
        text += "run at once. Today it covers no call."
    else:
        text += (
            f"run at once if the person who made it is now only {roles_in_words(roles)}. "
            "Today that role is too low."
        )
    return _item(
        "standing_grant_exposed",
        text,
        grant_id=str(grant.id),
        op_id=grant.op_id,
        connector_id=grant.connector_id,
        principal_sub=grant.principal_sub,
        target=target.name if target is not None else None,
        maker_roles=roles,
    )


async def exposed_grants(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    rows: Iterable[EndpointDescriptor],
    *,
    before: PolicyDocuments,
    after: PolicyDocuments,
) -> list[dict[str, Any]]:
    """One line for each standing grant that covers calls with *after* and not with *before*.

    *rows* are the operations the tenant can use. The name of the target is
    in ``target`` only, not in the sentence: the short form of the card,
    which every MCP answer gets, leaves it out.
    """
    from meho_backplane.operations.call_level import call_level, with_stored_facts

    grants = await _live_grants(session, tenant_id)
    if not grants:
        return []
    by_name = {(connector_id_of(row), row.op_id): row for row in rows}
    old, new = (before, operation_rules(*before)), (after, operation_rules(*after))
    # Many grants share one answer, and each answer reads the whole policy.
    known: dict[tuple[Any, ...], list[Role]] = {}
    items: list[dict[str, Any]] = []
    for grant, target in grants:
        row = by_name.get((grant.connector_id, grant.op_id))
        if row is None or _never_covered(await with_stored_facts(tenant_id, row, session=session)):
            continue
        level = await call_level(tenant_id, row, target, machine=True, session=session)
        key = (grant.creator_role, grant.op_id, level.level, level.always_waits)
        if key not in known:
            known[key] = _exposed_roles(grant, level, old, new)
        if known[key]:
            items.append(_grant_item(grant, target, known[key]))
    return items
