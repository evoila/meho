# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``released`` row of a console secret value is stored on PostgreSQL.

The console sends a value only after it reads its stored ``released`` row
back (:mod:`meho_backplane.ui.routes.secret_values.audit`). The SQLite
case is in ``tests/test_ui_secret_values.py``.
"""

from __future__ import annotations

import pytest

from tests._secret_value_sign_in import write_one_released_row


async def test_the_released_row_is_stored_on_postgresql(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = await write_one_released_row(monkeypatch)
    assert [row["outcome"] for row in rows] == ["released"]
    assert "fields" not in rows[0]
