# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Fourteen operations declare that their change can be undone.

An operation "cannot be undone" only when what it loses cannot be put back
with MEHO calls: stored data, a key or a secret value, or a state that
cannot be made again. A plain setting that a later call can write back is
not "cannot be undone", also when MEHO keeps the earlier value nowhere.

So these fourteen operations declare ``cannot_be_undone`` as no, and the
rule table gives them a lower level. Eleven other operations keep yes: a
wrong call can cut MEHO's own way in, or MEHO cannot write back all that is
lost. The stored risk level and the approval need of the fourteen do not
change: no decision of MEHO reads the rule table yet.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.attribute_rules import facts_of, lowest_level
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors


@pytest.fixture(autouse=True)
def _built_in_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from tests.cross.test_approval_table_snapshot import _use_built_in_settings

    _use_built_in_settings(monkeypatch)
    # policy.op_edit registers only while CUSTOM_POLICY is on.
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()


#: op id -> (level by the rule table, stored risk level, needs approval).
_CAN_BE_UNDONE: dict[str, tuple[str, str, bool]] = {
    "targets.update": ("dangerous", "caution", True),
    "topology.annotate": ("caution", "caution", False),
    "topology.bulk_import": ("caution", "caution", False),
    "policy.classify": ("dangerous", "dangerous", True),
    "policy.op_edit": ("dangerous", "dangerous", True),
    "policy.apply": ("dangerous", "dangerous", True),
    "vault.auth.approle.write": ("dangerous", "dangerous", True),
    "vault.token.role.write": ("dangerous", "dangerous", True),
    "vault.identity.entity_alias.write": ("dangerous", "dangerous", True),
    "azure.tag.update": ("dangerous", "caution", True),
    "keycloak.user.update": ("dangerous", "caution", True),
    "keycloak.group.update_attributes": ("dangerous", "dangerous", True),
    "keycloak.client_scope.protocol_mapper.update": ("dangerous", "dangerous", True),
    "bind9.record.remove": ("dangerous", "destructive", True),
}

#: These keep "cannot be undone": a wrong call can cut MEHO's own way in, or
#: MEHO cannot write back everything that is lost.
_CANNOT_BE_UNDONE = (
    "vault.auth.jwt.role.write",
    "vault.sys.policy.write",
    "vault.sys.policy.delete",
    "vault.identity.group.write",
    "vault.identity.entity.write",
    "bind9.record.delete",
    "pfsense.gateway.delete",
    "pfsense.route.static.delete",
    "pfsense.filter.rule.delete",
    "phpipam.address.release",
    "linux.sysctl.write",
)


async def _built_in(op_ids: tuple[str, ...]) -> dict[str, EndpointDescriptor]:
    found = {
        d.op_id: d
        for d in await register_all_descriptors()
        if d.tenant_id is None and d.op_id in op_ids
    }
    assert sorted(found) == sorted(op_ids)
    return found


@pytest.mark.asyncio
async def test_the_operation_declares_it_can_be_undone_and_gets_the_rule_level() -> None:
    found = await _built_in(tuple(_CAN_BE_UNDONE))
    wrong = {
        op_id: (descriptor.cannot_be_undone, lowest_level(facts_of(descriptor)).level)
        for op_id, descriptor in found.items()
        if (descriptor.cannot_be_undone, lowest_level(facts_of(descriptor)).level)
        != (False, _CAN_BE_UNDONE[op_id][0])
    }
    assert wrong == {}


@pytest.mark.asyncio
async def test_the_operation_still_declares_it_cannot_be_undone() -> None:
    found = await _built_in(_CANNOT_BE_UNDONE)
    assert {op_id: d.cannot_be_undone for op_id, d in found.items()} == dict.fromkeys(
        _CANNOT_BE_UNDONE, True
    )


@pytest.mark.asyncio
async def test_the_stored_risk_level_and_approval_need_stay_the_same() -> None:
    found = await _built_in(tuple(_CAN_BE_UNDONE))
    assert {op_id: (d.safety_level, d.requires_approval) for op_id, d in found.items()} == {
        op_id: (stored, needs) for op_id, (_, stored, needs) in _CAN_BE_UNDONE.items()
    }
