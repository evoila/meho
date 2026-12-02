# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The keep time of stored answers, on PostgreSQL.

Runs the ``check_*`` cases of :mod:`tests.test_stored_answer_retention` on
the production dialect: the JSON path filters, ``FOR UPDATE SKIP LOCKED``
and the ``coalesce`` order run there as in production. The ``pg_engine``
fixture skips the module when Docker is not there; CI runs it.
"""

from __future__ import annotations

from tests.test_stored_answer_retention import (
    check_a_runbook_check_step_reads_the_stub,
    check_a_second_run_changes_nothing,
    check_a_step_that_waits_again_keeps_its_request,
    check_old_answers_go_and_the_rest_stays,
    check_state_rules_read_the_stub_like_the_answer,
    check_the_audit_log_is_not_changed,
)


async def test_old_answers_go_and_the_rest_stays_pg(pg_engine: None) -> None:
    await check_old_answers_go_and_the_rest_stays()


async def test_a_second_run_changes_nothing_pg(pg_engine: None) -> None:
    await check_a_second_run_changes_nothing()


async def test_the_audit_log_is_not_changed_pg(pg_engine: None) -> None:
    await check_the_audit_log_is_not_changed()


async def test_state_rules_read_the_stub_like_the_answer_pg(pg_engine: None) -> None:
    await check_state_rules_read_the_stub_like_the_answer()


async def test_a_runbook_check_step_reads_the_stub_pg(pg_engine: None) -> None:
    await check_a_runbook_check_step_reads_the_stub()


async def test_a_step_that_waits_again_keeps_its_request_pg(pg_engine: None) -> None:
    await check_a_step_that_waits_again_keeps_its_request()
