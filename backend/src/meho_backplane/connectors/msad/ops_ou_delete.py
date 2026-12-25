# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``msad.ou.delete`` -- remove one empty organizational unit (OU).

The operation refuses an OU that has anything directly below it (users, groups, computers, OUs
or other objects) and an OU that is protected from accidental deletion. It never takes that
protection off, and it never sends ``-Recursive``: without that switch
``Remove-ADOrganizationalUnit`` itself refuses an OU that is not empty. So an object that somebody
adds after MEHO's check still stops the delete.

The risk level is ``destructive``: the access rules, the policy links and the GUID of the OU do not
come back. An Admin approves the call. The approval card reads the OU first, and a call for an OU
that would be refused does not reach the approver. The card shows the object GUID, and the approved
run deletes only the OU with that GUID. An OU that somebody made again under the same name since
then is left alone.

Injection safety: the distinguished name and the GUID go into the script only as single-quoted
literals (``ps_single_quote``).

Reference: https://learn.microsoft.com/en-us/powershell/module/activedirectory/remove-adorganizationalunit
"""

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING, Any, Final

from meho_backplane.connectors._shared.pwsh import ps_single_quote, pwsh_run
from meho_backplane.connectors.msad.ops import SSH_TRANSPORT_NOTE, MsadOp
from meho_backplane.operations._preview import (
    PreviewContext,
    approved_preview,
    register_preview_builder,
)

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.msad.connector import MsadConnector

__all__ = ["OU_DELETE_OPS", "OU_DELETE_OP_ID", "msad_ou_delete", "ou_script"]

OU_DELETE_OP_ID: Final = "msad.ou.delete"

_DN_PATTERN: Final = r"^[Oo][Uu]=.*\S"

#: How many names of objects in the OU a refusal shows.
_NAMES_SHOWN: Final = 5


def _identity(params: dict[str, Any]) -> str:
    identity = params.get("identity")
    if not isinstance(identity, str) or not re.match(_DN_PATTERN, identity):
        raise ValueError("identity must be the distinguished name of an OU, starting with 'OU='")
    return identity


def ou_script(identity: str, *, delete: bool, guid: str | None = None) -> str:
    """The script that reads the OU and, with *delete*, removes it when it may go.

    With *guid*, an OU with another object GUID is left alone.
    """
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$ou = Get-ADOrganizationalUnit -Identity {ps_single_quote(identity)} "
        "-Properties ProtectedFromAccidentalDeletion; "
        "$kids = @(Get-ADObject -Filter * -SearchBase $ou.DistinguishedName "
        f"-SearchScope OneLevel -ResultSetSize {_NAMES_SHOWN + 1}); "
        "$guid = $ou.ObjectGUID.ToString(); "
        "$state = if ($ou.ProtectedFromAccidentalDeletion -eq $true) { 'protected' } "
        "elseif ($ou.ProtectedFromAccidentalDeletion -ne $false) { 'unknown' } "
        "elseif ($kids.Count -gt 0) { 'not_empty' } "
    )
    if guid is not None:
        script += f"elseif ($guid -ne {ps_single_quote(guid)}) {{ 'other_ou' }} "
    script += "else { 'empty' }; "
    if delete:
        script += (
            "if ($state -eq 'empty') { "
            "Remove-ADOrganizationalUnit -Identity $guid -Confirm:$false; "
            "$state = 'deleted' }; "
        )
    return script + (
        "ConvertTo-Json -Depth 3 -Compress -InputObject @{ "
        "state = $state; distinguished_name = $ou.DistinguishedName; object_guid = $guid; "
        "children = @($kids | ForEach-Object { [string]$_.Name }) }"
    )


def _refusal(state: Any, answer: dict[str, Any]) -> str:
    """Why the OU stays, in plain words."""
    if state == "not_empty":
        children = answer.get("children")
        names = [str(name) for name in children] if isinstance(children, list) else []
        shown = ", ".join(names[:_NAMES_SHOWN]) + (", ..." if len(names) > _NAMES_SHOWN else "")
        return f"it is not empty ({shown}). Move or delete what is in it first."
    if state == "protected":
        return (
            "it is protected from accidental deletion. A person must take that protection off in "
            "Active Directory first."
        )
    if state == "other_ou":
        return (
            "it is not the OU that was approved: another one has this name now. Make a new request."
        )
    return "MEHO could not read whether it is protected from accidental deletion."


async def _run(
    connector: Any, target: Any, operator: Any, identity: str, *, delete: bool, guid: str | None
) -> dict[str, str]:
    """Run the script; return the OU, or raise when it stays or the answer is unclear."""
    script = ou_script(identity, delete=delete, guid=guid)
    answer = await pwsh_run(connector, target, script, operator=operator)
    if not isinstance(answer, dict):
        raise ValueError("the OU script did not return a JSON object")
    state = answer.get("state")
    if state != ("deleted" if delete else "empty"):
        raise ValueError(f"MEHO does not delete the OU {identity}: {_refusal(state, answer)}")
    try:
        found = str(uuid.UUID(answer.get("object_guid")))
        name = answer["distinguished_name"]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("the OU script did not return the GUID and name of the OU") from None
    if not isinstance(name, str) or not name:
        raise ValueError("the OU script did not return the GUID and name of the OU")
    return {"distinguished_name": name, "object_guid": found}


async def msad_ou_delete(
    connector: MsadConnector,
    target: Any,
    params: dict[str, Any],
    operator: Operator | None = None,
) -> dict[str, Any]:
    """Handler for ``msad.ou.delete`` (destructive, waits for approval)."""
    identity = _identity(params)
    guid: str | None = None
    card = approved_preview(OU_DELETE_OP_ID)
    if card is not None:
        try:
            guid = str(uuid.UUID(card["blast_radius"]["object"]["object_guid"]))
        except (AttributeError, KeyError, TypeError, ValueError):
            # The card could not name the OU. Give the reason if it is still there.
            await _run(connector, target, operator, identity, delete=False, guid=None)
            raise ValueError(
                "the approval does not say which OU was approved. Make a new request."
            ) from None
    ou = await _run(connector, target, operator, identity, delete=True, guid=guid)
    return {"identity": identity, **ou, "action": "delete", "op_class": "write"}


async def _ou_delete_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """The approval card: the OU with its GUID. Raises, with the reason, for an OU that stays."""
    if ctx.connector_instance is None or ctx.target is None:
        return None
    identity = _identity(ctx.params)
    ou = await _run(
        ctx.connector_instance, ctx.target, ctx.operator, identity, delete=False, guid=None
    )
    return {
        "blast_radius": {
            "object": {"kind": "organizational_unit", **ou},
            "children": [],
            "irreversibility": "permanent",
        },
    }


register_preview_builder(OU_DELETE_OP_ID, _ou_delete_preview, blast_radius=True)


OU_DELETE_OPS: tuple[MsadOp, ...] = (
    MsadOp(
        op_id=OU_DELETE_OP_ID,
        handler_attr="msad_ou_delete",
        summary="Delete one empty organizational unit (OU) of an Active Directory.",
        description=(
            "Runs Remove-ADOrganizationalUnit without -Recursive. Refuses an OU that has any "
            "object in it, and an OU that is protected from accidental deletion, and then changes "
            "nothing. An Admin must approve the call."
        ),
        parameter_schema={
            "type": "object",
            "properties": {
                "identity": {
                    "type": "string",
                    "minLength": 4,
                    "pattern": _DN_PATTERN,
                    "description": "The distinguished name of the OU, from msad.ou.list.",
                },
            },
            "required": ["identity"],
            "additionalProperties": False,
            "examples": [{"identity": "OU=Old Servers,DC=example,DC=test"}],
        },
        response_schema={
            "type": "object",
            "properties": {
                "identity": {"type": "string", "description": "The name you gave."},
                "distinguished_name": {"type": "string", "description": "The name of the OU."},
                "object_guid": {"type": "string", "description": "The object GUID of the OU."},
                "action": {"type": "string", "description": "Always 'delete'."},
                "op_class": {"type": "string", "enum": ["write"], "description": "Always 'write'."},
            },
            "required": ["identity", "distinguished_name", "object_guid", "action", "op_class"],
            "additionalProperties": True,
        },
        group_key="ou",
        tags=("write", "ou", "delete", "destructive"),
        safety_level="destructive",
        requires_approval=True,
        effect="change",
        deletes=True,
        cannot_be_undone=True,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        changes_rights=False,
        caller_address=False,
        hard_to_undo="deletes",
        llm_instructions={
            "when_to_call": (
                "Call to remove an OU that nobody uses, for example one that a test made. "
                + SSH_TRANSPORT_NOTE
            ),
            "preconditions": (
                "Call preview_operation first and pass its preview_hash. An Admin must approve "
                "the call. The OU must be empty and not protected from "
                "accidental deletion: msad.ou.list shows ProtectedFromAccidentalDeletion. "
                "msad.ou.create makes a protected OU unless it is called with protected=false."
            ),
            "parameter_hints": {"identity": "Required. The DistinguishedName from msad.ou.list."},
            "output_shape": (
                "{identity, distinguished_name, object_guid, action: 'delete', op_class: 'write'}. "
                "A refused delete is an error that says why; nothing was changed."
            ),
            "next_step": (
                "Check with msad.ou.list. msad.ou.create makes a new OU with the same name, but "
                "not the access rules and policy links of the old one."
            ),
        },
    ),
)
