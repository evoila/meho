# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for hiding secret-bearing connection/command settings in ``postgres.settings``."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from meho_backplane.connectors.postgres.queries import (
    connection_text_mark,
    fetch_settings,
)
from meho_backplane.connectors.postgres.query_guard import COMMAND_TEXT_SETTINGS

_SYNTHETIC_SECRET = "pg-synthetic-" + "secret-value-991"  # gitleaks:allow -- synthetic


def _fake_conn(rows: list[dict[str, Any]]) -> AsyncMock:
    conn = AsyncMock()
    conn.fetch.return_value = rows
    return conn


def _setting_row(
    name: str,
    setting: Any,
    *,
    boot_val: Any = None,
    reset_val: Any = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "setting": setting,
        "unit": None,
        "source": "configuration file",
        "boot_val": boot_val,
        "reset_val": reset_val,
    }


@pytest.mark.parametrize(
    "value",
    [
        f"host=db.internal user=repl password={_SYNTHETIC_SECRET}",  # trufflehog:ignore
        f"host=db.internal SSLPASSWORD={_SYNTHETIC_SECRET}",  # trufflehog:ignore
        f"host=db.internal oauth_client_secret={_SYNTHETIC_SECRET}",
        f"host=db.internal scram_client_key={_SYNTHETIC_SECRET}",
        f"host=db.internal scram_server_key={_SYNTHETIC_SECRET}",
        f"postgresql://repl:{_SYNTHETIC_SECRET}@db.internal:5432/app",  # trufflehog:ignore
        "postgres://db.internal:5432/app",
        "host=db.internal user=repl@corp",
        "host=db.internal user=repl%20name",
        "host=db.internal user=repl\\name",
        "host=db.internal user='repl'",
        'host=db.internal user="repl"',
        (
            "host=db.internal application_name="
            + "ghp_"
            + "1234567890abcdef1234567890abcdef1234"  # gitleaks:allow -- synthetic
        ),
    ],
)
async def test_primary_conninfo_hides_secret_and_strict_char_values(value: str) -> None:
    conn = _fake_conn(
        [
            _setting_row(
                "primary_conninfo",
                value,
                boot_val="",
                reset_val=value,
            )
        ]
    )
    out = await fetch_settings(conn, ["primary_conninfo"])
    assert out["complete"] is True
    assert out["missing"] == []
    row = out["settings"][0]
    expected_mark = connection_text_mark("primary_conninfo")
    assert row["setting"] == expected_mark
    assert row["reset_val"] == expected_mark
    assert row["boot_val"] == ""
    assert _SYNTHETIC_SECRET not in str(out)


@pytest.mark.parametrize(
    "clean_value",
    [
        "",
        "host=pg-primary.internal port=5432 user=replicator sslmode=verify-full",
        "host=10.0.0.10 port=5432 application_name=standby_1",
    ],
)
async def test_primary_conninfo_keeps_clean_and_empty_values(clean_value: str) -> None:
    conn = _fake_conn(
        [
            _setting_row(
                "primary_conninfo",
                clean_value,
                boot_val="",
                reset_val=clean_value,
            )
        ]
    )
    out = await fetch_settings(conn, ["primary_conninfo"])
    assert out["complete"] is True
    row = out["settings"][0]
    assert row["setting"] == clean_value
    assert row["reset_val"] == clean_value


@pytest.mark.parametrize("setting_name", sorted(COMMAND_TEXT_SETTINGS))
async def test_every_command_setting_hides_secret_bearing_commands(setting_name: str) -> None:
    secret_cmd = (
        f"AWS_SECRET_ACCESS_KEY={_SYNTHETIC_SECRET} "  # trufflehog:ignore
        "wal-g wal-push /var/lib/pg/wal"
    )
    conn = _fake_conn(
        [
            _setting_row(
                setting_name,
                secret_cmd,
                boot_val=None,
                reset_val=secret_cmd,
            )
        ]
    )
    out = await fetch_settings(conn, [setting_name])
    assert out["complete"] is True
    row = out["settings"][0]
    expected_mark = connection_text_mark(setting_name)
    assert row["setting"] == expected_mark
    assert row["reset_val"] == expected_mark
    assert row["boot_val"] is None
    assert _SYNTHETIC_SECRET not in str(out)


@pytest.mark.parametrize("setting_name", sorted(COMMAND_TEXT_SETTINGS))
@pytest.mark.parametrize(
    "value",
    [
        "echo audit-example-991 | sshpass -d 0 scp /var/lib/pg/wal archive.example.test:/backups/",
        "echo audit-example-991",
        "/usr/local/bin/archive-wal --sync",
    ],
)
async def test_command_settings_always_hide_non_empty_values_in_all_columns(
    setting_name: str, value: str
) -> None:
    """Every non-empty server command setting is hidden across setting, boot_val, and reset_val."""
    conn = _fake_conn(
        [
            _setting_row(
                setting_name,
                value,
                boot_val=value,
                reset_val=value,
            )
        ]
    )
    out = await fetch_settings(conn, [setting_name])
    assert out["complete"] is True
    row = out["settings"][0]
    mark = connection_text_mark(setting_name)
    assert row["setting"] == mark
    assert row["boot_val"] == mark
    assert row["reset_val"] == mark
    assert value not in str(out)


@pytest.mark.parametrize(
    ("setting_name", "value"),
    [
        ("http.curlopt_userpwd", f"svc:{_SYNTHETIC_SECRET}"),
        ("pgrst.jwt_secret", _SYNTHETIC_SECRET),
        ("custom.api_key", "plain-custom-value"),
    ],
)
async def test_custom_dotted_settings_always_hide_non_empty_values(
    setting_name: str, value: str
) -> None:
    """Extension/custom dotted settings hide non-empty values in every value column."""
    conn = _fake_conn(
        [
            _setting_row(setting_name, value, boot_val=value, reset_val=value),
            _setting_row("custom.empty_setting", "", boot_val=None, reset_val=""),
        ]
    )
    out = await fetch_settings(conn, [setting_name, "custom.empty_setting"])
    assert out["complete"] is True
    by_name = {r["name"]: r for r in out["settings"]}
    mark = connection_text_mark(setting_name)
    assert by_name[setting_name]["setting"] == mark
    assert by_name[setting_name]["boot_val"] == mark
    assert by_name[setting_name]["reset_val"] == mark
    assert value not in str(out)
    assert by_name["custom.empty_setting"]["setting"] == ""
    assert by_name["custom.empty_setting"]["boot_val"] is None
    assert by_name["custom.empty_setting"]["reset_val"] == ""


@pytest.mark.parametrize("setting_name", sorted(COMMAND_TEXT_SETTINGS))
async def test_command_settings_keep_empty_and_none_values(setting_name: str) -> None:
    conn = _fake_conn(
        [
            _setting_row(
                setting_name,
                "",
                boot_val=None,
                reset_val="",
            )
        ]
    )
    out = await fetch_settings(conn, [setting_name])
    assert out["complete"] is True
    row = out["settings"][0]
    assert row["setting"] == ""
    assert row["boot_val"] is None
    assert row["reset_val"] == ""


async def test_odd_values_newlines_non_ascii_and_long_strings_stay_safe() -> None:
    long_secret = "x" * 9900 + f" password={_SYNTHETIC_SECRET}"
    multiline_quoted = "echo 'hello'\ncurl -H 'Authorization: Bearer " + _SYNTHETIC_SECRET + "'"
    non_ascii = f"host=db.internal application_name=prüf password={_SYNTHETIC_SECRET}"
    conn = _fake_conn(
        [
            _setting_row("primary_conninfo", long_secret),
            _setting_row("archive_command", multiline_quoted),
            _setting_row("ssl_passphrase_command", non_ascii),
            _setting_row("restore_command", 12345),
        ]
    )
    out = await fetch_settings(
        conn,
        ["primary_conninfo", "archive_command", "ssl_passphrase_command", "restore_command"],
    )
    assert out["complete"] is True
    by_name = {row["name"]: row for row in out["settings"]}
    assert by_name["primary_conninfo"]["setting"] == connection_text_mark("primary_conninfo")
    assert by_name["archive_command"]["setting"] == connection_text_mark("archive_command")
    assert by_name["ssl_passphrase_command"]["setting"] == connection_text_mark(
        "ssl_passphrase_command"
    )
    assert by_name["restore_command"]["setting"] == connection_text_mark("restore_command")
    assert _SYNTHETIC_SECRET not in str(out)


async def test_non_secret_settings_and_missing_completeness_are_preserved() -> None:
    conn = _fake_conn(
        [
            _setting_row(
                "max_connections",
                "200",
                boot_val="100",
                reset_val="200",
            ),
            _setting_row(
                "primary_conninfo",
                f"host=db.internal password={_SYNTHETIC_SECRET}",  # trufflehog:ignore
            ),
        ]
    )
    out = await fetch_settings(conn, ["max_connections", "primary_conninfo", "unknown_setting"])
    assert out["complete"] is False
    assert out["missing"] == ["unknown_setting"]
    by_name = {row["name"]: row for row in out["settings"]}
    assert by_name["max_connections"]["setting"] == "200"
    assert by_name["primary_conninfo"]["setting"] == connection_text_mark("primary_conninfo")
    assert _SYNTHETIC_SECRET not in str(out)
