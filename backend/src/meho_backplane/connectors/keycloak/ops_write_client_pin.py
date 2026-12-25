# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``keycloak.client.update`` changes the client the approver saw, or nothing.

The caller names the client by ``id`` (its internal UUID) or by
``client_id`` (its name). A name can point to another client by the time a
person approves: somebody deletes the client and makes a new one with the
same name. An update found by name would then send the approved values, and
the approved secret, to a client nobody approved.

So the approved run does not look the name up again. It takes the UUID from
the approval card (:mod:`.ops_write_rights_card`) and reads that client. It
refuses, before MEHO reads a stored secret and before Keycloak gets a write,
when:

* the card shows no UUID (MEHO could not read the client when the request
  was made);
* the call names another UUID than the card;
* the client of the card is gone, or it has another ``clientId`` now.

The texts name no value of the call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from meho_backplane.connectors.keycloak._paths import _CLIENT_PATH, fill_path
from meho_backplane.connectors.keycloak.ops_write_client_secret import KeycloakClientCallError
from meho_backplane.connectors.keycloak.ops_write_delete_lookup import get_or_none
from meho_backplane.operations._preview import approved_preview

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.keycloak.connector import KeycloakConnector
    from meho_backplane.connectors.keycloak.session import KeycloakTargetLike

__all__ = ["read_client_to_update"]

_OP_ID: Final = "keycloak.client.update"
_AGAIN: Final = "Nothing was changed. Send a new request."


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _refused(why: str) -> KeycloakClientCallError:
    return KeycloakClientCallError(f"{_OP_ID}: {why} {_AGAIN}")


async def _read_approved(
    connector: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
    realm: str,
    card: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """The client on the approval *card*, read again; refused when it is not the same one."""
    asked_uuid = _text(params.get("id"))
    uuid = _text(card.get("id"))
    if uuid is None:
        raise _refused(
            "the approval card does not show which client this call changes, so MEHO "
            "cannot tell what was approved."
        )
    if asked_uuid is not None and asked_uuid != uuid:
        raise _refused("the 'id' of this call is not the client on the approval card.")
    path = fill_path(_CLIENT_PATH, {"realm": realm, "client-uuid": uuid})
    current = await get_or_none(connector, target, path, operator)
    if current is None:
        raise _refused("the client on the approval card does not exist any more.")
    # A card whose read failed shows no name. A call by name still must find it.
    name = _text(card.get("client_id"))
    if name is None and asked_uuid is None:
        name = _text(params.get("client_id"))
    if name is not None and _text(current.get("clientId")) != name:
        raise _refused("the client on the approval card has another clientId now.")
    return uuid, current


async def read_client_to_update(
    connector: KeycloakConnector,
    operator: Operator,
    target: KeycloakTargetLike,
    params: dict[str, Any],
    realm: str,
) -> tuple[str, Any]:
    """The UUID of the client the call changes, and the client as Keycloak stores it now.

    The approved run of a request takes the client from the approval card.
    Another call takes ``id``, or looks ``client_id`` up. Raises
    :exc:`KeycloakClientCallError` when there is no such client.
    """
    card = approved_preview(_OP_ID)
    if card is not None:
        return await _read_approved(connector, operator, target, params, realm, card)
    uuid = _text(params.get("id"))
    if uuid is None:
        client_id = _text(params.get("client_id"))
        if client_id is None:
            raise KeycloakClientCallError(f"{_OP_ID} requires either 'id' (UUID) or 'client_id'")
        uuid = await connector._find_client_uuid(target, realm, client_id, operator=operator)
        if uuid is None:
            raise KeycloakClientCallError(
                f"{_OP_ID}: the realm of the target has no client with "
                "the 'client_id' of this call. Nothing was changed."
            )
    path = fill_path(_CLIENT_PATH, {"realm": realm, "client-uuid": uuid})
    return uuid, await connector._get_admin_json(target, path, operator=operator)
