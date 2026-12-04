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
