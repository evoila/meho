# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The search of the command palette on PostgreSQL.

The other names of a target are an array there and JSON text on SQLite, and
PostgreSQL compares text in its own way. So each kind is searched once here.
"""

from __future__ import annotations

import uuid

import pytest
from cryptography.fernet import Fernet

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Tenant
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.palette import find_records
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON
from tests.test_ui_command_palette import _OTHER, _TENANT, _agent, _approval, _runbook, _target

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)


async def _paths(tenant: uuid.UUID, text: str) -> list[str]:
    return [row.path for kind in await find_records(tenant, text) for row in kind.rows]


async def test_each_kind_is_found_in_its_own_tenant(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    async with get_sessionmaker()() as session, session.begin():
        for tenant, slug in ((_TENANT, "tenant-a"), (_OTHER, "tenant-b")):
            session.add(Tenant(id=tenant, slug=slug, name=slug))
        await session.flush()
        for tenant in (_TENANT, _OTHER):
            session.add(_target("site-a", tenant, aliases=["first-name", "Second-Name"]))
            session.add(_target("site-b", tenant, aliases=[]))
            session.add(_approval("notes.item.change", tenant, work_ref="gh:example/repo#7"))
            session.add(_agent("helper", tenant))
            session.add(_runbook("deploy", "Old title", tenant, version=1))
            session.add(_runbook("deploy", "Deploy it", tenant, version=2))

    assert await _paths(_TENANT, "second-name") == ["connectors/target/site-a"]
    # The end of one name and the start of the next are not one text.
    assert await _paths(_TENANT, "name,second") == []
    assert await _paths(_TENANT, "SITE-") == [
        "connectors/target/site-a",
        "connectors/target/site-b",
    ]
    assert await _paths(_TENANT, "%") == []
    assert await _paths(_TENANT, "Helper") == ["agents/helper"]
    assert await _paths(_TENANT, "deploy it") == ["runbooks/deploy"]
    assert await _paths(_TENANT, "old title") == []
    (mine,), (theirs,) = await _paths(_TENANT, "repo#7"), await _paths(_OTHER, "repo#7")
    assert mine.startswith("approvals?open=") and mine != theirs
    get_settings.cache_clear()
