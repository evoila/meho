# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""meho_backplane.connectors.policy — MEHO's own policy operations.

A synthetic connector package, like ``targets``: no vendor system backs
it, and the wire connector id is ``policy-registry-1.x``. Importing it
queues the registrar of ``policy.classify`` (which registers the
operation only while the ``POLICY_CLASSIFICATION`` switch is on), records
that a person needs the ``tenant_admin`` role for it, marks every request
of it as a change of rights, and marks it for approval on each call (no
standing grant and no run approval covers it). Only a person asks for it,
like for ``policy.apply``, and its approval card shows what the entry
matches now.

The same holds for ``policy.apply``, the import of a whole policy file
(:mod:`meho_backplane.connectors.policy.apply`). Its approval card shows
the plan of the import and who asked for it. Only a person asks, and
only a platform admin asks for the install's policy; the policy gate
refuses anyone else on every path. Only a platform admin approves an
install import. It also runs while a stored policy is not valid:
it is the way to replace that policy. The card of an install import names
the tenants whose stored policy the file affects. Only a platform admin
reads those parts
(:mod:`meho_backplane.connectors.policy.apply_card_readers`).

With the ``CUSTOM_POLICY`` switch on, ``policy.op_edit`` and
``policy.op_remove_override`` change the risk level or approval of one
operation (:mod:`meho_backplane.connectors.policy.op_edit`). They follow
the same rules as ``policy.classify``. Only a platform admin approves one
that ends approval or changes the whole install.

``policy.switch_on`` (:mod:`meho_backplane.connectors.policy.switch_on`)
is a switch-on of an operation, a group or a connector by any caller that
is not a person in the web console, for the caller's own tenant or for the
whole install. It always exists and has no setting. A call that turns
something on waits for an Admin's approval; a platform admin approves a
switch-on for the whole install. A call that turns nothing on runs at once.
"""

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.policy.apply import (
    POLICY_APPLY_OP_ID,
    build_policy_apply_preview,
    import_refusal,
    install_import_approver_refusal,
    policy_apply_requester_refusal,
    record_policy_apply_requester,
    register_policy_apply_operation,
)
from meho_backplane.connectors.policy.apply_card import policy_card_as_read
from meho_backplane.connectors.policy.apply_card_readers import card_without_tenant_parts
from meho_backplane.connectors.policy.classify import (
    POLICY_CLASSIFY_OP_ID,
    build_policy_classify_preview,
    policy_classify_requester_refusal,
    register_policy_classify_operation,
)
from meho_backplane.connectors.policy.op_edit import (
    POLICY_OP_EDIT_OP_ID,
    POLICY_OP_REMOVE_OVERRIDE_OP_ID,
    build_op_edit_preview,
    build_remove_override_preview,
    op_edit_park_check,
    op_edit_requester_refusal,
    platform_admin_approves,
    register_policy_op_edit_operations,
    remove_override_park_check,
)
from meho_backplane.connectors.policy.preview import (
    POLICY_CLASSIFY_PREVIEW_OP_ID,
    register_policy_classify_preview_operation,
)
from meho_backplane.connectors.policy.switch_on import (
    SWITCH_ON_OP_ID,
    build_switch_on_preview,
    platform_admin_approves_switch_on,
    register_switch_on_operation,
    switch_on_park_check,
    switch_on_runs_at_once,
)
from meho_backplane.op_classes import declare_per_call_approval
from meho_backplane.operations._park_check import register_park_check, register_runs_at_once
from meho_backplane.operations._preview import (
    register_permission_preflight,
    register_preview_builder,
)
from meho_backplane.operations.grant_approval import (
    register_nobody_approves,
    register_platform_admin_approves,
    register_rights_change_op,
)
from meho_backplane.operations.op_policy import register_policy_repair_op
from meho_backplane.operations.platform_admin_card import (
    register_card_view,
    register_platform_admin_card_filter,
)
from meho_backplane.operations.rights_change_console import register_no_login_realm_op
from meho_backplane.operations.role_floors import register_requester_check, register_role_floor
from meho_backplane.operations.typed_register import register_typed_op_registrar

register_typed_op_registrar(register_policy_classify_operation)
register_typed_op_registrar(register_policy_classify_preview_operation)
register_role_floor(POLICY_CLASSIFY_OP_ID, TenantRole.TENANT_ADMIN)
register_role_floor(POLICY_CLASSIFY_PREVIEW_OP_ID, TenantRole.TENANT_ADMIN)
register_rights_change_op(POLICY_CLASSIFY_OP_ID)
register_no_login_realm_op(POLICY_CLASSIFY_OP_ID)
declare_per_call_approval([POLICY_CLASSIFY_OP_ID])
register_requester_check(POLICY_CLASSIFY_OP_ID, policy_classify_requester_refusal)
register_preview_builder(POLICY_CLASSIFY_OP_ID, build_policy_classify_preview)
register_permission_preflight(POLICY_CLASSIFY_OP_ID, record_policy_apply_requester)

register_typed_op_registrar(register_policy_apply_operation)
register_role_floor(POLICY_APPLY_OP_ID, TenantRole.TENANT_ADMIN)
register_rights_change_op(POLICY_APPLY_OP_ID)
register_no_login_realm_op(POLICY_APPLY_OP_ID)
declare_per_call_approval([POLICY_APPLY_OP_ID])
register_requester_check(POLICY_APPLY_OP_ID, policy_apply_requester_refusal)
register_platform_admin_approves(POLICY_APPLY_OP_ID, install_import_approver_refusal)
register_nobody_approves(POLICY_APPLY_OP_ID, import_refusal)
register_preview_builder(POLICY_APPLY_OP_ID, build_policy_apply_preview)
register_card_view(POLICY_APPLY_OP_ID, policy_card_as_read)
register_permission_preflight(POLICY_APPLY_OP_ID, record_policy_apply_requester)
register_platform_admin_card_filter(POLICY_APPLY_OP_ID, card_without_tenant_parts)
register_policy_repair_op("policy-registry", POLICY_APPLY_OP_ID)

register_typed_op_registrar(register_policy_op_edit_operations)
for _op_id, _card, _park_check in (
    (POLICY_OP_EDIT_OP_ID, build_op_edit_preview, op_edit_park_check),
    (POLICY_OP_REMOVE_OVERRIDE_OP_ID, build_remove_override_preview, remove_override_park_check),
):
    register_role_floor(_op_id, TenantRole.TENANT_ADMIN)
    register_rights_change_op(_op_id)
    register_no_login_realm_op(_op_id)
    declare_per_call_approval([_op_id])
    register_requester_check(_op_id, op_edit_requester_refusal)
    register_preview_builder(_op_id, _card)
    register_permission_preflight(_op_id, record_policy_apply_requester)
    register_park_check(_op_id, _park_check)
    register_platform_admin_approves(_op_id, platform_admin_approves)

register_typed_op_registrar(register_switch_on_operation)
register_role_floor(SWITCH_ON_OP_ID, TenantRole.TENANT_ADMIN)
declare_per_call_approval([SWITCH_ON_OP_ID])
register_preview_builder(SWITCH_ON_OP_ID, build_switch_on_preview)
register_park_check(SWITCH_ON_OP_ID, switch_on_park_check)
register_runs_at_once(SWITCH_ON_OP_ID, switch_on_runs_at_once)
register_platform_admin_approves(SWITCH_ON_OP_ID, platform_admin_approves_switch_on)

__all__ = [
    "register_policy_apply_operation",
    "register_policy_classify_operation",
    "register_policy_classify_preview_operation",
]
