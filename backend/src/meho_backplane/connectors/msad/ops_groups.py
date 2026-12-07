# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""msad group ops — ``list`` / ``get`` / ``members`` (safe) + create and membership writes.

``add-member`` / ``remove-member`` are ``dangerous`` +
``requires_approval``: a group membership gives rights in the domain, so a
person must approve each change, also in the web interface. ``remove-member``
declares ``cannot_be_undone``: a call can remove MEHO's own account from the
group that lets it sign in, and then MEHO cannot add it back. ``create`` is
``dangerous`` + ``requires_approval`` and safe to run twice (an existing group
with the same sAMAccountName is returned, not created again); ``delete`` is
``dangerous`` + ``requires_approval``. Groups are driven by the
``ActiveDirectory`` module cmdlets (``Get-ADGroup`` / ``Get-ADGroupMember`` /
``Add-ADGroupMember`` / ``Remove-ADGroupMember`` / ``Remove-ADGroup``) over the
shared PowerShell-over-SSH transport.

PowerShell injection safety
---------------------------

The group identity and each member identity are interpolated only inside
single-quoted PowerShell literals via
:func:`~meho_backplane.connectors._shared.pwsh.ps_single_quote`; the member list
renders as a PowerShell array literal ``@('a','b')`` of escaped literals. Every
write cmdlet that would otherwise prompt -- ``Add-ADGroupMember`` /
``Remove-ADGroupMember`` / ``Remove-ADGroup`` -- carries ``-Confirm:$false`` so
the cmdlet's own interactive prompt does not hang the non-interactive
``-EncodedCommand`` run (the approval gate is MEHO's, not AD's).

References
----------

* ``Get-ADGroup`` / ``Get-ADGroupMember`` / ``Add-ADGroupMember`` /
  ``Remove-ADGroupMember`` / ``Remove-ADGroup`` / ``New-ADGroup``:
  https://learn.microsoft.com/en-us/powershell/module/activedirectory/
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from meho_backplane.connectors._shared.pwsh import ps_single_quote, pwsh_run
from meho_backplane.connectors.msad.ops import (
    SSH_TRANSPORT_NOTE,
    MsadOp,
    ad_list_read,
    validate_limit,
)
from meho_backplane.operations.attribute_rules import Credential

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.msad.connector import MsadConnector

__all__ = [
    "GROUP_OPS",
    "msad_group_add_member",
    "msad_group_create",
    "msad_group_delete",
    "msad_group_get",
    "msad_group_list",
    "msad_group_members",
    "msad_group_remove_member",
]

_GROUP_SELECT: str = (
    "SamAccountName, Name, GroupCategory, GroupScope, DistinguishedName, Description"
)
_MEMBER_SELECT: str = "SamAccountName, Name, objectClass, distinguishedName"


def _members_literal(members: list[Any]) -> str:
    """Render *members* as a PowerShell array literal of escaped single-quoted strings."""
    if not members or not all(isinstance(m, str) and m.strip() for m in members):
        raise ValueError("members must be a non-empty list of non-blank identity strings")
    return "@(" + ", ".join(ps_single_quote(m) for m in members) + ")"


async def msad_group_list(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.group.list`` — ``Get-ADGroup -Filter *`` (list, capped)."""
    limit = validate_limit(params.get("limit"))
    return await ad_list_read(
        connector,
        target,
        pipeline=(
            f"Get-ADGroup -Filter * -ResultSetSize {limit} -Properties Description "
            f"| Select-Object {_GROUP_SELECT}"
        ),
        operator=operator,
    )


async def msad_group_get(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.group.get`` — ``Get-ADGroup -Identity`` (one group)."""
    identity = ps_single_quote(params["identity"])
    result = await ad_list_read(
        connector,
        target,
        pipeline=(
            f"Get-ADGroup -Identity {identity} -Properties Description "
            f"| Select-Object {_GROUP_SELECT}"
        ),
        operator=operator,
    )
    return {"identity": params["identity"], **result}


async def msad_group_members(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.group.members`` — ``Get-ADGroupMember -Identity`` (list)."""
    identity = ps_single_quote(params["identity"])
    result = await ad_list_read(
        connector,
        target,
        pipeline=(f"Get-ADGroupMember -Identity {identity} | Select-Object {_MEMBER_SELECT}"),
        operator=operator,
    )
    return {"identity": params["identity"], **result}


async def msad_group_add_member(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.group.add-member`` (dangerous) — ``Add-ADGroupMember``."""
    return await _member_write(
        connector, target, params, "Add-ADGroupMember", "add-member", operator
    )


async def msad_group_remove_member(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.group.remove-member`` (dangerous) — ``Remove-ADGroupMember``."""
    return await _member_write(
        connector, target, params, "Remove-ADGroupMember", "remove-member", operator
    )


_GROUP_SCOPES: tuple[str, ...] = ("DomainLocal", "Global", "Universal")
_GROUP_CATEGORIES: tuple[str, ...] = ("Security", "Distribution")


async def msad_group_create(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.group.create`` (dangerous, approval) — ``New-ADGroup``.

    Looks the sAMAccountName up first with a script-block filter (the value is
    bound as a variable, not parsed). When the group exists it is returned with
    ``created: false``; otherwise ``New-ADGroup`` makes it.
    """
    name: str = params["name"]
    sam: str = params.get("sam_account_name") or name
    scope = params.get("scope", "Global")
    category = params.get("category", "Security")
    if scope not in _GROUP_SCOPES:
        raise ValueError(f"scope must be one of {list(_GROUP_SCOPES)}; got {scope!r}")
    if category not in _GROUP_CATEGORIES:
        raise ValueError(f"category must be one of {list(_GROUP_CATEGORIES)}; got {category!r}")
    extra = ""
    if params.get("path"):
        extra += f" -Path {ps_single_quote(params['path'])}"
    if params.get("description"):
        extra += f" -Description {ps_single_quote(params['description'])}"
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$n = {ps_single_quote(sam)}; "
        "$g = Get-ADGroup -Filter { SamAccountName -eq $n }; "
        "$created = $false; "
        "if (-not $g) { "
        f"New-ADGroup -Name {ps_single_quote(name)} -SamAccountName $n "
        f"-GroupScope {scope} -GroupCategory {category}{extra}; "
        "$created = $true; $g = Get-ADGroup -Identity $n }; "
        "ConvertTo-Json -Compress -InputObject @{ "
        "created = $created; "
        "sam_account_name = [string]$g.SamAccountName; "
        "name = [string]$g.Name; "
        "distinguished_name = [string]$g.DistinguishedName; "
        "scope = [string]$g.GroupScope; "
        "category = [string]$g.GroupCategory }"
    )
    payload = await pwsh_run(connector, target, script, operator=operator)
    if not isinstance(payload, dict):
        raise ValueError("the group create script did not return a JSON object")
    return {**payload, "action": "create", "op_class": "write"}


async def msad_group_delete(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.group.delete`` (dangerous, resume path only) — ``Remove-ADGroup``.

    Runs ``Remove-ADGroup -Identity <group> -Confirm:$false``. Irreversible —
    ``requires_approval`` parks a dispatch for a human decision first.
    """
    identity = params["identity"]
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"Remove-ADGroup -Identity {ps_single_quote(identity)} -Confirm:$false; "
        "ConvertTo-Json -Compress -InputObject @{ ok = $true }"
    )
    await pwsh_run(connector, target, script, operator=operator)
    return {"identity": identity, "action": "delete", "op_class": "write"}


async def _member_write(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    cmdlet: str,
    action: str,
    operator: Operator | None,
) -> dict[str, Any]:
    """Run ``Add/Remove-ADGroupMember -Identity <group> -Members @(...) -Confirm:$false``."""
    identity = params["identity"]
    members: list[Any] = params["members"]
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"{cmdlet} -Identity {ps_single_quote(identity)} "
        f"-Members {_members_literal(members)} -Confirm:$false; "
        "ConvertTo-Json -Compress -InputObject @{ ok = $true }"
    )
    await pwsh_run(connector, target, script, operator=operator)
    return {"identity": identity, "action": action, "members": members, "op_class": "write"}


_GROUP_IDENTITY_PROP: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "pattern": "\\S",
    "description": (
        "The group identity — sAMAccountName, distinguished name, GUID, or SID "
        "(the ``-Identity`` operand, e.g. ``SQL-Admins``)."
    ),
}

_MEMBERS_PROP: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string", "minLength": 1, "pattern": "\\S"},
    "minItems": 1,
    "description": "Member identities (sAMAccountName / DN / GUID / SID) to add or remove.",
}

_LIMIT_PROP: dict[str, Any] = {
    "type": "integer",
    "minimum": 1,
    "description": "Max rows to return (maps to ``-ResultSetSize``). Default 500.",
}

_LIST_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rows": {"type": "array", "items": {"type": "object"}},
        "total": {"type": "integer"},
    },
    "required": ["rows", "total"],
    "additionalProperties": True,
}

_IDENTITY_LIST_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "identity": {"type": "string"},
        "rows": {"type": "array", "items": {"type": "object"}},
        "total": {"type": "integer"},
    },
    "required": ["identity", "rows", "total"],
    "additionalProperties": True,
}

_MEMBER_WRITE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "identity": {"type": "string"},
        "action": {"type": "string"},
        "members": {"type": "array", "items": {"type": "string"}},
        "op_class": {"type": "string", "enum": ["write"]},
    },
    "required": ["identity", "action", "op_class"],
    "additionalProperties": True,
}


def _member_write_op(
    op_id: str,
    handler_attr: str,
    verb: str,
    cmdlet: str,
    *,
    changes_rights: bool | None = None,
    effect: Literal["read", "change"],
    deletes: bool,
    cannot_be_undone: bool,
    runs_caller_code: bool,
    turns_off_safeguard: bool,
    interrupts_service: bool,
    credential: Credential | None = None,
    caller_address: bool | None = None,
    safety_level: Literal["dangerous", "destructive"],
) -> MsadOp:
    """Build one membership write op (add-member / remove-member); both wait for approval."""
    # Only ``remove-member`` cannot be undone; ``add-member`` keeps its released texts.
    undo_text = "MEHO cannot always undo this change." if cannot_be_undone else "Recoverable."
    description_undo_text = (
        "" if cannot_be_undone else "Recoverable (the inverse op restores the prior membership). "
    )
    return MsadOp(
        op_id=op_id,
        handler_attr=handler_attr,
        summary=f"{verb.replace('-', ' ').capitalize()} an AD group via ``{cmdlet}``.",
        description=(
            f"Runs ``{cmdlet} -Identity <group> -Members @(...) -Confirm:$false`` "
            f"on the domain controller. {description_undo_text}"
            "requires_approval=True: "
            "a person must approve each call first, also in the web interface."
        ),
        parameter_schema={
            "type": "object",
            "properties": {"identity": _GROUP_IDENTITY_PROP, "members": _MEMBERS_PROP},
            "required": ["identity", "members"],
            "additionalProperties": False,
        },
        response_schema=_MEMBER_WRITE_RESPONSE_SCHEMA,
        group_key="groups",
        tags=("write", "group", verb),
        safety_level=safety_level,
        requires_approval=True,
        effect=effect,
        deletes=deletes,
        cannot_be_undone=cannot_be_undone,
        runs_caller_code=runs_caller_code,
        turns_off_safeguard=turns_off_safeguard,
        interrupts_service=interrupts_service,
        credential=credential,
        caller_address=caller_address,
        changes_rights=changes_rights,
        llm_instructions={
            "when_to_use": (
                f"{verb.replace('-', ' ').capitalize()} of an AD group (e.g. "
                f"grant a service account into a role group). {undo_text} " + SSH_TRANSPORT_NOTE
            ),
            "preconditions": (
                "A person must approve the call. The call waits for that approval and then runs."
            ),
            "parameter_hints": {
                "identity": "Required. The group identity.",
                "members": "Required. Non-empty list of member identities.",
            },
            "output_shape": f"{{'identity', 'action': '{verb}', 'members', 'op_class': 'write'}}.",
        },
    )


GROUP_OPS: tuple[MsadOp, ...] = (
    MsadOp(
        op_id="msad.group.list",
        handler_attr="msad_group_list",
        summary="List AD groups via ``Get-ADGroup -Filter *`` (capped by limit).",
        description=(
            "Runs ``Get-ADGroup -Filter *`` (capped at ``limit`` rows, default "
            "500) and returns one row per group (SamAccountName, Name, "
            "GroupCategory, GroupScope, DN, Description). Read-only."
        ),
        parameter_schema={
            "type": "object",
            "properties": {"limit": _LIMIT_PROP},
            "additionalProperties": False,
        },
        response_schema=_LIST_RESPONSE_SCHEMA,
        group_key="groups",
        tags=("read-only", "group", "inventory"),
        safety_level="safe",
        requires_approval=False,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        llm_instructions={
            "when_to_use": (
                "Call to enumerate AD groups (bounded by ``limit``) or find a "
                "group's exact identity. Read-only. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {"limit": "Optional; max rows (default 500)."},
            "output_shape": (
                "{'rows': [{SamAccountName, Name, GroupScope, ...}], 'total': <int>}."
            ),
        },
    ),
    MsadOp(
        op_id="msad.group.get",
        handler_attr="msad_group_get",
        summary="Read one AD group by identity via ``Get-ADGroup -Identity``.",
        description=(
            "Runs ``Get-ADGroup -Identity <id>`` and returns the single "
            "matching group projection as a ``{rows, total}`` envelope plus the "
            "echoed ``identity``. A missing identity is a terminating error. "
            "Read-only."
        ),
        parameter_schema={
            "type": "object",
            "properties": {"identity": _GROUP_IDENTITY_PROP},
            "required": ["identity"],
            "additionalProperties": False,
        },
        response_schema=_IDENTITY_LIST_RESPONSE_SCHEMA,
        group_key="groups",
        tags=("read-only", "group", "lookup"),
        safety_level="safe",
        requires_approval=False,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        llm_instructions={
            "when_to_use": (
                "Call to read one AD group's category / scope / description by "
                "identity. Read-only. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {"identity": "Required. sAMAccountName / DN / GUID / SID."},
            "output_shape": "{'identity', 'rows': [<group>], 'total': <int>}.",
        },
    ),
    MsadOp(
        op_id="msad.group.members",
        handler_attr="msad_group_members",
        summary="List a group's members via ``Get-ADGroupMember -Identity``.",
        description=(
            "Runs ``Get-ADGroupMember -Identity <group>`` and returns one row "
            "per direct member (SamAccountName, Name, objectClass, DN) as a "
            "``{rows, total}`` envelope plus the echoed ``identity``. Read-only."
        ),
        parameter_schema={
            "type": "object",
            "properties": {"identity": _GROUP_IDENTITY_PROP},
            "required": ["identity"],
            "additionalProperties": False,
        },
        response_schema=_IDENTITY_LIST_RESPONSE_SCHEMA,
        group_key="groups",
        tags=("read-only", "group", "members"),
        safety_level="safe",
        requires_approval=False,
        effect="read",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        llm_instructions={
            "when_to_use": (
                "Call to list the direct members of an AD group (e.g. confirm a "
                "service account was granted). Read-only. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {"identity": "Required. The group identity."},
            "output_shape": (
                "{'identity', 'rows': [{SamAccountName, objectClass, ...}], 'total': <int>}."
            ),
        },
    ),
    MsadOp(
        op_id="msad.group.create",
        handler_attr="msad_group_create",
        summary="Create an AD group via New-ADGroup; returns the existing group if it is there.",
        description=(
            "Runs New-ADGroup with a name, scope and category, optionally in an OU and "
            "with a description. When a group with the same sAMAccountName exists, it is "
            "returned with created false. A person must approve it."
        ),
        parameter_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "pattern": "\\S",
                    "description": "The group name, for example Server-Joiners.",
                },
                "sam_account_name": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 256,
                    "pattern": "\\S",
                    "description": "Optional sAMAccountName. Leave it out to use the name.",
                },
                "scope": {
                    "type": "string",
                    "enum": list(_GROUP_SCOPES),
                    "description": "Group scope: DomainLocal, Global (the default) or Universal.",
                },
                "category": {
                    "type": "string",
                    "enum": list(_GROUP_CATEGORIES),
                    "description": "Security (the default) or Distribution.",
                },
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "pattern": "\\S",
                    "description": (
                        "Optional DN of the OU or container for the group, for example "
                        "OU=Groups,DC=example,DC=test. Leave it out for the default "
                        "container."
                    ),
                },
                "description": {
                    "type": "string",
                    "maxLength": 1024,
                    "description": "Optional description of the group.",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
            "examples": [
                {
                    "name": "Server-Joiners",
                    "scope": "Global",
                    "category": "Security",
                    "path": "OU=Groups,DC=example,DC=test",
                }
            ],
        },
        response_schema={
            "type": "object",
            "properties": {
                "created": {
                    "type": "boolean",
                    "description": "false when the group was already there.",
                },
                "sam_account_name": {"type": "string", "description": "The sAMAccountName."},
                "name": {"type": "string", "description": "The group name."},
                "distinguished_name": {"type": "string", "description": "The DN of the group."},
                "scope": {"type": "string", "description": "The group scope."},
                "category": {"type": "string", "description": "The group category."},
                "action": {"type": "string", "description": "Always 'create'."},
                "op_class": {"type": "string", "enum": ["write"], "description": "Always 'write'."},
            },
            "required": ["created", "sam_account_name", "distinguished_name", "op_class"],
            "additionalProperties": True,
        },
        group_key="groups",
        tags=("write", "group", "create"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        caller_address=False,
        changes_rights=True,
        llm_instructions={
            "when_to_call": (
                "Call to make a new AD group, for example a group that may join "
                "computers or a role group for a service. " + SSH_TRANSPORT_NOTE
            ),
            "preconditions": (
                "A person must approve the call. The OU in path must exist "
                "(msad.ou.list). When created is false, check scope and category: the "
                "existing group is not changed."
            ),
            "parameter_hints": {
                "name": "Required. The group name.",
                "sam_account_name": "Optional. Defaults to the name.",
                "scope": "Optional. Global by default.",
                "category": "Optional. Security by default.",
                "path": "Optional. DN of the OU.",
                "description": "Optional.",
            },
            "output_shape": (
                "{created, sam_account_name, name, distinguished_name, scope, category, "
                "action: 'create', op_class: 'write'}."
            ),
            "next_step": "Add members with msad.group.add-member. msad.group.delete is the undo.",
        },
    ),
    _member_write_op(
        "msad.group.add-member",
        "msad_group_add_member",
        "add-member",
        "Add-ADGroupMember",
        changes_rights=True,
        effect="change",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        caller_address=False,
        safety_level="dangerous",
    ),
    _member_write_op(
        "msad.group.remove-member",
        "msad_group_remove_member",
        "remove-member",
        "Remove-ADGroupMember",
        changes_rights=True,
        effect="change",
        deletes=True,
        cannot_be_undone=True,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        caller_address=False,
        safety_level="dangerous",
    ),
    MsadOp(
        op_id="msad.group.delete",
        handler_attr="msad_group_delete",
        summary="Delete an AD group via ``Remove-ADGroup`` (dangerous, approval-gated).",
        description=(
            "Runs ``Remove-ADGroup -Identity <group> -Confirm:$false``. "
            "Irreversible — the group object and its SID are gone. "
            "safety_level=dangerous, requires_approval=True: a dispatch parks "
            "for a human to approve first."
        ),
        parameter_schema={
            "type": "object",
            "properties": {"identity": _GROUP_IDENTITY_PROP},
            "required": ["identity"],
            "additionalProperties": False,
        },
        response_schema={
            "type": "object",
            "properties": {
                "identity": {"type": "string"},
                "action": {"type": "string"},
                "op_class": {"type": "string", "enum": ["write"]},
            },
            "required": ["identity", "action", "op_class"],
            "additionalProperties": True,
        },
        group_key="groups",
        tags=("write", "group", "delete"),
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        deletes=True,
        cannot_be_undone=True,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        caller_address=False,
        hard_to_undo="deletes",
        changes_rights=True,
        llm_instructions={
            "when_to_use": (
                "Delete an AD group. Irreversible; approval-gated — parks for a "
                "human decision first. " + SSH_TRANSPORT_NOTE
            ),
            "parameter_hints": {"identity": "Required. The group identity to remove."},
            "output_shape": "{'identity', 'action': 'delete', 'op_class': 'write'}.",
        },
    ),
)
