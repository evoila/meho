# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""No built-in operation is below the rule table, except the two named lists.

The lists are in :mod:`meho_backplane.operations.level_exceptions`. They may
only get shorter: an entry that no longer stays below the table fails here,
and so does a list that grows.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._request_preview import _is_previewable
from meho_backplane.operations.attribute_rules import LEVELS, facts_of, lowest_level
from meho_backplane.operations.level_exceptions import (
    MOVES_WITH_SWITCH,
    NO_BLAST_RADIUS_PREVIEW_YET,
)
from meho_backplane.operations.preview_needs_switch import LEVEL_MOVE_OPS
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors

#: The size of each list when it was made. Lower these numbers when an
#: operation leaves a list; never raise them.
_MOST_NO_PREVIEW = 112
_MOST_MOVES_WITH_SWITCH = 8


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    # The policy operations register only while this switch is on.
    monkeypatch.setenv("POLICY_CLASSIFICATION", "true")
    get_settings.cache_clear()
    # The suite keeps the rows of its first registration pass; run a fresh one.
    clear_typed_op_snapshot()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()


def _built_in(descriptors: list[EndpointDescriptor]) -> dict[str, EndpointDescriptor]:
    return {d.op_id: d for d in descriptors if d.tenant_id is None}


def test_the_lists_never_grow_and_do_not_overlap() -> None:
    assert len(NO_BLAST_RADIUS_PREVIEW_YET) <= _MOST_NO_PREVIEW
    assert len(MOVES_WITH_SWITCH) <= _MOST_MOVES_WITH_SWITCH
    assert not NO_BLAST_RADIUS_PREVIEW_YET & MOVES_WITH_SWITCH


@pytest.mark.asyncio
async def test_no_built_in_operation_is_below_the_table_but_the_listed_ones() -> None:
    rows = _built_in(await register_all_descriptors())
    below = {
        op_id: (row.safety_level, lowest_level(facts_of(row)).level)
        for op_id, row in rows.items()
        if LEVELS.index(row.safety_level) < LEVELS.index(lowest_level(facts_of(row)).level)
    }
    assert set(below) == NO_BLAST_RADIUS_PREVIEW_YET | MOVES_WITH_SWITCH
    for op_id in NO_BLAST_RADIUS_PREVIEW_YET:
        assert below[op_id] == ("dangerous", "destructive"), op_id
        assert rows[op_id].requires_approval, op_id


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_policy", ["false", "true"])
async def test_the_level_move_opens_no_agent_preview_while_the_switch_is_off(
    monkeypatch: pytest.MonkeyPatch, custom_policy: str
) -> None:
    rows = _built_in(await register_all_descriptors())
    assert set(rows) >= LEVEL_MOVE_OPS
    for switch, previewable in (("false", False), ("true", True)):
        monkeypatch.setenv("PREVIEW_TYPED_WRITES", switch)
        monkeypatch.setenv("CUSTOM_POLICY", custom_policy)
        get_settings.cache_clear()
        for op_id in sorted(LEVEL_MOVE_OPS):
            row = rows[op_id]
            assert row.requires_approval, op_id
            assert row.safety_level != "destructive", op_id
            assert _is_previewable(row) is previewable, (op_id, switch)
