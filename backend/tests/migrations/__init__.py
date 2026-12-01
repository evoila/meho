# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Database-migration tests for the meho backplane.

Tests in this package assert per-migration data-transformation logic
(backfills, product-split reconciles, seed + retire migrations), the
alembic upgrade/downgrade round-trip, and the Postgres-container
forward-compat rollback. They are relocated out of the flat ``tests/``
tree so the required unit lane can ``--ignore=tests/migrations``. The
``python-migration-tests`` job runs them. It runs on a pull request from a
branch of this repository when the pull request changes, for example, a
migration file, a file in this package, or backend code under
``backend/src/meho_backplane/`` (console templates and ``.md`` files
there do not count). A pull request from a fork skips it. The full list
of paths is in ``docs/codebase/devops.md``, "Migration test path rule".
Docker-less sandboxes skip the pgvector-container tests in
:mod:`test_migration_rollback`; the SQLite-based per-migration tests run
everywhere.
"""
