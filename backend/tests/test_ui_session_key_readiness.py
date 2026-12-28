# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the ``ui_session_key`` readiness probe and Fernet validation.

Guards against malformed ``UI_SESSION_ENCRYPTION_KEY`` values — especially
32-byte keys encoded with standard Base64 (``+`` and ``/``, as
``openssl rand -base64 32`` emits), which ``cryptography >= 51`` rejects
inside ``Fernet()`` at runtime on the first ``GET /ui/auth/login``.
"""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from meho_backplane.health import (
    clear_probes,
    clear_readiness_cache,
    register_probe,
)
from meho_backplane.health import router as health_router
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.readiness_probe import (
    PROBE_NAME,
    fernet_key_problem,
    fernet_key_state,
    ui_session_key_readiness_probe,
)


def _standard_base64_32_byte_key() -> str:
    """Return a 32-byte key in standard Base64 guaranteed to contain '+' and '/'."""
    raw = bytes([0xFB, 0xEF, 0xFF] * 10 + [0x01, 0x02])
    key = base64.b64encode(raw).decode("ascii")
    assert "+" in key and "/" in key
    assert len(key) == 44
    return key


def _make_ready_client() -> TestClient:
    app = FastAPI()
    app.include_router(health_router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clean_probe_state(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_probes()
    clear_readiness_cache()
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://meho:secret@db.test:5432/meho")
    monkeypatch.setenv("METRICS_ALLOW_UNAUTHENTICATED", "true")
    get_settings.cache_clear()
    yield
    clear_probes()
    clear_readiness_cache()
    get_settings.cache_clear()


def test_probe_ok_when_key_is_valid_urlsafe_fernet(monkeypatch: pytest.MonkeyPatch) -> None:
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", key)
    get_settings.cache_clear()

    result = ui_session_key_readiness_probe()
    assert result.name == PROBE_NAME
    assert result.ok is True
    assert result.detail == "valid"
    assert key not in (result.detail or "")


def test_probe_ok_when_key_is_unset_for_api_only_installs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("UI_SESSION_ENCRYPTION_KEY", raising=False)
    get_settings.cache_clear()

    result = ui_session_key_readiness_probe()
    assert result.name == PROBE_NAME
    assert result.ok is True
    assert result.detail == "not configured"


def test_probe_fails_on_standard_base64_key_with_plus_and_slash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    std_key = _standard_base64_32_byte_key()
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", std_key)
    get_settings.cache_clear()

    result = ui_session_key_readiness_probe()
    assert result.name == PROBE_NAME
    assert result.ok is False
    assert result.detail is not None
    assert "standard base64" in result.detail
    assert "url-safe base64" in result.detail
    assert std_key not in result.detail
    assert std_key[:8] not in result.detail


@pytest.mark.parametrize(
    "bad_key",
    [
        "not-a-valid-fernet-key-canary-987654321",
        base64.urlsafe_b64encode(b"too-short").decode("ascii"),
        "non-ascii-\u00e9-canary-secret-value",
        "   short-spaces   ",
    ],
)
def test_probe_fails_closed_without_leaking_key_value(
    monkeypatch: pytest.MonkeyPatch,
    bad_key: str,
) -> None:
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", bad_key)
    get_settings.cache_clear()

    result = ui_session_key_readiness_probe()
    assert result.ok is False
    assert result.detail is not None
    assert "UI_SESSION_ENCRYPTION_KEY" in result.detail
    assert bad_key not in result.detail
    stripped = bad_key.strip()
    assert stripped not in result.detail
    assert stripped[:8] not in result.detail


def test_ready_endpoint_returns_503_when_session_key_is_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    std_key = _standard_base64_32_byte_key()
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "canary-client-secret-value")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", std_key)
    get_settings.cache_clear()

    register_probe(PROBE_NAME, ui_session_key_readiness_probe)
    client = _make_ready_client()

    resp = client.get("/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"

    check = next(c for c in body["checks"] if c["name"] == PROBE_NAME)
    assert check["ok"] is False
    assert "standard base64" in check["detail"]

    ui_feature = body["features"]["ui_surface"]
    assert ui_feature["configured"] is False
    assert ui_feature["session_key"] == "malformed"
    assert ui_feature["missing_env"] == ["UI_SESSION_ENCRYPTION_KEY"]

    raw_json = json.dumps(body)
    assert std_key not in raw_json
    assert std_key[:8] not in raw_json
    assert "canary-client-secret-value" not in raw_json


def test_ready_endpoint_returns_200_when_session_key_is_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "canary-client-secret-value")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", valid_key)
    get_settings.cache_clear()

    register_probe(PROBE_NAME, ui_session_key_readiness_probe)
    client = _make_ready_client()

    resp = client.get("/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    check = next(c for c in body["checks"] if c["name"] == PROBE_NAME)
    assert check == {"name": PROBE_NAME, "ok": True, "detail": "valid"}
    assert body["features"]["ui_surface"]["configured"] is True
    assert body["features"]["ui_surface"]["session_key"] == "configured"
    assert valid_key not in json.dumps(body)


def test_fernet_key_helpers_cover_empty_valid_and_invalid() -> None:
    assert fernet_key_problem("") is None
    assert fernet_key_state("") == "missing"

    good = Fernet.generate_key().decode("ascii")
    assert fernet_key_problem(good) is None
    assert fernet_key_state(good) == "configured"

    std = _standard_base64_32_byte_key()
    assert fernet_key_state(std) == "malformed"
    problem = fernet_key_problem(std, env_var="APPROVAL_HANDOFF_ENCRYPTION_KEY")
    assert problem is not None
    assert "APPROVAL_HANDOFF_ENCRYPTION_KEY" in problem
    assert std not in problem
