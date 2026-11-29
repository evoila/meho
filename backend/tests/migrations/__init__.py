# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Database-migration tests for the meho backplane.

Tests in this package assert per-migration data-transformation logic
(backfills, product-split reconciles, seed + retire migrations), the
alembic upgrade/downgrade round-trip, and the Postgres-container
forward-compat rollback. They are relocated out of the flat ``tests/``
tree so the required unit lane can ``--ignore=tests/migrations``. The
``python-migration-tests`` job runs them. On a pull request it runs only
when the pull request changes a migration file, a file in this package,
or backend code under ``backend/src/meho_backplane/`` (console templates
and ``.md`` files there do not count). Docker-less sandboxes skip the pgvector-container tests in
:mod:`test_migration_rollback`; the SQLite-based per-migration tests run
everywhere.
"""
