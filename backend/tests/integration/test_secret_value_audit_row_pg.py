# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One try to show a console secret value stores both rows on PostgreSQL.

The audit middleware commits the request's own row and the ``shown`` row in
one commit (:mod:`meho_backplane.ui.routes.secret_values.audit`). The
SQLite case is in ``tests/test_ui_secret_values.py``.
"""

from __future__ import annotations

import pytest

from tests._secret_value_sign_in import write_one_shown_row


async def test_the_shown_row_is_stored_on_postgresql(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = await write_one_shown_row(monkeypatch)
    assert sorted(row["path"] for row in rows) == ["/try", "secret_value.web_console"]
    shown = [row for row in rows if row["path"] == "secret_value.web_console"]
    assert [(row["outcome"], row["fields"]) for row in shown] == [("shown", ["x"])]


async def test_a_failing_last_check_stores_both_rows_on_postgresql(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The append-only trigger is on: both rows are written once, with their final status."""
    rows = await write_one_shown_row(monkeypatch, check_fails=True)
    by_path = {row["path"]: row for row in rows}
    assert sorted(by_path) == ["/try", "secret_value.web_console"]
    assert by_path["/try"]["status_code"] == 500
    try_row = by_path["secret_value.web_console"]
    assert (try_row["outcome"], try_row["reason"], try_row["fields"]) == ("failed", "error", [])
