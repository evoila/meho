# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``policy.apply`` with ``plan_sha256``: the plan the caller looked at, or no import.

The value is optional. A call that gives it does not wait when the plan of
the operation is another one. The same holds for ``preview_operation`` and
for a run that has no approval card.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from meho_backplane.connectors.policy.apply import (
    PLAN_NOT_THE_PREVIEW,
    POLICY_APPLY_OP_ID,
    plan_sha256,
    policy_apply,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations.dispatcher import dispatch
from meho_backplane.operations.meta_tools import preview_operation
from meho_backplane.policy.service import build_plan

from . import _install_limits_helpers as h
from ._install_limits_helpers import embedding_fixture  # noqa: F401
from ._targets_helpers import _settings_env  # noqa: F401

pytestmark = pytest.mark.asyncio

_FILE = h.FILE_P
_OTHER = "0" * 64


@pytest.fixture(autouse=True)
async def _ops(_settings_env: None, embedding: AsyncMock) -> None:  # noqa: F811
    await h.setup_ops(embedding)


async def _params() -> dict[str, Any]:
    """The values of an import whose caller looked at the plan."""
    async with get_sessionmaker()() as session:
        plan = await build_plan(session, scope="install", tenant_id=None, content=_FILE.encode())
    assert plan.diff and not plan.mistakes and not plan.no_change
    return {**await h.apply_params(_FILE), "plan_sha256": plan_sha256(vars(plan))}


async def _ask(params: dict[str, Any]) -> Any:
    return await dispatch(
        operator=h.person("admin-a"),
        connector_id=h.CONNECTOR,
        op_id=POLICY_APPLY_OP_ID,
        target=None,
        params=params,
    )


async def test_the_previewed_plan_waits_and_the_approved_import_runs() -> None:
    params = await _params()
    asked = await _ask(params)
    assert asked.status == "awaiting_approval", asked.error
    (request,) = await h.pending_requests()
    assert request.proposed_effect["preview"]["plan_sha256"] == params["plan_sha256"]
    done = await h.approve(request.id, h.person("admin-a"))
    assert done.status == "ok", done.error
    assert await h.stored_install() is not None


async def test_a_call_without_the_hash_waits_as_before() -> None:
    params = await _params()
    del params["plan_sha256"]
    assert (await _ask(params)).status == "awaiting_approval"
    (request,) = await h.pending_requests()
    assert "plan_sha256" not in request.proposed_effect["preview"]


async def test_another_plan_does_not_wait() -> None:
    asked = await _ask({**await _params(), "plan_sha256": _OTHER})
    assert asked.status == "denied"
    assert PLAN_NOT_THE_PREVIEW in str(asked.error)
    assert await h.requests() == []


@pytest.mark.parametrize("value", [None, "", "abc", 7, [], {}, "A" * 64])
async def test_a_value_that_is_no_hash_is_refused(value: Any) -> None:
    asked = await _ask({**await _params(), "plan_sha256": value})
    assert asked.status not in ("ok", "awaiting_approval")
    assert await h.requests() == []


async def test_preview_operation_gives_the_same_answer() -> None:
    """Its card has short lists, but the hash is of the whole plan."""
    params = await _params()
    answers = [
        await preview_operation(
            h.person("admin-a"),
            {"connector_id": h.CONNECTOR, "op_id": POLICY_APPLY_OP_ID, "params": sent},
        )
        for sent in (params, {**params, "plan_sha256": _OTHER})
    ]
    assert answers[0]["status"] == "ok", answers[0]
    assert answers[1]["status"] == "error"
    assert PLAN_NOT_THE_PREVIEW in str(answers[1])


async def test_a_run_with_no_card_checks_the_hash_too() -> None:
    params = await _params()
    admin = h.person("admin-a")
    with pytest.raises(ValueError, match="changed after the preview"):
        await policy_apply(admin, None, {**params, "plan_sha256": _OTHER})
    assert await h.stored_install() is None
    assert (await policy_apply(admin, None, params))["applied"] is True
