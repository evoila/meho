# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``agents`` part of a tenant's policy file: rules for agents.

A personal agent is a person's own login used by a tool (the command line,
REST, MCP), not from the web console and not a hosted agent run. A service
agent is an agent login, a service login or a hosted agent run. A tenant
admin writes the rules in the tenant's file::

    agents:
      - name: admins-assistant
        caller: personal_agent            # personal_agent or service_agent
        roles: [Admin]                    # Reader, Operator, Admin
        up_to: dangerous                  # safe, caution or dangerous
        connectors: [vmware-rest-9.0]     # optional
        rights_changes: allow             # optional, only with connectors

The part is accepted with any state of the ``CUSTOM_POLICY`` switch.

* The install's file never holds ``agents``: it sets only the outer limits
  (:mod:`meho_backplane.policy.limits`).
* ``caller: person`` is refused: a person in the web console has no rules.
* ``up_to: destructive`` is refused: a ``destructive`` operation always
  waits for a person.
* A rule whose ``up_to`` is above the outer limit of its caller
  (:func:`~meho_backplane.policy.limits.agent_limit`) is refused.
* ``rights_changes: allow`` lets a rule allow changes of rights in the
  target systems of its ``connectors``. A rule without ``connectors``
  never allows them.

The new policy model reads the rules as cells
(:func:`~meho_backplane.policy.model.cells_of`). The import plan of the old
personal agent rules reads only the ``personal_agent`` rules
(:func:`rule_for`, :func:`runs_at_once_by_role`): a rule that names the
connector wins over a rule without ``connectors``. Between rules that match
equally, the stricter one wins: the lower ``up_to``; with the same
``up_to``, the rule that does not allow changes of rights. What counts is
the lowest of the rule, the outer limit and the role's own limit
(:data:`ROLE_LIMITS`): a person's agent never gets more than the person.

No call decision reads the rules in this version of MEHO. A stored part
that MEHO cannot read gives no rule.

Pure functions; no database, no settings.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Final

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from meho_backplane.instance_settings.schema import format_validation_errors
from meho_backplane.policy.classification import RISK_LEVELS, Scope
from meho_backplane.policy.limits import LIMIT_LEVELS

__all__ = [
    "AGENTS_IN_INSTALL_FILE",
    "ROLE_LIMITS",
    "RULE_CALLERS",
    "RULE_ROLES",
    "AgentRule",
    "RuleOp",
    "agent_rules_mistakes",
    "agents_diff",
    "allowed_level",
    "rule_for",
    "rule_lets_run",
    "rule_ref",
    "rules_above_limit",
    "rules_from_document",
    "runs_at_once_by_role",
    "stored_agents",
]

#: The roles a rule can name. A platform admin counts as ``Admin``.
RULE_ROLES: Final[tuple[str, ...]] = ("Reader", "Operator", "Admin")

#: How far a personal agent may go by the person's role: as far as the person alone.
ROLE_LIMITS: Final[Mapping[str, str]] = {
    "Reader": "safe",
    "Operator": "caution",
    "Admin": "dangerous",
}

#: The callers a rule can be for.
RULE_CALLERS: Final[tuple[str, ...]] = ("personal_agent", "service_agent")

_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")

#: The refusal of ``agents`` in the install's file.
AGENTS_IN_INSTALL_FILE: Final[str] = (
    "`agents` belongs to a tenant's policy file. The install's file sets only the outer "
    "limits (`limits`); each tenant admin sets the rules of the tenant inside them."
)

_log = structlog.get_logger(__name__)


class PolicyAgentRule(BaseModel):
    """``agents[]``: one rule for personal agents or service agents."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str
    caller: str
    roles: list[str] = Field(min_length=1, max_length=len(RULE_ROLES))
    up_to: str
    connectors: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(
        default=None, min_length=1, max_length=200
    )
    rights_changes: str | None = None

    @field_validator("name")
    @classmethod
    def _name_fits(cls, value: str) -> str:
        if not _NAME_RE.match(value):
            raise ValueError(
                "is not a rule name: use 1 to 63 lower case letters, digits, - and _, "
                "starting with a letter"
            )
        return value

    @field_validator("caller")
    @classmethod
    def _known_caller(cls, value: str) -> str:
        if value == "person":
            raise ValueError(
                "is `person`, which has no rules: a person in the web console runs caution "
                "at once and waits at dangerous. Use personal_agent or service_agent"
            )
        if value not in RULE_CALLERS:
            raise ValueError("is not a kind of caller; use personal_agent or service_agent")
        return value

    @field_validator("roles")
    @classmethod
    def _known_roles(cls, value: list[str]) -> list[str]:
        if any(role not in RULE_ROLES for role in value):
            raise ValueError(
                "names a role that does not exist; use "
                + ", ".join(RULE_ROLES)
                + " (a platform admin counts as Admin)"
            )
        if len(set(value)) != len(value):
            raise ValueError("names a role twice")
        return value

    @field_validator("up_to")
    @classmethod
    def _known_level(cls, value: str) -> str:
        if value == "destructive":
            raise ValueError(
                "is destructive. A destructive operation always waits for a person, and no "
                "rule lets it run; use caution or dangerous"
            )
        if value not in LIMIT_LEVELS:
            raise ValueError(
                "is not a level a rule can allow; use safe, caution or dangerous. "
                "A destructive operation always waits"
            )
        return value

    @field_validator("connectors")
    @classmethod
    def _connectors_once(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("names a connector twice")
        return value

    @field_validator("rights_changes")
    @classmethod
    def _known_rights_changes(cls, value: str | None) -> str | None:
        if value is not None and value != "allow":
            raise ValueError("is not a value it can have; use allow, or leave the key out")
        return value

    @model_validator(mode="after")
    def _rights_need_connectors(self) -> PolicyAgentRule:
        if self.rights_changes is not None and self.connectors is None:
            raise ValueError(
                "`rights_changes` needs `connectors`: a rule without connectors never "
                "allows changes of rights"
            )
        return self


@dataclass(frozen=True)
class AgentRule:
    """One readable rule. ``connectors`` is empty for a rule of every connector."""

    name: str
    roles: frozenset[str]
    up_to: str
    connectors: frozenset[str]
    rights_changes: bool
    caller: str = "personal_agent"


def rule_ref(rule: AgentRule) -> str:
    """The rule id that names *rule* in a plan, an explain answer or an audit row."""
    return f"tenant_rule:{rule.name}"


def _parse(raw: Any) -> tuple[list[PolicyAgentRule], list[str]]:
    """The rules of *raw* (the value of ``agents``) and one sentence per mistake."""
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["`agents` must be a list of rules."]
    rules: list[PolicyAgentRule] = []
    mistakes: list[str] = []
    for index, item in enumerate(raw):
        try:
            rules.append(PolicyAgentRule.model_validate(item))
        except ValidationError as exc:
            mistakes.extend(format_validation_errors(exc, ("agents", index)))
    if mistakes:
        return [], mistakes
    seen: dict[str, int] = {}
    for index, rule in enumerate(rules):
        if rule.name in seen:
            mistakes.append(
                f"`agents[{index}].name` repeats `agents[{seen[rule.name]}]`; give each "
                "rule its own name."
            )
        else:
            seen[rule.name] = index
    return ([], mistakes) if mistakes else (rules, [])


def stored_agents(raw: Any) -> Any:
    """The stored form of the value of ``agents``: only the keys that are set.

    A value with a mistake stays as written; :func:`agent_rules_mistakes`
    refuses it before anything is stored. ``null`` is stored as ``[]``, so
    the checks still see the key.
    """
    rules, mistakes = _parse(raw)
    if mistakes:
        return raw
    return [rule.model_dump(exclude_none=True) for rule in rules]


def agent_rules_mistakes(
    document: Mapping[str, Any], *, scope: Scope, limits: Mapping[str, str]
) -> list[str]:
    """The mistakes of the ``agents`` part of *document*, a valid file's stored form.

    *limits* holds the outer limit of each caller
    (:func:`~meho_backplane.policy.limits.agent_limit`). The check reads
    whether the file has the key ``agents``, not whether the part has a
    value.
    """
    if "agents" not in document:
        return []
    if scope == "install":
        return [AGENTS_IN_INSTALL_FILE]
    rules, mistakes = _parse(document["agents"])
    if mistakes:
        return mistakes
    return [
        f"`agents[{index}].up_to` is above the outer limit for {_KIND_NAMES[rule.caller]}: the "
        f"rule `{rule.name}` allows {rule.up_to}, the limit is {limits[rule.caller]}. Only a "
        "platform admin raises the limit, in the install's policy file."
        for index, rule in enumerate(rules)
        if LIMIT_LEVELS.index(rule.up_to) > LIMIT_LEVELS.index(limits[rule.caller])
    ]


#: The plain name of each caller of a rule.
_KIND_NAMES: Final[Mapping[str, str]] = {
    "personal_agent": "personal agents",
    "service_agent": "service agents",
}


def _readable(rule: PolicyAgentRule) -> AgentRule:
    return AgentRule(
        name=rule.name,
        roles=frozenset(rule.roles),
        up_to=rule.up_to,
        connectors=frozenset(rule.connectors or ()),
        rights_changes=rule.rights_changes == "allow",
        caller=rule.caller,
    )


def rules_from_document(document: Any, *, place: str = "tenant:agents") -> list[AgentRule]:
    """The rules of a stored tenant *document*. A part MEHO cannot read gives no rule.

    Such a part gets one warning that names *place*. The outer limit is
    not applied here: :func:`allowed_level` applies it.
    """
    raw = document.get("agents") if isinstance(document, Mapping) else None
    rules, mistakes = _parse(raw)
    if mistakes:
        _log.warning(
            "policy_agent_rules_not_readable",
            place=place,
            message=(
                f"MEHO cannot read the stored rules at {place}, so no rule counts. "
                "Import the tenant's policy file again."
            ),
        )
        return []
    return [_readable(rule) for rule in rules]


def _strictness(rule: AgentRule) -> tuple[int, bool]:
    return LIMIT_LEVELS.index(rule.up_to), rule.rights_changes


def rule_for(rules: Iterable[AgentRule], role: str, connector_id: str) -> AgentRule | None:
    """The rule that counts for a personal agent of *role* calling *connector_id*.

    A rule that names the connector wins over a rule without
    ``connectors``. Between rules that match equally, the stricter one
    wins: the lower ``up_to``; with the same ``up_to``, the rule that does
    not allow changes of rights. Only the ``personal_agent`` rules count.
    """
    of_role = [rule for rule in rules if role in rule.roles and rule.caller == "personal_agent"]
    named = [rule for rule in of_role if connector_id in rule.connectors]
    candidates = named or [rule for rule in of_role if not rule.connectors]
    return min(candidates, key=_strictness, default=None)


def allowed_level(rule: AgentRule, role: str, limit: str) -> str:
    """The highest level *rule* lets run at once: the lowest of the rule, *limit* and the role."""
    levels = (rule.up_to, limit, ROLE_LIMITS[role])
    return min(levels, key=LIMIT_LEVELS.index)


@dataclass(frozen=True)
class RuleOp:
    """What the rule check needs to know about one operation.

    ``level`` is the level the rule compares with: the operation's risk
    level, raised by the policy, and ``dangerous`` for an operation with
    the plain "always ask" mark. ``keeps_waiting`` is true when a check
    that no rule lowers makes every call wait (a fixed rule, a per-call
    approval, "always wait", a root shell, an operation that is hard to
    undo, a multi-step operation). ``lowest_role`` is the lowest role
    (of :data:`RULE_ROLES`) that may call the operation at all.
    """

    connector_id: str
    op_id: str
    level: str
    changes_rights: bool
    keeps_waiting: bool
    lowest_role: str = RULE_ROLES[0]


def rule_lets_run(rule: AgentRule, role: str, limit: str, op: RuleOp) -> bool:
    """True when *rule* lets a personal agent of *role* run *op* at once."""
    if op.keeps_waiting or op.level not in LIMIT_LEVELS:
        return False
    if RULE_ROLES.index(role) < RULE_ROLES.index(op.lowest_role):
        return False
    if op.changes_rights and not (rule.rights_changes and op.connector_id in rule.connectors):
        return False
    return LIMIT_LEVELS.index(op.level) <= LIMIT_LEVELS.index(allowed_level(rule, role, limit))


def runs_at_once_by_role(
    rules: Sequence[AgentRule],
    *,
    limit: str,
    ops: Iterable[RuleOp],
    before: Sequence[AgentRule] = (),
    before_ops: Iterable[RuleOp] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """For each role, the operations that start to run at once under *rules*.

    *ops* are the operations as the file classifies them, and *before_ops*
    the same operations as the stored policy classifies them (*ops* when
    ``None``). An operation that already runs at once under the stored
    rules (*before*) and the stored classifications is not listed, so an
    edit that changes neither the rules nor what waits lists none. Without
    a rule, a personal agent runs only ``safe`` operations at once, so a
    ``safe`` operation is never in the list. Each item names the
    connector, the operation, its level and the rule (:func:`rule_ref`).
    """

    def _runs(of: Sequence[AgentRule], role: str, op: RuleOp) -> AgentRule | None:
        rule = rule_for(of, role, op.connector_id)
        return rule if rule is not None and rule_lets_run(rule, role, limit, op) else None

    def _ran(role: str, op: RuleOp) -> bool:
        if op.level == RISK_LEVELS[0]:
            return not op.keeps_waiting
        return _runs(before, role, op) is not None

    new_ops = list(ops)
    old_of = (
        {(op.connector_id, op.op_id): op for op in before_ops} if before_ops is not None else None
    )
    out: dict[str, list[dict[str, str]]] = {role: [] for role in RULE_ROLES}
    for op in new_ops:
        if op.level == RISK_LEVELS[0]:
            continue
        old = op if old_of is None else old_of.get((op.connector_id, op.op_id))
        for role in RULE_ROLES:
            rule = _runs(rules, role, op)
            if rule is not None and (old is None or not _ran(role, old)):
                out[role].append(
                    {
                        "connector_id": op.connector_id,
                        "op_id": op.op_id,
                        "risk": op.level,
                        "rule": rule_ref(rule),
                    }
                )
    for items in out.values():
        items.sort(key=lambda item: (item["connector_id"], item["op_id"]))
    return out


def rules_above_limit(document: Any, limit: str, *, place: str) -> list[str]:
    """One sentence for each stored rule of *document* whose ``up_to`` is above *limit*.

    Only the ``personal_agent`` rules count. A stored part MEHO cannot read
    gets one sentence that says no rule counts.
    """
    raw = document.get("agents") if isinstance(document, Mapping) else None
    rules, mistakes = _parse(raw)
    if mistakes:
        return [f"The stored rules at {place} are not valid, so no rule counts."]
    return [
        f"`agents[{index}]` (`{rule.name}`) allows {rule.up_to}, above the new limit "
        f"{limit}. The rule counts only up to the new limit."
        for index, rule in enumerate(rules)
        if rule.caller == "personal_agent"
        and LIMIT_LEVELS.index(rule.up_to) > LIMIT_LEVELS.index(limit)
    ]


def _rule_key(item: Any) -> str:
    """The name of a stored rule; its whole text when the name is not text."""
    name = item.get("name") if isinstance(item, Mapping) else None
    if isinstance(name, str) and name:
        return name
    return json.dumps(["not-valid", item], sort_keys=True, default=str)


def _rules_by_name(raw: Any) -> dict[str, Any]:
    items = raw if isinstance(raw, list) else []
    return {_rule_key(item): item for item in items}


def agents_diff(before: Any, after: Any) -> dict[str, Any]:
    """The ``agents`` part of the import diff: added, changed and removed rules, by name.

    It is ``{}`` when neither side has a rule, so the diff of a policy
    without rules has no ``agents`` section. A stored rule that is not a
    mapping, or whose ``name`` is not text, keys on its whole text: the
    import shows it as removed.
    """
    old = _rules_by_name(before.get("agents") if isinstance(before, Mapping) else None)
    new = _rules_by_name(after.get("agents") if isinstance(after, Mapping) else None)
    if not old and not new:
        return {}
    return {
        "agents": {
            "added": [{"entry": rule} for name, rule in new.items() if name not in old],
            "changed": [
                {"before": old[name], "after": rule}
                for name, rule in new.items()
                if name in old and old[name] != rule
            ],
            "removed": [{"entry": rule} for name, rule in old.items() if name not in new],
        }
    }
