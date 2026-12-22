# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Targetless typed ``addon.set_operations`` op: operations access of a paired add-on.

Turns the operations access of one paired add-on on or off. The add-on keeps
its login: only the role of the login (Operator or Reader) and the stored
choice of the pairing change
(:meth:`~meho_backplane.operations.addon_pairing.AddonPairingService.set_operations_access`).
So its secret, its read limits, its standing grants and its open requests
stay. The REST route is ``PUT /api/v1/addons/pairings/{name}/operations-access``
and the command is ``meho addon set-operations <name> --on`` or ``--off``.

* It is a change of rights: every call waits, and only an Admin approves it,
  in the web console. The Admin may be the person who asked.
* Only a person with the Admin role asks. A Reader or an Operator cannot ask
  for a change.
* The approval card names the pairing by its id and its login, and says what
  the add-on reaches after the change. The approved run changes only a
  pairing that is still the one on the card: a pairing made anew under the
  same name is refused.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import structlog

from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.keycloak_admin import (
    KeycloakAdminError,
    KeycloakAdminNotConfiguredError,
    KeycloakClientNotFoundError,
)
from meho_backplane.auth.operator import is_human_principal
from meho_backplane.auth.runner_principals import NAME_MAX_LENGTH
from meho_backplane.operations._preview import approved_preview
from meho_backplane.operations.addon_pairing import (
    AddonNotPairedError,
    AddonPairingChangedError,
    AddonPairingService,
    pairing_state,
)
from meho_backplane.operations.typed_register import register_typed_operation

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.operations._preview import PreviewContext
    from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = [
    "ADDON_REGISTRY_CONNECTOR_ID",
    "ADDON_SET_OPERATIONS_OP_ID",
    "REACHES_AFTER",
    "STATE_KEY",
    "addon_set_operations",
    "addon_set_operations_requester_refusal",
    "build_addon_set_operations_preview",
    "not_paired_refusal",
    "register_addon_set_operations_operation",
]

_log = structlog.get_logger(__name__)

ADDON_REGISTRY_CONNECTOR_ID: Final[str] = "addon-registry-1.x"
ADDON_SET_OPERATIONS_OP_ID: Final[str] = "addon.set_operations"

#: The card key that holds the pairing as it is at the request. An approved
#: call runs only while the pairing still has these values.
STATE_KEY: Final[str] = "pairing_now"

#: What the approval card says the add-on reaches after the change.
REACHES_AFTER: Final[dict[bool, str]] = {
    True: (
        "The add-on login gets the Operator role. It can search, preview and call "
        "operations, read stored results, read and probe targets, read and refresh the "
        "topology, and ask for run approvals. Every change waits for a person unless a "
        "standing grant or a run approval covers it; the standing grants this login has "
        "already count again. It can never approve, reject or make a grant."
    ),
    False: (
        "The add-on login gets the Reader role. It can send its heartbeat, declare what it "
        "offers, read its own events and call GET /api/v1/health/live. Nothing else. Its "
        "read limits and standing grants stay stored."
    ),
}

NEEDS_PERSON: Final[str] = (
    "addon.set_operations: only a person can ask to change the operations access of an "
    "add-on; an agent or a service login cannot"
)
NOT_PAIRED: Final[str] = (
    "addon.set_operations: no add-on named {name!r} is paired in your tenant; nothing was changed"
)
NO_CARD_PAIRING: Final[str] = (
    "addon.set_operations: the approval card shows no pairing, so MEHO cannot tell which "
    "add-on was approved. Nothing was changed. Send a new request."
)
CHANGED: Final[str] = (
    "addon.set_operations: the pairing is not the one on the approval card any more. "
    "The operations access was not changed. Send a new request."
)
_KEYCLOAK_ON_STILL_OFF: Final[str] = (
    "The add-on still has no access to operations. Fix the cause and send a new request."
)
_KEYCLOAK_ON_STILL_ON: Final[str] = (
    "Nothing was changed: the add-on still has operations access. "
    "Fix the cause and send a new request."
)
_KEYCLOAK_OFF: Final[str] = (
    "The operations routes are closed to the add-on, but its login may still have the "
    "Operator role in Keycloak. Fix the cause and send a new request to finish."
)

_GROUP_KEY: Final[str] = "pairings"
_GROUP_WHEN_TO_USE: Final[str] = (
    "Changes of the rights of an add-on that is paired with MEHO, for example whether "
    "it may use operations."
)

_PARAMETER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "minLength": 1,
            "maxLength": NAME_MAX_LENGTH,
            "description": (
                "Name of the paired add-on, as `meho addon list` shows it. Only add-ons "
                "of your own tenant are found."
            ),
        },
        "operations_access": {
            "type": "boolean",
            "description": (
                "true: the add-on may use operations (its login gets the Operator role). "
                "false: it may not (its login gets the Reader role)."
            ),
        },
    },
    "required": ["name", "operations_access"],
    "additionalProperties": False,
    "examples": [{"name": "<add-on name>", "operations_access": True}],
}

_RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "pairing_id": {"type": "string", "description": "Id of the pairing."},
        "name": {"type": "string", "description": "Name of the add-on."},
        "login_sub": {
            "type": ["string", "null"],
            "description": "The sub of the add-on's login. It is the same as before.",
        },
        "operations_access": {
            "type": "boolean",
            "description": "Whether the add-on may use operations after the call.",
        },
        "access": {
            "type": "string",
            "description": "What the add-on reaches now, in plain words.",
        },
    },
    "required": ["pairing_id", "name", "login_sub", "operations_access", "access"],
}

_LLM_INSTRUCTIONS: Final[dict[str, Any]] = {
    "when_to_call": (
        "A person asks to give a paired add-on access to operations, or to take it away, "
        "without pairing the add-on anew."
    ),
    "preconditions": (
        "Only a person with the `tenant_admin` role asks; a Reader, an Operator, or an "
        "agent login is refused. Each call waits until an Admin approves it in the web console."
    ),
    "parameter_hints": {
        "name": "Required. The name of the paired add-on.",
        "operations_access": "Required. true turns the access on, false turns it off.",
    },
    "output_shape": "{'pairing_id', 'name', 'login_sub', 'operations_access', 'access'}",
    "next_step": (
        "Turned off, the operations routes are closed at once. Turned on, they open with the "
        "next token the add-on gets."
    ),
}


def addon_set_operations_requester_refusal(
    operator: Operator, params: dict[str, Any]
) -> str | None:
    """Why *operator* may not ask for this change, or ``None`` when they may.

    Only a person asks, never on someone's behalf. So no add-on asks for
    more rights for itself or for another add-on.
    """
    del params  # every change has the same rule
    if not is_human_principal(operator) or resolve_actor_sub() is not None:
        return NEEDS_PERSON
    return None


def _params(params: dict[str, Any]) -> tuple[str, bool]:
    """The add-on name and the wanted choice; a :class:`ValueError` on any other shape."""
    name, wanted = params.get("name"), params.get("operations_access")
    if not isinstance(name, str) or not name:
        raise ValueError("addon.set_operations: name must be the name of a paired add-on")
    if not isinstance(wanted, bool):
        raise ValueError("addon.set_operations: operations_access must be true or false")
    return name, wanted


async def not_paired_refusal(ctx: PreviewContext) -> str | None:
    """Refuse a call for an add-on that is not paired in the caller's tenant, before it waits."""
    name, _ = _params(ctx.params)
    if await AddonPairingService().get(ctx.operator.tenant_id, name) is None:
        return NOT_PAIRED.format(name=name)
    return None


def _approved_pairing() -> dict[str, object] | None:
    """The pairing on the approval card, during the approved run; else ``None``."""
    card = approved_preview(ADDON_SET_OPERATIONS_OP_ID)
    if card is None:
        return None
    state = card.get(STATE_KEY)
    if card.get(f"{STATE_KEY}_available") is not True or not isinstance(state, dict):
        raise ValueError(NO_CARD_PAIRING)
    return state


def _keycloak_error(exc: KeycloakAdminError, *, wanted: bool, was_on: bool) -> ValueError:
    """The plain error of a Keycloak failure: what happened, and what the add-on reaches now."""
    if isinstance(exc, KeycloakAdminNotConfiguredError):
        cause = "the Keycloak admin client of MEHO is not set up"
    elif isinstance(exc, KeycloakClientNotFoundError):
        cause = "Keycloak has no login of this add-on"
    else:
        cause = f"Keycloak could not change the role of the login ({type(exc).__name__})"
    if not wanted:
        after = _KEYCLOAK_OFF
    elif was_on:
        after = _KEYCLOAK_ON_STILL_ON
    else:
        after = _KEYCLOAK_ON_STILL_OFF
    return ValueError(f"addon.set_operations: {cause}. {after}")


async def addon_set_operations(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    """Turn the operations access of one paired add-on of the operator's tenant on or off.

    Op-id: ``addon.set_operations``. Targetless. An add-on that is not
    paired, a pairing that is not the one on the approval card and every
    Keycloak failure is a :class:`ValueError` with a plain message.
    """
    del target
    name, wanted = _params(params)
    expected = _approved_pairing()
    service = AddonPairingService()
    try:
        entry = await service.set_operations_access(
            operator.tenant_id, name, wanted, expected=expected
        )
    except AddonNotPairedError as exc:
        raise ValueError(NOT_PAIRED.format(name=name)) from exc
    except AddonPairingChangedError as exc:
        raise ValueError(CHANGED) from exc
    except KeycloakAdminError as exc:
        _log.warning(
            "addon_set_operations_failed",
            addon=name,
            operations_access=wanted,
            reason=type(exc).__name__,
        )
        if expected is not None and isinstance(expected.get("operations_access"), bool):
            was_on = bool(expected["operations_access"])
        else:
            current = await service.get(operator.tenant_id, name)
            was_on = bool(current and current.operations_access)
        raise _keycloak_error(exc, wanted=wanted, was_on=was_on) from exc
    return {
        "pairing_id": str(entry.id),
        "name": entry.name,
        "login_sub": entry.service_account_sub,
        "operations_access": entry.operations_access,
        "access": REACHES_AFTER[entry.operations_access],
    }


async def build_addon_set_operations_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """Name the pairing and its login, and say what the add-on reaches after. Reads only."""
    name, wanted = _params(ctx.params)
    entry = await AddonPairingService().get(ctx.operator.tenant_id, name)
    if entry is None:
        return {
            "action": ADDON_SET_OPERATIONS_OP_ID,
            "result_if_run": "fails",
            "note": "no add-on with this name is paired in your tenant",
        }
    change = "turned on" if wanted else "turned off"
    if entry.operations_access is wanted:
        change = f"already {'on' if wanted else 'off'}; the role of the login is set again"
    return {
        "action": ADDON_SET_OPERATIONS_OP_ID,
        f"{STATE_KEY}_available": True,
        STATE_KEY: pairing_state(entry),
        "operations_access_after": wanted,
        "reaches_after": REACHES_AFTER[wanted],
        "stays": "the login and its secret, read limits, standing grants and open requests",
        "result_if_run": change,
    }


async def register_addon_set_operations_operation(
    *,
    embedding_service: EmbeddingService | None = None,
) -> None:
    """Upsert the ``addon.set_operations`` typed op into ``endpoint_descriptor``.

    Safe to run twice.
    """
    await register_typed_operation(
        product="addon",
        version="1.x",
        impl_id="addon-registry",
        op_id=ADDON_SET_OPERATIONS_OP_ID,
        handler=addon_set_operations,
        group_key=_GROUP_KEY,
        when_to_use=_GROUP_WHEN_TO_USE,
        summary="Turn the operations access of one paired add-on on or off, on the same login.",
        description=(
            "Give one paired add-on of your tenant access to operations, or take it away. "
            "The add-on keeps its login, read limits, standing grants and open requests. "
            "Each call waits for an Admin's approval in the web console."
        ),
        parameter_schema=_PARAMETER_SCHEMA,
        response_schema=_RESPONSE_SCHEMA,
        llm_instructions=_LLM_INSTRUCTIONS,
        tags=["addon", "write", "rights"],
        safety_level="dangerous",
        requires_approval=True,
        effect="change",
        hard_to_undo=None,
        changes_rights=True,
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        caller_address=False,
        embedding_service=embedding_service,
    )
