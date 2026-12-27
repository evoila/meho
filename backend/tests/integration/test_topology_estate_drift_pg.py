# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What changed on the estate map, read from PostgreSQL.

The unit tests of the same reads run on SQLite. PostgreSQL keeps the zone of a
time, stores a snapshot as ``jsonb`` and reads a report in one snapshot of the
database, so this module checks the answers there too.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import timedelta

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.topology.estate_drift import (
    RemovedAssetNotFoundError,
    read_estate_drift,
    read_removed_asset,
)
from tests import test_ui_topology_estate_drift as unit_tests
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT_A = uuid.UUID("a1111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("b2222222-2222-2222-2222-222222222222")


async def test_the_changes_and_a_removed_node_of_one_tenant(pg_engine: None) -> None:
    first, second = unit_tests._estate(_TENANT_A), unit_tests._estate(_TENANT_B)
    await unit_tests._save(first, second)
    operator = Operator(
        sub="person",
        raw_jwt="unused",
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.OPERATOR,
    )
    since = first.now - timedelta(hours=24)
    with bound_target_view(WHOLE_TENANT):
        drift = await read_estate_drift(operator, since=since, now=first.now)
        gone = await read_removed_asset(operator, first.nodes["gone"], since=since)
        for hidden in (second.nodes["gone"], first.nodes["new"], uuid.uuid4()):
            with pytest.raises(RemovedAssetNotFoundError):
                await read_removed_asset(operator, hidden, since=since)
    assert drift.counts == {
        first.targets["alpha"]: Counter(created=1, updated=1, removed=1),
        first.targets["beta"]: Counter(removed=1),
        "unassigned": Counter(removed=1),
    }
    assert (drift.capped, drift.older_than_history) == (False, False)
    assert drift.history_start == first.now - timedelta(days=80)
    assert (gone.detail.name, gone.group_label) == ("gone", "alpha")
