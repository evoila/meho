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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import respx
from sqlalchemy import delete

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationPolicyOverride, TenantPolicy
from meho_backplane.operations import reset_dispatcher_caches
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
        reset_dispatcher_caches()
        for op_id in sorted(LEVEL_MOVE_OPS):
            stored = rows[op_id]
            row = await lookup_descriptor(
                tenant_id=_TENANT,
                product=stored.product,
                version=stored.version,
                impl_id=stored.impl_id,
                op_id=op_id,
            )
            assert row is not None, op_id
            assert row.requires_approval, op_id
            assert row.safety_level != "destructive", op_id
            assert _is_previewable(row) is previewable, (op_id, switch)


#: The operation that previews with ``PREVIEW_TYPED_WRITES`` on and did
#: not before the level move: it was a ``safe`` read and waits after the move.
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


_ON_MAIN = Path(__file__).parent / "data" / "agent_preview_answers_on_main.json"
_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007749")

#: The stored overrides, in the group order of the file: none, then
#: ``requires_approval`` true or false, stored for the tenant or for the install.
_OVERRIDES: tuple[tuple[str, bool | None, bool], ...] = (
    ("none", None, False),
    ("tenant_true", True, True),
    ("tenant_false", False, True),
    ("install_true", True, False),
    ("install_false", False, False),
)

#: The pairs of ``CUSTOM_POLICY`` and ``PREVIEW_TYPED_WRITES``, in the column order of a group.
_SWITCHES = (("false", "false"), ("true", "false"), ("false", "true"), ("true", "true"))

#: The operation whose answer may differ from the file, and why. It was a
#: ``safe`` read before the level move and waits after it; with the switch on,
#: a waiting operation previews. So it differs exactly where main gave no
#: preview with the switch on.
_ALLOWED = {
    "gh-rest-3 gh.composite.sub_issue_move": "a safe read before the move; it waits after it",
}
_ALLOWED_DIFFERENCES = {
    (key, override, custom_policy, "true")
    for key in _ALLOWED
    for override in ("none", "tenant_false", "install_false")
    for custom_policy in ("false", "true")
}


async def _store_overrides(
    rows: list[EndpointDescriptor], value: bool | None, tenant: bool
) -> None:
    """Replace every stored override with one per row (none when *value* is ``None``)."""
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(delete(OperationPolicyOverride))
        if value is None:
            return
        for row in rows:
            session.add(
                OperationPolicyOverride(
                    tenant_id=_TENANT if tenant else None,
                    product=row.product,
                    version=row.version,
                    impl_id=row.impl_id,
                    op_id=row.op_id,
                    requires_approval=value,
                    reason="compare with main",
                    set_by_sub="test",
                    set_at=datetime.now(UTC),
                )
            )


@pytest.mark.asyncio
async def test_an_agent_gets_the_preview_answer_it_got_before_the_level_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every operation, five stored overrides, four switch pairs, against main's answers.

    An operation that the file does not name is not judged, and one that the
    file names but that is gone is passed over, so the file never blocks a
    later change. Only ``_ALLOWED_DIFFERENCES`` may differ, and all of them do.
    """
    on_main = json.loads(_ON_MAIN.read_text(encoding="utf-8"))["answers"]
    rows = [d for d in await register_all_descriptors() if d.tenant_id is None]
    differ: set[tuple[str, str, str, str]] = set()
    for group, (override, value, tenant) in enumerate(_OVERRIDES):
        await _store_overrides(rows, value, tenant)
        for column, (custom_policy, switch) in enumerate(_SWITCHES):
            monkeypatch.setenv("CUSTOM_POLICY", custom_policy)
            monkeypatch.setenv("PREVIEW_TYPED_WRITES", switch)
            get_settings.cache_clear()
            reset_dispatcher_caches()
            for row in rows:
                key = f"{connector_id_of(row)} {row.op_id}"
                if key not in on_main:
                    continue
                seen = await lookup_descriptor(
                    tenant_id=_TENANT,
                    product=row.product,
                    version=row.version,
                    impl_id=row.impl_id,
                    op_id=row.op_id,
                )
                assert seen is not None, key
                expected = on_main[key].split()[group][column] == "1"
                if _is_previewable(seen) is not expected:
                    differ.add((key, override, custom_policy, switch))
    await _store_overrides(rows, None, False)
    assert differ == _ALLOWED_DIFFERENCES, sorted(differ ^ _ALLOWED_DIFFERENCES)


@pytest.mark.asyncio
@pytest.mark.parametrize(("value", "status"), [(None, "unavailable"), (True, "ok")])
async def test_a_stored_tenant_override_opens_the_preview_of_a_moved_operation(
    monkeypatch: pytest.MonkeyPatch, value: bool | None, status: str
) -> None:
    """``bind9.config.reload`` with both switches off: a stored approval override opens it."""
    rows = [d for d in await register_all_descriptors() if d.tenant_id is None]
    reload_row = next(row for row in rows if row.op_id == "bind9.config.reload")
    monkeypatch.setenv("CUSTOM_POLICY", "false")
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "false")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    await _store_overrides([reload_row], value, True)
    agent = _make_operator(
        sub="agent:preview", principal_kind=PrincipalKind.AGENT, client_id="agent:preview"
    )
    agent = agent.model_copy(update={"tenant_id": _TENANT})
    try:
        with respx.mock(assert_all_called=False) as router:
            answer = await preview_dispatch(
                operator=agent,
                connector_id=connector_id_of(reload_row),
                op_id="bind9.config.reload",
                target=_FakeTarget(
                    product="bind9", version="9.18", name="dns-target", host="dns.test"
                ),
                params={},
            )
        assert answer["status"] == status, (answer.get("error"), answer.get("extras"))
        assert router.calls.call_count == 0
        if status == "ok":
            assert answer["preview_hash"]
    finally:
        await _store_overrides([reload_row], None, True)


@pytest.mark.asyncio
async def test_a_stored_always_wait_gives_the_moved_operations_main_s_preview_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 16 moved operations, with a stored classification that makes each always wait."""
    on_main = json.loads(_ON_MAIN.read_text(encoding="utf-8"))["answers_always_wait"]
    rows = {
        f"{connector_id_of(d)} {d.op_id}": d
        for d in await register_all_descriptors()
        if d.tenant_id is None and d.op_id in LEVEL_MOVE_OPS
    }
    assert set(rows) == set(on_main)
    document = {
        "classifications": [
            {"match": {"op": op_id}, "always_wait": True} for op_id in sorted(LEVEL_MOVE_OPS)
        ]
    }
    async with get_sessionmaker()() as session, session.begin():
        session.add(TenantPolicy(tenant_id=None, document=document, set_by_sub="test"))
    try:
        for column, (custom_policy, switch) in enumerate(_SWITCHES):
            monkeypatch.setenv("CUSTOM_POLICY", custom_policy)
            monkeypatch.setenv("PREVIEW_TYPED_WRITES", switch)
            get_settings.cache_clear()
            reset_dispatcher_caches()
            for key, row in rows.items():
                seen = await lookup_descriptor(
                    tenant_id=_TENANT,
                    product=row.product,
                    version=row.version,
                    impl_id=row.impl_id,
                    op_id=row.op_id,
                )
                assert seen is not None and seen.policy_always_wait, key
                assert _is_previewable(seen) is (on_main[key][column] == "1"), (key, column)
    finally:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(delete(TenantPolicy))
