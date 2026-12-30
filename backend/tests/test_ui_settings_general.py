# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The first tab of Settings, ``/ui/settings/general``: which MEHO is running.

Every signed-in person may open it. It says "unknown" for a build without data,
it shows no secret, and the reason of a failed check is for a tenant admin.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from meho_backplane import health
from meho_backplane.auth.operator import TenantRole
from meho_backplane.connector_packages import ConnectorPackage
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.settings_general import GENERAL_PATH, build_date
from tests.test_ui_principal_blocks import (  # noqa: F401 -- the fixture applies by import
    _OP_A,
    _TENANT_A,
    _blocks_bff_env,
    _build_app,
    _signed_in,
    _tenants,
)

_SHA = "0123456789abcdef0123456789abcdef01234567"
_REASON = "no answer from vault.internal.example:8200"


@pytest.fixture(autouse=True)
def _build(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GIT_SHA", "BUILD_DATE", "CHART_VERSION", "MEHO_VERSION"):
        monkeypatch.delenv(name, raising=False)


def _checks(monkeypatch: pytest.MonkeyPatch, *results: health.ProbeResult) -> None:
    async def _snapshot(**_kwargs: Any) -> dict[str, object]:
        return health._build_readiness_snapshot(list(results))

    monkeypatch.setattr("meho_backplane.ui.routes.settings_general.readiness_snapshot", _snapshot)


def _open(role: TenantRole, **sign_in: Any) -> str:
    _tenants()
    client, mock, _session = _signed_in("user", _OP_A, None, role=role, **sign_in)
    try:
        answer = client.get(GENERAL_PATH)
    finally:
        mock.stop()
    assert answer.status_code == 200, answer.text
    return answer.text


def _section(html: str, name: str) -> str:
    start = html.index(f'data-general="{name}"')
    end = html.find("data-general=", start + 1)
    return html[start : end if end > 0 else html.index("</main>", start)]


def test_it_shows_the_release_and_the_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_SHA", _SHA)
    monkeypatch.setenv("BUILD_DATE", "2026-12-28T09:30:00+02:00")
    monkeypatch.setenv("MEHO_VERSION", "0.60.0")
    monkeypatch.setenv("CHART_VERSION", "0.60.0")
    package = ConnectorPackage(
        name="extra<b>", version="1.2.3", wheel_digest="sha256:" + "a" * 64, folders=["one", "two"]
    )
    monkeypatch.setattr("meho_backplane.version.installed_connector_packages", lambda: (package,))
    html = _open(TenantRole.READ_ONLY)
    release = _section(html, "release")
    assert "v0.60.0" in release
    assert _SHA in release
    # The page says UTC, also when the build machine wrote another time zone.
    assert re.search(r"2026-12-28\s*<[^>]*>\s*07:30 UTC", release), release
    packages = _section(html, "packages")
    assert "extra&lt;b&gt;" in packages
    assert "extra<b>" not in packages
    assert "one, two" in packages


@pytest.mark.parametrize("date", ["", "yesterday", "unknown"])
def test_a_build_without_data_says_unknown(monkeypatch: pytest.MonkeyPatch, date: str) -> None:
    monkeypatch.setenv("BUILD_DATE", date)
    monkeypatch.setattr("meho_backplane.version.installed_connector_packages", lambda: ())
    html = _open(TenantRole.OPERATOR)
    release = _section(html, "release")
    assert release.count("unknown") >= 3
    assert "not set" in release
    assert "None" not in release
    assert "No extra connector packages" in html


def test_a_date_without_a_time_zone_is_utc() -> None:
    assert build_date("2026-12-28T09:30:00") == datetime(2026, 12, 28, 9, 30, tzinfo=UTC)
    assert build_date("2026-12-28T09:30:00Z") == datetime(2026, 12, 28, 9, 30, tzinfo=UTC)
    assert build_date("28.12.2026") is None


@pytest.mark.parametrize(
    ("role", "sees_reason"),
    [
        (TenantRole.READ_ONLY, False),
        (TenantRole.OPERATOR, False),
        (TenantRole.TENANT_ADMIN, True),
    ],
)
def test_only_an_admin_reads_why_a_check_failed(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole, sees_reason: bool
) -> None:
    _checks(
        monkeypatch,
        health.ProbeResult("database", True, "connected"),
        health.ProbeResult("vault", False, _REASON),
    )
    checks = _section(_open(role), "checks")
    assert "not ready" in checks
    assert re.search(r'data-check="vault".*?>failed<', checks, re.S)
    assert re.search(r'data-check="database".*?>ok<', checks, re.S)
    assert (_REASON in checks) is sees_reason
    assert ("A tenant admin sees the reason here." in checks) is not sees_reason


def test_no_check_at_all_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    _checks(monkeypatch)
    checks = _section(_open(TenantRole.OPERATOR), "checks")
    assert "not ready" in checks
    assert "No check has run yet" in checks


def test_a_reader_sees_neither_the_reason_nor_the_admin_tabs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _checks(monkeypatch, health.ProbeResult("vault", False, _REASON))
    html = _open(TenantRole.READ_ONLY)
    assert _REASON not in html
    assert 'href="/ui/settings"' not in html
    assert 'href="/ui/vault"' not in html
    assert 'href="/ui/account"' in html


def test_the_switches_are_true_and_false_and_no_secret_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made_up = "made-up-value-for-this-test"
    monkeypatch.setenv("KEYCLOAK_CLIENT_SECRET", made_up)
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", made_up)
    get_settings.cache_clear()
    html = _open(TenantRole.TENANT_ADMIN)
    assert made_up not in html
    switches = _section(html, "switches")
    assert re.search(r">(true|false)<", switches)
    assert not re.search(r">(True|False|None)<", switches)


def test_without_a_session_it_leads_to_the_login() -> None:
    from fastapi.testclient import TestClient

    answer = TestClient(_build_app(), follow_redirects=False).get(GENERAL_PATH)
    assert answer.status_code == 302
    assert "/ui/auth/login" in answer.headers["location"]
