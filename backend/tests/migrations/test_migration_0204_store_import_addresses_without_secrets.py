# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Alembic migration ``0204_store_import_addresses_without_secrets``.

The step writes the stored form of each import address: no user part, no
query string, no fragment, and a keyed mark when something was left out.
It deletes no row. The made-up secret values are built at run time.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy import text

from meho_backplane.db.engine import reset_engine_for_testing
from meho_backplane.db.migrations import alembic_config
from meho_backplane.operations.ingest.spec_address import existing_stored_form, stored_spec_address
from meho_backplane.settings import get_settings

_REVISION = "0204"
_DOWN_REVISION = "0203"


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    db_path = tmp_path / "migration_0204.db"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", async_url)
    monkeypatch.setenv("PARAMS_HASH_KEY", "k" + secrets.token_hex(16))
    # A database upgrade needs DATABASE_URL and the key only, no sign-in setting.
    for name in ("KEYCLOAK_ISSUER_URL", "KEYCLOAK_AUDIENCE", "VAULT_ADDR"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    reset_engine_for_testing()
    cfg = alembic_config()
    cfg.set_main_option("sqlalchemy.url", async_url)
    try:
        yield cfg, f"sqlite:///{db_path}"
    finally:
        get_settings.cache_clear()
        reset_engine_for_testing()


def _run(sync_url: str, statement: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = sa_create_engine(sync_url)
    try:
        with engine.begin() as conn:
            result = conn.execute(text(statement), params or {})
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        engine.dispose()


def _address(file: str) -> tuple[str, list[str]]:
    """A made-up address with a name, a password and a token, and those values."""
    values = ["u" + secrets.token_hex(4), "p" + secrets.token_hex(6), "t" + secrets.token_hex(8)]
    authority = values[0] + ":" + values[1] + "@" + "localhost"
    return "https://" + authority + "/get?path=" + file + "&sig=" + values[2], values


def _seed(sync_url: str, op_id: str, kind: str, tags: list[str]) -> None:
    _run(
        sync_url,
        "INSERT INTO endpoint_descriptor (id, product, version, impl_id, op_id, source_kind, "
        "method, path, summary, tags, parameter_schema, safety_level, requires_approval, "
        "is_enabled, needs_reingest, created_at, updated_at) VALUES (:id, 'zz', '1.0', "
        "'zz-rest', :op_id, :kind, 'GET', '/x', 'x', :tags, '{}', 'safe', 0, 0, 0, "
        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        {"id": uuid.uuid4().hex, "op_id": op_id, "kind": kind, "tags": json.dumps(tags)},
    )


def _record(sync_url: str, uri: str, sha256: str) -> None:
    _run(
        sync_url,
        "INSERT INTO spec_provenance (id, tenant_id, product, version, impl_id, uri, sha256, "
        "origin, ingested_at) VALUES (:id, NULL, 'zz', '1.0', 'zz-rest', :uri, :sha, 'fetched', "
        "CURRENT_TIMESTAMP)",
        {"id": uuid.uuid4().hex, "uri": uri, "sha": sha256},
    )


def _rows(sync_url: str) -> dict[str, Any]:
    return {
        "tags": dict(_run(sync_url, "SELECT op_id, tags FROM endpoint_descriptor")),
        "records": sorted(_run(sync_url, "SELECT uri, sha256 FROM spec_provenance")),
    }


def test_upgrade_writes_the_stored_form_and_deletes_no_row(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    (first, first_values), (second, second_values) = _address("a.yaml"), _address("b.yaml")
    _seed(sync_url, "GET:/a", "ingested", ["inventory", first, f"spec:{first}"])
    _seed(sync_url, "GET:/b", "ingested", [second, f"spec:{second}"])
    _seed(sync_url, "GET:/plain", "ingested", ["plain.yaml", "spec:plain.yaml"])
    token = "t" + secrets.token_hex(8)
    no_slash = "https://localhost?contact=a" + "@" + "b&sig=" + token
    unreadable = "https://[localhost/c.yaml?sig=" + token
    _seed(sync_url, "GET:/no-slash", "ingested", [no_slash, f"spec:{no_slash}"])
    _seed(sync_url, "GET:/unreadable", "ingested", [f"spec:{unreadable}"])
    _seed(sync_url, "typed.op", "typed", ["x?y", "spec:k?q"])
    # Two records of one scope that differ only in the left-out parts.
    _record(sync_url, first, "sha-of-a")
    _record(sync_url, second, "sha-of-b")
    _record(sync_url, "plain.yaml", "sha-of-plain")

    command.upgrade(cfg, _REVISION)

    stored_first, stored_second = stored_spec_address(first), stored_spec_address(second)
    assert stored_first != stored_second
    after = _rows(sync_url)
    no_slash_tags = json.loads(after["tags"].pop("GET:/no-slash"))
    assert no_slash_tags[-1].startswith("spec:https://localhost;mark=")
    unreadable_tags = json.loads(after["tags"].pop("GET:/unreadable"))
    assert unreadable_tags[-1].startswith("spec:unreadable-address;mark=")
    assert token not in json.dumps([no_slash_tags, unreadable_tags])
    assert {op: json.loads(tags) for op, tags in after["tags"].items()} == {
        "GET:/a": ["inventory", stored_first, f"spec:{stored_first}"],
        "GET:/b": [stored_second, f"spec:{stored_second}"],
        "GET:/plain": ["plain.yaml", "spec:plain.yaml"],
        "typed.op": ["x?y", "spec:k?q"],
    }
    assert after["records"] == sorted(
        [(stored_first, "sha-of-a"), (stored_second, "sha-of-b"), ("plain.yaml", "sha-of-plain")]
    )
    dump = json.dumps(
        [_run(sync_url, "SELECT * FROM endpoint_descriptor"), after["records"]], default=str
    )
    for value in (*first_values, *second_values):
        assert value not in dump

    upgraded = _rows(sync_url)
    command.downgrade(cfg, _DOWN_REVISION)
    assert _rows(sync_url) == upgraded


def test_upgrade_keeps_records_apart_that_differ_only_in_form(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    """Letter case, a default port, a lone ``?`` or ``#``: every record stays, each its own."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    token = "t" + secrets.token_hex(8)
    name, word = "n" + secrets.token_hex(3), "p" + secrets.token_hex(5)
    texts = [
        "https://HOST.localhost/a.yaml?sig=" + token,
        "https://host.localhost/a.yaml?sig=" + token,
        "https://host.localhost:443/a.yaml?sig=" + token,
        "api.yaml?",
        "api.yaml#",
        "//" + name + ":" + word + "@" + "localhost/x?q=" + token,
        "https://xn--bcher-kva.localhost/a.yaml",
        "https://bücher.localhost/a.yaml",
        "https://256.1.1.1/a.yaml?sig=" + token,
        "https://[1:2]/a.yaml",
    ]
    for index, typed in enumerate(texts):
        _record(sync_url, typed, f"sha-{index}")

    command.upgrade(cfg, _REVISION)

    records = _rows(sync_url)["records"]
    assert sorted(sha for _uri, sha in records) == sorted(f"sha-{i}" for i in range(len(texts)))
    by_sha = {sha: uri for uri, sha in records}
    assert len(set(by_sha.values())) == len(texts)
    assert by_sha["sha-0"].startswith("https://HOST.localhost/a.yaml;mark=")
    assert by_sha["sha-2"].startswith("https://host.localhost:443/a.yaml;mark=")
    assert by_sha["sha-5"].startswith("//localhost/x;mark=")
    assert by_sha["sha-6"] == "https://xn--bcher-kva.localhost/a.yaml"
    assert by_sha["sha-7"].startswith("https://xn--bcher-kva.localhost/a.yaml;mark=")
    for value in (token, name, word):
        assert value not in json.dumps(records)
    assert by_sha["sha-8"].startswith("https://256.1.1.1/a.yaml;mark=")
    assert by_sha["sha-9"].startswith("https://[1:2]/a.yaml;mark=")


def test_a_record_with_a_second_mark_gives_it_to_its_operations(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    """A record whose stored form another record of its scope has already."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    taken = existing_stored_form("api.yaml?")
    _record(sync_url, taken, "sha-stored")
    _record(sync_url, "api.yaml?", "sha-old")
    _seed(sync_url, "GET:/old", "ingested", ["spec:api.yaml?"])

    command.upgrade(cfg, _REVISION)

    records = {sha: uri for uri, sha in _rows(sync_url)["records"]}
    assert records["sha-stored"] == taken
    assert records["sha-old"].startswith(taken + ";mark=")
    tags = json.loads(_rows(sync_url)["tags"]["GET:/old"])
    assert tags == [f"spec:{records['sha-old']}"]
