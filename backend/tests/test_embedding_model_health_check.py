# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``embedding_model`` readiness item and its switch ``EMBEDDING_MODEL_HEALTH_CHECK``.

These tests start the real app (the lifespan start in ``main.py``) and read
the full ``meho_status`` answer:

* with the switch off, a model mismatch gives the same answer
  as matching models, and the start still logs the warning;
* with the switch on (the default), a mismatch adds the ``embedding_model`` item.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from meho_backplane.health import clear_probes, clear_readiness_cache
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import (
    build_operator,
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

OTHER_MODEL = "example/made-up-other-model"

#: Answer fields that hold times or clock readings; they differ between two starts.
_CLOCK_FIELDS = frozenset(
    {"server_time", "written_at", "seconds_since_last_tick", "seconds_since_last_claim"}
)


def _without_clock(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_clock(v) for k, v in value.items() if k not in _CLOCK_FIELDS}
    if isinstance(value, list):
        return [_without_clock(v) for v in value]
    return value


def _store_model(model: str) -> None:
    """Set the model of the stored vectors in the test database file."""
    path = os.environ["DATABASE_URL"].removeprefix("sqlite+aiosqlite:///")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE embedding_state SET model = ?", (model,))


def _start_and_read_status(
    capfd: pytest.CaptureFixture[str],
) -> tuple[dict[str, Any], int]:
    """Start the app, call ``meho_status``; return its answer and the count of mismatch logs.

    The start sets up the JSON log output, so the logs are read from stdout.
    """
    clear_probes()
    clear_readiness_cache()
    operator = build_operator()

    async def _fake_verify() -> Any:
        return operator

    app.dependency_overrides[verify_mcp_jwt_and_bind] = _fake_verify
    try:
        capfd.readouterr()
        with TestClient(app) as client:
            response = post_mcp(
                client,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "meho_status", "arguments": {}},
                },
            )
    finally:
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)
    payload: dict[str, Any] = json.loads(response.json()["result"]["content"][0]["text"])
    return payload, capfd.readouterr().out.count('"event": "embedding_model_mismatch"')


def _check_names(payload: dict[str, Any]) -> list[str]:
    return [check["name"] for check in payload["readiness"]["checks"]]


def test_removed_env_false_still_adds_the_embedding_model_item(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """With removed EMBEDDING_MODEL_HEALTH_CHECK=false, mismatch still adds the check."""
    monkeypatch.setenv("EMBEDDING_MODEL_HEALTH_CHECK", "false")
    get_settings.cache_clear()
    _store_model(OTHER_MODEL)

    payload, warnings = _start_and_read_status(capfd)

    assert warnings == 1
    items = [
        check for check in payload["readiness"]["checks"] if check["name"] == "embedding_model"
    ]
    assert len(items) == 1
    assert items[0]["ok"] is True
    assert OTHER_MODEL in items[0]["detail"]
    assert "reembed" in items[0]["detail"]


def test_matching_models_add_no_item(
    capfd: pytest.CaptureFixture[str],
) -> None:
    get_settings.cache_clear()
    _store_model(get_settings().retrieval_embedding_model)

    payload, warnings = _start_and_read_status(capfd)

    assert warnings == 0
    assert "embedding_model" not in _check_names(payload)


def test_guard_no_file_under_backend_src_names_retired_connector_health_switches() -> None:
    """No file under backend/src/ may name the four retired switch env vars."""
    src_root = Path(__file__).resolve().parents[1] / "src"
    pattern = re.compile(
        r"\b(K8S_NODE_LIST_RESOURCES|KEYCLOAK_ANSWER_REALM"
        r"|FILE_REF_PARAMS|EMBEDDING_MODEL_HEALTH_CHECK)\b"
    )
    hits: list[str] = []
    for path in sorted(src_root.rglob("*")):
        if not path.is_file() or path.suffix not in {".py", ".txt", ".md", ".json", ".yaml"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in pattern.findall(text):
            hits.append(f"{path.relative_to(src_root)}: {match}")
    assert not hits, f"Retired switch names found in backend/src/: {hits}"
