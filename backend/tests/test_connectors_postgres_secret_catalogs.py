# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for secret-bearing PostgreSQL catalog, function, and SHOW refusals."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.postgres import (
    PostgresConnector,
    PostgresReadOnlyError,
    assert_no_admin_functions,
    assert_no_secret_catalogs,
)
from meho_backplane.connectors.postgres.query_guard import (
    DENIED_FUNCTION_PREFIXES,
    DENIED_FUNCTIONS,
    DENIED_RELATIONS,
    SECRET_TEXT_SETTINGS,
    denied_function_in,
    denied_relation_in,
)

_EXPECTED_DENIED_RELATIONS: tuple[str, ...] = (
    "pg_authid",
    "pg_shadow",
    "pg_subscription",
    "pg_user_mapping",
    "pg_user_mappings",
    "_pg_user_mappings",
    "user_mapping_options",
    "pg_foreign_server",
    "_pg_foreign_servers",
    "foreign_server_options",
    "pg_foreign_table",
    "_pg_foreign_tables",
    "foreign_table_options",
    "pg_foreign_data_wrapper",
    "_pg_foreign_data_wrappers",
    "foreign_data_wrapper_options",
    "pg_hba_file_rules",
    "pg_stat_activity",
    "pg_stat_get_activity",
    "pg_stat_get_backend_activity",
    "pg_stat_statements",
    "pg_stat_statements_info",
    "pg_settings",
    "pg_file_settings",
    "pg_show_all_settings",
    "pg_show_all_file_settings",
    "current_setting",
    "pg_db_role_setting",
    "pg_roles",
    "pg_user",
    "pg_proc",
    "pg_get_functiondef",
    "pg_get_function_sqlbody",
    "pg_get_function_arguments",
    "pg_get_function_arg_default",
    "routines",
    "parameters",
    "pg_statistic",
    "pg_stats",
    "pg_stats_ext",
    "pg_stats_ext_exprs",
    "pg_statistic_ext_data",
)


class _Target:
    def __init__(self) -> None:
        self.id = uuid.uuid4()
        self.tenant_id = uuid.UUID("00000000-0000-0000-0000-0000000000c0")
        self.name = "pg-demo"
        self.host = "pg.example.test"
        self.port = 5432
        self.secret_ref = None
        self.extras: dict[str, Any] = {}


def _operator() -> Operator:
    return Operator(
        sub="pg-tester",
        raw_jwt="tok",
        tenant_id=uuid.UUID("00000000-0000-0000-0000-0000000000c0"),
        tenant_role=TenantRole.OPERATOR,
    )


def test_denied_relations_contains_every_expected_catalog_and_is_lower_case() -> None:
    assert set(_EXPECTED_DENIED_RELATIONS) == set(DENIED_RELATIONS)
    assert all(name == name.lower() for name in DENIED_RELATIONS)
    assert all(reason.strip() for reason in DENIED_RELATIONS.values())


@pytest.mark.parametrize("name", _EXPECTED_DENIED_RELATIONS)
def test_every_denied_relation_is_refused_in_multiple_spellings(name: str) -> None:
    spellings = (
        f"SELECT * FROM {name}",
        f"SELECT * FROM pg_catalog.{name}",
        f"SELECT * FROM information_schema.{name}",
        f'SELECT * FROM "{name.upper()}"',
        f"SELECT * FROM {name.upper()} -- comment",
        f"WITH x AS (SELECT * FROM {name}) SELECT * FROM x",
    )
    for sql in spellings:
        assert denied_relation_in(sql) == name
        with pytest.raises(PostgresReadOnlyError, match=name):
            assert_no_secret_catalogs(sql)


@pytest.mark.parametrize(
    ("sql", "name"),
    [
        ("SELECT get_raw_page('pg_authid', 0)", "get_raw_page"),
        ("SELECT * FROM public.GET_RAW_PAGE('orders', 'main', 0)", "get_raw_page"),
        ("SELECT * FROM pg_get_wal_block_info('0/1', '0/2')", "pg_get_wal_block_info"),
        (
            "SELECT * FROM xpath_table('id', 'doc', 't', '/a', 'true') AS x(id int, a text)",
            "xpath_table",
        ),
        ("SELECT table_to_xml('orders', true, false, '')", "table_to_xml"),
        ("SELECT TABLE_TO_XMLSCHEMA('orders', true, false, '')", "table_to_xmlschema"),
        (
            "SELECT pg_catalog.table_to_xml_and_xmlschema('orders', true, false, '')",
            "table_to_xml_and_xmlschema",
        ),
        ("SELECT schema_to_xml('public', true, false, '')", "schema_to_xml"),
        ("SELECT schema_to_xmlschema('public', true, false, '')", "schema_to_xmlschema"),
        ("SELECT database_to_xml(true, false, '')", "database_to_xml"),
        ("SELECT database_to_xml_and_xmlschema(true, false, '')", "database_to_xml_and_xmlschema"),
    ],
)
def test_new_secret_adjacent_functions_and_prefixes_are_refused(sql: str, name: str) -> None:
    assert "get_raw_page" in DENIED_FUNCTIONS
    assert "pg_get_wal_block_info" in DENIED_FUNCTIONS
    assert "xpath_table" in DENIED_FUNCTIONS
    for prefix in ("table_to_xml", "schema_to_xml", "database_to_xml"):
        assert prefix in DENIED_FUNCTION_PREFIXES
    assert denied_function_in(sql) == name
    with pytest.raises(PostgresReadOnlyError, match=name):
        assert_no_admin_functions(sql)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SHOW ALL", "all"),
        ("show all;", "all"),
        ("/* outer /* nested */ comment */ SHOW ALL", "all"),
        ("-- leading line comment\nSHOW all", "all"),
        ("SHOW primary_conninfo", "primary_conninfo"),
        ("SHOW PRIMARY_CONNINFO", "primary_conninfo"),
        ("SHOW archive_command", "archive_command"),
        ("SHOW restore_command", "restore_command"),
        ("SHOW archive_cleanup_command", "archive_cleanup_command"),
        ("SHOW recovery_end_command", "recovery_end_command"),
        ("SHOW ssl_passphrase_command", "ssl_passphrase_command"),
        ('/* c */ SHOW "primary_conninfo"', "primary_conninfo"),
        ("SHOW pgrst.jwt_secret", "custom extension settings"),
        ('SHOW "pgrst"."jwt_secret"', "custom extension settings"),
    ],
)
def test_show_all_and_secret_settings_are_refused(sql: str, expected: str) -> None:
    with pytest.raises(PostgresReadOnlyError, match=expected):
        assert_no_secret_catalogs(sql)


def test_every_secret_text_setting_is_refused_by_show() -> None:
    for setting in sorted(SECRET_TEXT_SETTINGS):
        with pytest.raises(PostgresReadOnlyError, match=setting):
            assert_no_secret_catalogs(f"SHOW {setting}")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "SELECT count(*) FROM orders",
        "SELECT * FROM pg_class",
        "SELECT * FROM pg_stat_user_tables",
        "SELECT * FROM pg_replication_origin_status",
        "SHOW statement_timeout",
        "SHOW max_connections",
        "SHOW server_version",
        "EXPLAIN SELECT * FROM orders",
    ],
)
def test_plain_reads_and_safe_show_pass_secret_catalog_guard(sql: str) -> None:
    assert denied_relation_in(sql) is None
    assert_no_secret_catalogs(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM pg_authid",
        "SELECT * FROM pg_db_role_setting",
        "SELECT rolconfig FROM pg_roles",
        "SELECT useconfig FROM pg_user",
        "SELECT * FROM foreign_table_options",
        "SELECT current_setting('primary_conninfo')",
        "SHOW ALL",
        "SHOW primary_conninfo",
        "SHOW pgrst.jwt_secret",
        "SELECT proconfig FROM pg_catalog.pg_proc",
        "SELECT pg_get_functiondef('public.demo()'::regprocedure)",
        "SELECT pg_get_function_sqlbody('public.demo()'::regprocedure)",
        "SELECT pg_get_function_arguments('public.demo(text)'::regprocedure)",
        "SELECT pg_get_function_arg_default('public.demo(text)'::regprocedure, 1)",
        "SELECT routine_definition FROM information_schema.routines",
        "SELECT parameter_default FROM information_schema.parameters",
        "SELECT table_to_xml('orders', true, false, '')",
    ],
)
async def test_connector_refuses_secret_catalogs_and_show_before_opening_connection(
    sql: str,
) -> None:
    connector = PostgresConnector()
    with patch(
        "meho_backplane.connectors.postgres.connector.connect_read_only",
        new_callable=AsyncMock,
    ) as connect_mock:
        with pytest.raises(PostgresReadOnlyError):
            await connector.run_query(_operator(), _Target(), {"sql": sql})
        connect_mock.assert_not_awaited()
