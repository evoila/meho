# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""No built-in operation is below the rule table, except the two named lists.

The lists are in :mod:`meho_backplane.operations.level_exceptions`. They may
only get shorter: an entry that no longer stays below the table fails here,
and so does a list that grows.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import respx

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations._request_preview import _is_previewable, preview_dispatch
from meho_backplane.operations.attribute_rules import LEVELS, facts_of, lowest_level
from meho_backplane.operations.level_exceptions import (
    MOVES_WITH_SWITCH,
    NO_BLAST_RADIUS_PREVIEW_YET,
)
from meho_backplane.operations.preview_needs_switch import LEVEL_MOVE_OPS
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors
from tests.test_operations_request_preview import _FakeTarget, _make_operator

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
async def test_the_mark_of_the_level_move_opens_no_agent_preview_while_the_switch_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``CUSTOM_POLICY`` off, only the code's mark makes these operations wait."""
    rows = _built_in(await register_all_descriptors())
    assert set(rows) >= LEVEL_MOVE_OPS
    monkeypatch.setenv("CUSTOM_POLICY", "false")
    for switch, previewable in (("false", False), ("true", True)):
        monkeypatch.setenv("PREVIEW_TYPED_WRITES", switch)
        get_settings.cache_clear()
        for op_id in sorted(LEVEL_MOVE_OPS):
            row = rows[op_id]
            assert row.requires_approval, op_id
            assert row.safety_level != "destructive", op_id
            assert _is_previewable(row) is previewable, (op_id, switch)


#: The two operations that preview with ``PREVIEW_TYPED_WRITES`` on and did
#: not before the level move: they were ``safe`` reads and now wait.
_NEW_PREVIEW_WITH_SWITCH_ON = [
    (
        "gh-rest-3",
        "gh.composite.sub_issue_move",
        _FakeTarget(product="gh", version="3"),
        {
            "owner": "example-org",
            "repo": "example-repo",
            "issue_number": 80,
            "sub_issue_number": 88,
        },
    ),
    (
        "proxmox-api-8.x",
        "proxmox.api.get",
        _FakeTarget(product="proxmox", version="8.2", name="pve-target", host="pve.test"),
        {"path": "nodes"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_policy", ["false", "true"])
@pytest.mark.parametrize(
    ("connector_id", "op_id", "target", "params"),
    _NEW_PREVIEW_WITH_SWITCH_ON,
    ids=[case[1] for case in _NEW_PREVIEW_WITH_SWITCH_ON],
)
async def test_the_new_preview_with_the_switch_on_sends_nothing_to_the_target(
    monkeypatch: pytest.MonkeyPatch,
    custom_policy: str,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
) -> None:
    await register_all_descriptors()
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "true")
    monkeypatch.setenv("CUSTOM_POLICY", custom_policy)
    get_settings.cache_clear()
    agent = _make_operator(
        sub="agent:preview", principal_kind=PrincipalKind.AGENT, client_id="agent:preview"
    )
    with respx.mock(assert_all_called=False) as router:
        answer = await preview_dispatch(
            operator=agent, connector_id=connector_id, op_id=op_id, target=target, params=params
        )
    assert answer["status"] == "ok", (answer.get("error"), answer.get("extras"))
    assert answer["preview_hash"]
    assert router.calls.call_count == 0


_ON_MAIN = Path(__file__).parent / "data" / "agent_preview_on_main.json"

#: The pairs of ``CUSTOM_POLICY`` and ``PREVIEW_TYPED_WRITES``, in the column order of the file.
_SWITCHES = (("false", "false"), ("true", "false"), ("false", "true"), ("true", "true"))

#: The only answers that may differ from the file, with the reason.
_ALLOWED = {
    ("gh-rest-3 gh.composite.sub_issue_move", "true"): (
        "a safe read before the level move; it now waits, and with the switch on a "
        "waiting operation previews"
    ),
    ("proxmox-api-8.x proxmox.api.get", "true"): (
        "a safe read before the level move; it now waits, and with the switch on a "
        "waiting operation previews"
    ),
}


@pytest.mark.asyncio
async def test_an_agent_gets_the_preview_answer_it_got_before_the_level_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every operation, all four switch pairs, against the answers of main.

    An operation that the file does not name is not judged, and one that the
    file names but that is gone is passed over, so the file never blocks a
    later change. Only the rows of ``_ALLOWED`` may differ.
    """
    on_main = json.loads(_ON_MAIN.read_text(encoding="utf-8"))["answers"]
    rows = [d for d in await register_all_descriptors() if d.tenant_id is None]
    tenant = uuid.UUID("00000000-0000-0000-0000-000000007749")
    differ: dict[tuple[str, str], tuple[bool, bool]] = {}
    for column, (custom_policy, switch) in enumerate(_SWITCHES):
        monkeypatch.setenv("CUSTOM_POLICY", custom_policy)
        monkeypatch.setenv("PREVIEW_TYPED_WRITES", switch)
        get_settings.cache_clear()
        for row in rows:
            key = f"{connector_id_of(row)} {row.op_id}"
            if key not in on_main:
                continue
            seen = await lookup_descriptor(
                tenant_id=tenant,
                product=row.product,
                version=row.version,
                impl_id=row.impl_id,
                op_id=row.op_id,
            )
            assert seen is not None, key
            answer = _is_previewable(seen)
            if answer != on_main[key][column]:
                differ[(key, f"{custom_policy}/{switch}")] = (on_main[key][column], answer)
    allowed = {
        (key, f"{custom_policy}/{switch}")
        for key, switch in _ALLOWED
        for custom_policy in ("false", "true")
    }
    assert set(differ) == allowed, differ
