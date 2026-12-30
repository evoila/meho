# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One check of the "this connector has no operations yet" hint, for every surface."""

from __future__ import annotations

from typing import Any

__all__ = ["assert_console_only_import_hint"]

#: Ways to import that the hint must not name: only a person imports, in the console.
_OTHER_WAYS = (
    "meho connector ingest",
    "meho_connector_ingest",
    "/api/v1/connectors/ingest",
    "CLI",
    "REST",
    "MCP",
    "--catalog",
    "--spec",
)


def assert_console_only_import_hint(next_step: dict[str, Any] | None, message: str = "") -> None:
    """*next_step* and *message* send a person to the import wizard, and name no other way."""
    assert next_step is not None
    assert "web console" in next_step["verb"]
    assert "/ui/connectors/registry" in next_step["verb"]
    assert "Only a person" in next_step["rationale"]
    shown = " ".join((next_step["verb"], next_step["rationale"], message))
    assert [way for way in _OTHER_WAYS if way in shown] == []
