# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""meho_backplane.connectors.addon — a change of rights of a paired add-on.

A synthetic connector package, like ``targets`` and ``tools``: no vendor
system backs it, and the wire connector id is ``addon-registry-1.x``.
Importing it queues the registrar of ``addon.set_operations``
(:mod:`meho_backplane.connectors.addon.ops`), marks every request of it as a
change of rights (only an Admin approves it, in the web console, and no
standing grant or run approval covers it), lets only a person ask, and
registers its approval card and the checks that bind an approved run to the
pairing on that card.
"""

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.addon.ops import (
    ADDON_SET_OPERATIONS_OP_ID,
    STATE_KEY,
    addon_set_operations_requester_refusal,
    build_addon_set_operations_preview,
    not_paired_refusal,
    register_addon_set_operations_operation,
)
from meho_backplane.operations._park_check import register_park_check
from meho_backplane.operations._preview import register_preview_builder
from meho_backplane.operations.approval_state_pin import register_state_pin
from meho_backplane.operations.grant_approval import register_rights_change_op
from meho_backplane.operations.role_floors import register_requester_check, register_role_floor
from meho_backplane.operations.typed_register import register_typed_op_registrar

register_typed_op_registrar(register_addon_set_operations_operation)
register_rights_change_op(ADDON_SET_OPERATIONS_OP_ID)
register_role_floor(ADDON_SET_OPERATIONS_OP_ID, TenantRole.TENANT_ADMIN)
register_requester_check(ADDON_SET_OPERATIONS_OP_ID, addon_set_operations_requester_refusal)
register_park_check(ADDON_SET_OPERATIONS_OP_ID, not_paired_refusal)
register_preview_builder(ADDON_SET_OPERATIONS_OP_ID, build_addon_set_operations_preview)
register_state_pin(ADDON_SET_OPERATIONS_OP_ID, STATE_KEY)

__all__ = ["register_addon_set_operations_operation"]
