# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""No built-in operation is below the rule table, except the named lists.

The lists are in :mod:`meho_backplane.operations.level_exceptions`. They may
only get shorter: an entry that stays above or at the table fails here, and
so does a list that grows.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.attribute_rules import LEVELS, facts_of, lowest_level
from meho_backplane.operations.level_exceptions import (
    AS_ON_MAIN,
    MOVES_WITH_SWITCH,
    NO_BLAST_RADIUS_PREVIEW_YET,
)
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors

#: The size of each list when it was made. Lower these numbers when an
#: operation leaves a list; never raise them.
_MOST_AS_ON_MAIN = 180
_MOST_NO_PREVIEW = 110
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


def test_the_lists_never_grow() -> None:
    assert len(AS_ON_MAIN) <= _MOST_AS_ON_MAIN
    assert len(NO_BLAST_RADIUS_PREVIEW_YET) <= _MOST_NO_PREVIEW
    assert len(MOVES_WITH_SWITCH) <= _MOST_MOVES_WITH_SWITCH


def test_the_lists_do_not_overlap_and_every_move_with_the_switch_is_pinned() -> None:
    assert not NO_BLAST_RADIUS_PREVIEW_YET & MOVES_WITH_SWITCH
    assert set(AS_ON_MAIN) >= MOVES_WITH_SWITCH


def test_each_pin_is_a_level_and_an_approval_mark() -> None:
    for op_id, (level, approval) in AS_ON_MAIN.items():
        assert level in LEVELS, op_id
        assert isinstance(approval, bool), op_id


@pytest.mark.asyncio
async def test_no_built_in_operation_is_below_the_table_but_the_listed_ones() -> None:
    rows = _built_in(await register_all_descriptors())
    below = {
        op_id: (row.safety_level, bool(row.requires_approval))
        for op_id, row in rows.items()
        if LEVELS.index(row.safety_level) < LEVELS.index(lowest_level(facts_of(row)).level)
    }
    no_preview = {
        op_id
        for op_id in NO_BLAST_RADIUS_PREVIEW_YET
        if below.get(op_id) == ("dangerous", True)
        and lowest_level(facts_of(rows[op_id])).level == "destructive"
    }
    assert set(below) - set(AS_ON_MAIN) <= no_preview
    for op_id, pinned in AS_ON_MAIN.items():
        assert below.get(op_id) == pinned, op_id
    assert set(below) >= NO_BLAST_RADIUS_PREVIEW_YET
