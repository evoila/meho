# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The limits of one retrieval usage report.

* A window over 90 days, or one that does not start in the past, is refused
  before MEHO reads a row. The console cases are in ``test_ui_retrieval.py``.
* A window with too many rows is refused. The report never covers a part.
* The follow-up check compares each search with a few actions, not with all
  of them, and counts only actions of the same principal and tenant.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import respx
from fastapi.testclient import TestClient

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.retrieval import usage
from meho_backplane.retrieval.usage import (
    SUPPORTED_SURFACES,
    SinceValueError,
    UsageReport,
    UsageTooLargeError,
    compute_usage,
    parse_usage_window,
)
from tests._request_usage_helpers import seed_usage_event
from tests.test_retrieval_usage import (
    _build_app_with_usage_route,
    _make_rsa_keypair,
    _mint_token,
    _mock_discovery_and_jwks,
    _public_jwks,
    _settings_env,  # noqa: F401  (autouse fixture)
)

_NOW = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000a0a0")
_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000b0b0")
_SEARCH = "tool:search_knowledge"
_OTHER_ROUTE = "/api/v1/targets"


# -- the window -----------------------------------------------------------------


@pytest.mark.parametrize("value", ["90d", "2160h", "1h", "2026-02-13T12:00:00+00:00"])
def test_a_window_of_up_to_90_days_is_accepted(value: str) -> None:
    assert _NOW - timedelta(days=90) <= parse_usage_window(value, now=_NOW) < _NOW


@pytest.mark.parametrize("value", ["91d", "2161h", "9999d", "0001-01-01", "2026-02-13T11:59:59"])
def test_a_wider_window_is_refused(value: str) -> None:
    with pytest.raises(SinceValueError, match="at most 90 days"):
        parse_usage_window(value, now=_NOW)


@pytest.mark.parametrize("value", ["0d", "0h", "2026-05-14T12:00:00", "2030-01-01"])
def test_a_window_that_does_not_start_in_the_past_is_refused(value: str) -> None:
    with pytest.raises(SinceValueError, match="must be in the past"):
        parse_usage_window(value, now=_NOW)


@pytest.mark.parametrize("value", ["", "tomorrow", "-5d"])
def test_an_unreadable_since_is_refused(value: str) -> None:
    with pytest.raises(SinceValueError):
        parse_usage_window(value, now=_NOW)


def _rest(since: str) -> Any:
    key = _make_rsa_keypair("kid-A")
    token = _mint_token(
        key, sub="op-1", tenant_role=TenantRole.OPERATOR.value, tenant_id=str(_TENANT)
    )
    with respx.mock as mock_router:
        _mock_discovery_and_jwks(mock_router, _public_jwks(key))
        return TestClient(_build_app_with_usage_route()).get(
            "/api/v1/retrieve/usage",
            params={"since": since},
            headers={"Authorization": f"Bearer {token}"},
        )


@pytest.mark.parametrize("since", ["9999d", "0001-01-01", "2999-01-01"])
def test_rest_refuses_the_window_before_it_reads_a_row(since: str) -> None:
    with patch("meho_backplane.api.v1.retrieve_usage.compute_usage", AsyncMock()) as compute:
        response = _rest(since)
    assert response.status_code == 400, response.text
    compute.assert_not_awaited()


# -- the number of rows ---------------------------------------------------------


async def _report(tenant_id: uuid.UUID = _TENANT) -> UsageReport:
    async with get_sessionmaker()() as session:
        return await compute_usage(
            session=session,
            since=_NOW - timedelta(days=1),
            until=_NOW,
            surfaces=SUPPORTED_SURFACES,
            tenant_id=tenant_id,
            source="request_usage",
        )


async def _seed(count: int, *, route: str = _SEARCH, sub: str = "op-1", **event: Any) -> None:
    for n in range(count):
        await seed_usage_event(
            tenant_id=event.get("tenant_id", _TENANT),
            route=route,
            principal_sub=sub,
            occurred_at=event.get("start", _NOW - timedelta(hours=2)) + timedelta(seconds=n),
        )


@pytest.mark.asyncio
async def test_too_many_rows_are_refused_and_never_counted_in_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(usage, "MAX_USAGE_ROWS", 3)
    await _seed(3)
    assert (await _report()).total_searches == 3

    await _seed(1, route=_OTHER_ROUTE)  # follow-up rows have the same limit
    with pytest.raises(UsageTooLargeError, match="more than 3 usage events"):
        await _report()


@pytest.mark.asyncio
async def test_rows_that_cannot_change_the_report_do_not_count_against_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A login that made no search, and another tenant's rows, are not read."""
    monkeypatch.setattr(usage, "MAX_USAGE_ROWS", 3)
    await _seed(2)
    await _seed(5, route="/api/v1/gateway/{runner}/next", sub="runner:site-1")
    await _seed(5, tenant_id=_OTHER_TENANT)

    assert (await _report()).total_searches == 2


def test_rest_says_that_the_window_holds_too_many_rows() -> None:
    error = UsageTooLargeError("the window holds more than 3 usage events; use a later since")
    with patch("meho_backplane.api.v1.retrieve_usage.compute_usage", AsyncMock(side_effect=error)):
        response = _rest("7d")
    assert (response.status_code, response.json()) == (400, {"detail": str(error)})


# -- the follow-up check --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_follow_up_of_the_same_sub_in_another_tenant_does_not_count() -> None:
    start = _NOW - timedelta(hours=1)
    await _seed(1, start=start)
    await _seed(1, tenant_id=_OTHER_TENANT, start=start)
    await _seed(1, route=_OTHER_ROUTE, tenant_id=_OTHER_TENANT, start=start + timedelta(minutes=1))

    [mine] = (await _report()).buckets
    [other] = (await _report(_OTHER_TENANT)).buckets

    assert (mine.search_count, mine.action_conversion_pct) == (1, 0.0)
    assert (other.search_count, other.action_conversion_pct) == (1, 100.0)


@pytest.mark.parametrize(
    ("offsets", "converted"),
    [
        ([], False),
        ([-1, 0], False),  # before the search, and at the same time
        ([-1, 0, 300], True),  # the last second of the window
        ([0, 301], False),
    ],
)
def test_only_an_action_after_the_search_and_in_the_window_counts(
    offsets: list[int], converted: bool
) -> None:
    timeline = [_NOW + timedelta(seconds=offset) for offset in offsets]
    assert usage._has_conversion(search_occurred_at=_NOW, timeline=timeline) is converted


class _CountedTime(datetime):
    """A time that counts how often it is compared with another."""

    compared = 0

    def __lt__(self, other: datetime) -> bool:
        type(self).compared += 1
        return super().__lt__(other)

    def __gt__(self, other: datetime) -> bool:
        type(self).compared += 1
        return super().__gt__(other)


def test_the_check_does_not_walk_every_earlier_action() -> None:
    """Each search compares about log2(actions) times, for the last search too."""
    actions = 4096
    timeline: list[datetime] = [
        _CountedTime(2026, 5, 1, tzinfo=UTC) + timedelta(minutes=n) for n in range(actions)
    ]
    assert isinstance(timeline[-1], _CountedTime)
    _CountedTime.compared = 0

    for search in timeline[-100:]:
        usage._has_conversion(search_occurred_at=search, timeline=timeline)

    assert 0 < _CountedTime.compared <= 100 * (math.log2(actions) + 2)
