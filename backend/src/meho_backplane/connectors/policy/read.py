# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``policy.read`` operation: the tenant's policy for an Admin's own assistant.

An Admin who works with a personal AI assistant asks it to read the policy
in force, to draft a change and to ask for the import (``policy.apply``).
This operation is the first step. It answers with the stored policy of the
caller's tenant as a ``policy: v1`` file, the hash an import names as
``based_on``, and a short summary of what the policy does. It writes
nothing.

Who may call it (:func:`policy_read_refusal`):

* only a person in the web console, or a person's own token used by a tool.
  An agent login, a service login, a runner, a hosted agent run (also one
  the Admin started) and a login that MEHO's own code builds are refused.
  They never get an empty policy instead;
* the person needs the ``tenant_admin`` role; a platform admin counts as
  one. The policy gate checks both before the call runs or waits, and the
  handler checks both again. A large answer is stored, and each read of it
  with ``result_query`` checks both once more (:func:`policy_read_denial`).

The tenant comes from the caller's login. The operation takes no
parameters, so nobody can name another tenant or the install. The answer
shows two values of the install's policy that the Policy page of the web
console shows a tenant admin too: the outer limit for each kind of agent,
and the stricter approvers by level (the higher role of both policies).

A stored policy that MEHO cannot read is an error, never a part of a
policy. A secret that someone typed into the policy is hidden in the file.
Then ``has_hidden_values`` is true and ``note`` says not to import that
text again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from meho_backplane.auth.caller_kind import caller_kind
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.connectors.policy.apply import GROUP_KEY, GROUP_WHEN_TO_USE
from meho_backplane.connectors.policy.classify import POLICY_REGISTRY_CONNECTOR_ID
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations._secret_values import hide_secret_values
from meho_backplane.operations.role_floors import role_floor_denial
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.policy.agent_rules import (
    ROLE_LIMITS,
    RULE_CALLERS,
    RULE_ROLES,
    AgentRule,
    read_rules_from_document,
    rule_for,
)
from meho_backplane.policy.approvals_part import stricter_approvals
from meho_backplane.policy.document import (
    POLICY_VERSION,
    PolicyFile,
    canonical_sha256,
    parse_policy_file,
)
from meho_backplane.policy.limits import LIMIT_LEVELS, PolicyLimits, agent_limit
from meho_backplane.policy.risk_levels import stored_risk_levels
from meho_backplane.policy.service import builtin_install_document, export_policy
from meho_backplane.policy.store import _documents
from meho_backplane.redaction import apply_connector_boundary_redaction

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = [
    "HIDDEN_VALUES_NOTE",
    "POLICY_READ_OP_ID",
    "READ_NEEDS_PERSON",
    "READ_NEEDS_TENANT",
    "STORED_POLICY_NOT_READABLE",
    "policy_read",
    "policy_read_denial",
    "policy_read_refusal",
    "register_policy_read_operation",
]

#: The op id of the read.
POLICY_READ_OP_ID: Final[str] = "policy.read"

#: Why a read was refused: the caller is not a person or a person's own tool.
READ_NEEDS_PERSON: Final[str] = (
    "Only a person can read the policy with this operation: an Admin in the web console, "
    "or a tool that uses the Admin's own login. An agent login, a service login and a "
    "hosted agent run cannot."
)

#: Why a read was refused: the person has not chosen a tenant yet.
READ_NEEDS_TENANT: Final[str] = "Choose a tenant first. Then you can read its policy."

#: Why a read failed: a stored policy (the tenant's or the install's) cannot be read.
STORED_POLICY_NOT_READABLE: Final[str] = (
    "MEHO cannot read the stored policy, so it shows no part of it. Ask a platform admin "
    "to import a valid policy file again."
)

#: What the answer says when a secret was hidden in the file.
HIDDEN_VALUES_NOTE: Final[str] = (
    "The stored policy holds a value that looks like a secret, and MEHO hid it in "
    "policy_file. Do not import this text again: the import would store the mark in place "
    "of the value. Remove the value from the policy first."
)

#: The kinds of caller that may read: a person, or a person's own token used by a tool.
_READERS: Final[frozenset[str]] = frozenset({"person", "personal_agent"})

PARAMETER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {},
    "examples": [{}],
}

_LEVEL_BY_ROLE: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": {"type": "string", "enum": list(LIMIT_LEVELS)},
}
_BY_AGENT: Final[dict[str, Any]] = {
    "type": "object",
    "required": list(RULE_CALLERS),
}

_SUMMARY_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "description": "What the policy does, in short.",
    "properties": {
        "agents_run_at_once_up_to": {
            **_BY_AGENT,
            "properties": dict.fromkeys(RULE_CALLERS, _LEVEL_BY_ROLE),
            "description": (
                "For each kind of agent and each role: the highest risk level that runs "
                "without a person, on a connector that no rule names. It is inside the "
                "outer limit."
            ),
        },
        "outer_limits": {
            **_BY_AGENT,
            "properties": {
                caller: {"type": "string", "enum": list(LIMIT_LEVELS)} for caller in RULE_CALLERS
            },
            "description": (
                "The highest level a tenant's agent rule may allow. Read-only: only a "
                "platform admin changes it."
            ),
        },
        "stricter_approvers": {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "description": "The lowest role that approves a level, where it is above the default.",
        },
        "counts": {
            "type": "object",
            "additionalProperties": {"type": "integer"},
            "description": "How many entries each part of the tenant's policy holds.",
        },
    },
    "required": ["agents_run_at_once_up_to", "outer_limits", "stricter_approvers", "counts"],
}

RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "scope": {"type": "string", "enum": ["tenant"], "description": "Always your own tenant."},
        "stored": {
            "type": "boolean",
            "description": "False when your tenant has no policy of its own.",
        },
        "policy_file": {
            "type": "string",
            "description": "The stored policy as a policy: v1 file (YAML text).",
        },
        "based_on": {
            "type": "string",
            "description": "The SHA-256 of the stored policy; pass it to policy.apply as based_on.",
        },
        "has_hidden_values": {
            "type": "boolean",
            "description": "True when a secret was hidden in policy_file. Do not import that text.",
        },
        "note": {"type": ["string", "null"], "description": "What to do first, or null."},
        "summary": _SUMMARY_SCHEMA,
    },
    "required": [
        "scope",
        "stored",
        "policy_file",
        "based_on",
        "has_hidden_values",
        "note",
        "summary",
    ],
}

_DESCRIPTION = (
    "Read the policy of your tenant: the stored policy file, the hash to base a change on, "
    "and a short summary of what runs without a person. Only an Admin, in the web console "
    "or with a tool that uses the Admin's own login. Writes nothing."
)

_LLM_INSTRUCTIONS: Final[dict[str, Any]] = {
    "when_to_call": (
        "An Admin asks what the policy of the tenant says, or wants to change it. Call this "
        "before you draft a change, so that the draft keeps every entry that is there."
    ),
    "preconditions": (
        "Needs the tenant_admin role and the Admin's own login. An agent login, a service "
        "login and a hosted agent run are refused."
    ),
    "output_shape": (
        "{'scope', 'stored', 'policy_file', 'based_on', 'has_hidden_values', 'note', 'summary'}"
    ),
    "next_step": (
        "Change only what the Admin asked for and keep the rest: an import replaces the whole "
        "policy. Show the Admin the change. Then call policy.apply with scope tenant, the new "
        "file, its SHA-256 and this based_on. The import waits until an Admin approves it in "
        "the web console (/ui/approvals)."
    ),
}


def policy_read_refusal(operator: Operator, params: dict[str, Any]) -> str | None:
    """Why *operator* may not read the policy with this operation, or ``None``.

    The policy gate runs it on every path, for every kind of login, before
    the call runs or waits (``register_requester_check``). It names the
    callers that may read, so a new kind of caller is refused.
    """
    del params  # the operation takes none
    if caller_kind(operator, resolve_actor_sub()) not in _READERS:
        return READ_NEEDS_PERSON
    if not operator.tenant_chosen:
        return READ_NEEDS_TENANT
    return None


def policy_read_denial(operator: Operator) -> str | None:
    """Why *operator* may not see the policy now, or ``None``: the kind of caller and the role.

    The handler runs it, and every read of a stored answer runs it again
    (``register_stored_result_check``).
    """
    return policy_read_refusal(operator, {}) or role_floor_denial(
        POLICY_READ_OP_ID, operator.effective_tenant_role
    )


def _count(value: Any) -> int:
    return len(value) if isinstance(value, Sequence) and not isinstance(value, str) else 0


def _runs_up_to(rules: Sequence[AgentRule], role: str, caller: str, limit: str) -> str:
    """The highest level that runs at once for *caller* of *role*, on a connector no rule names."""
    general = [rule for rule in rules if not rule.connectors]
    rule = rule_for(general, role, "any", caller=caller)
    if rule is None:
        return LIMIT_LEVELS[0]
    return min((rule.up_to, limit, ROLE_LIMITS[role]), key=LIMIT_LEVELS.index)


def _check_limits(install: Any) -> None:
    """Raise ``ValueError`` when the install's policy or its ``limits`` part cannot be read.

    :func:`~meho_backplane.policy.limits.agent_limit` answers ``safe`` for
    such a part, which is right for a decision. Here it would show a limit
    that nobody set.
    """
    if not isinstance(install, Mapping):
        raise ValueError(STORED_POLICY_NOT_READABLE)
    if install.get("limits") is None:
        return
    try:
        PolicyLimits.model_validate(install["limits"])
    except ValidationError:
        raise ValueError(STORED_POLICY_NOT_READABLE) from None


def _check_stored_parts(tenant: Mapping[str, Any]) -> None:
    """Raise ``ValueError`` when a part of the tenant's stored policy has a wrong shape.

    The export leaves out each empty value, so ``classifications: false`` or
    ``bindings: ""`` would look like a policy without that part. This checks
    the parts as stored, before the export. A part that is ``None`` is not
    set.
    """
    parts = {key: part for key, part in tenant.items() if part is not None}
    try:
        PolicyFile.model_validate({"policy": POLICY_VERSION, **parts})
    except ValidationError:
        raise ValueError(STORED_POLICY_NOT_READABLE) from None


def _summary(
    install: Mapping[str, Any], tenant: Mapping[str, Any] | None, risk_level_edits: int
) -> dict[str, Any]:
    """What the two stored policies do together for this tenant.

    Raises ``ValueError`` when a stored part cannot be read.
    """
    _check_limits(install)
    rules, mistakes = read_rules_from_document(tenant)
    stricter = stricter_approvals(install, tenant)
    if mistakes or stricter.not_readable:
        raise ValueError(STORED_POLICY_NOT_READABLE)
    document = tenant or {}
    limits = {caller: agent_limit(install, caller) for caller in RULE_CALLERS}
    return {
        "agents_run_at_once_up_to": {
            caller: {role: _runs_up_to(rules, role, caller, limits[caller]) for role in RULE_ROLES}
            for caller in RULE_CALLERS
        },
        "outer_limits": limits,
        "stricter_approvers": dict(stricter.levels),
        "counts": {
            "classifications": _count(document.get("classifications")),
            "agent_rules": len(rules),
            "agent_rules_for_named_connectors": sum(1 for rule in rules if rule.connectors),
            "operations_that_always_wait": _count(
                (document.get("approvals") or {}).get("operations")
            ),
            "bindings": _count(document.get("bindings")),
            "risk_level_edits": risk_level_edits,
        },
    }


def _checked_and_hidden(text: str, tenant: str) -> str:
    """*text* with every secret in it hidden, the way the dispatcher hides one in an answer.

    Raises ``ValueError`` when the import could not read *text*. Both need
    time for a large file, so the handler runs this in a worker thread.
    """
    if parse_policy_file(text.encode("utf-8"), read_risk_levels=True).model is None:
        raise ValueError(STORED_POLICY_NOT_READABLE)
    raw = {"policy_file": text}
    cleaned = apply_connector_boundary_redaction(
        raw, connector_id=POLICY_REGISTRY_CONNECTOR_ID, tenant=tenant, op=POLICY_READ_OP_ID
    ).redacted
    return str(hide_secret_values(POLICY_READ_OP_ID, cleaned, raw=raw)["policy_file"])


async def policy_read(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Return the stored policy of the operator's tenant and what it does.

    Op-id: ``policy.read``. Targetless and read-only. The tenant comes from
    *operator*, never from *params*. ``based_on`` is the hash of the policy
    that is read before the file: when an import lands in between, the hash
    is the older one, and an import of a draft made from this answer is
    refused.
    """
    del params  # the operation takes none
    refusal = policy_read_denial(operator)
    if refusal is not None:
        raise PermissionError(refusal)
    tenant_id = operator.tenant_id
    async with get_sessionmaker()() as session:
        install_row, tenant_row = await _documents(session, tenant_id)
        install = builtin_install_document() if install_row is None else install_row.document
        tenant = None if tenant_row is None else tenant_row.document
        if tenant_row is not None:
            if not isinstance(tenant, Mapping):
                raise ValueError(STORED_POLICY_NOT_READABLE)
            _check_stored_parts(tenant)
        edits = await stored_risk_levels(session, scope="tenant", tenant_id=tenant_id)
        summary = _summary(install, tenant, len(edits))
        try:
            based_on = canonical_sha256({} if tenant is None else tenant, scope="tenant")
            text = await export_policy(session, scope="tenant", tenant_id=tenant_id)
        except (TypeError, AttributeError):
            # A part with a wrong shape, for example a number in place of a list.
            raise ValueError(STORED_POLICY_NOT_READABLE) from None
    shown = await asyncio.to_thread(_checked_and_hidden, text, str(tenant_id))
    hidden = shown != text
    return {
        "scope": "tenant",
        "stored": tenant is not None,
        "policy_file": shown,
        "based_on": based_on,
        "has_hidden_values": hidden,
        "note": HIDDEN_VALUES_NOTE if hidden else None,
        "summary": summary,
    }


async def register_policy_read_operation(
    *,
    embedding_service: EmbeddingService | None = None,
) -> None:
    """Upsert the ``policy.read`` typed op."""
    await register_typed_operation(
        product="policy",
        version="1.x",
        impl_id="policy-registry",
        op_id=POLICY_READ_OP_ID,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        handler=policy_read,
        group_key=GROUP_KEY,
        when_to_use=GROUP_WHEN_TO_USE,
        summary="Read the policy file of your tenant and what it does.",
        description=_DESCRIPTION,
        parameter_schema=PARAMETER_SCHEMA,
        response_schema=RESPONSE_SCHEMA,
        tags=["policy", "read", "rights"],
        safety_level="safe",
        requires_approval=False,
        llm_instructions=_LLM_INSTRUCTIONS,
        embedding_service=embedding_service,
    )
