# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A tagged value YAML cannot build, through ``/api/v1/policy``.

``!!bool maybe``, ``!!timestamp abc`` and ``!!int abc`` make the YAML library
raise while it builds the value. Validate, preview and import answer such a
file like any other mistake: one sentence with the line, the same status
codes as a date that is no real date, with ``CUSTOM_POLICY`` on and off
(``POLICY_CLASSIFICATION`` on, so the import reads the file when it is off).
The answer never repeats the value, and nothing is stored or waits.

Drives the production ``meho_backplane.main:app``. DB is the autouse
per-test SQLite + ``alembic upgrade head``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, PolicyRevision, TenantPolicy
from meho_backplane.settings import get_settings

from . import _install_limits_helpers as h
from ._install_limits_helpers import (
    client_fixture,  # noqa: F401
    embedding_fixture,  # noqa: F401
)
from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_KEYPAIR = make_rsa_keypair("kid-policy-yaml-tags")

#: The bad value on line 2 (a top-level text) and on line 5 (inside an item).
_FILES = {
    "top": ("policy: v1\ndescription: {value}\n", 2),
    "item": (
        "policy: v1\nclassifications:\n- match: {{connector: inslim}}\n"
        "  category: compute\n  labels: [{value}]\n",
        5,
    ),
}


@pytest.fixture(name="switch", params=["on", "off"])
def switch_fixture(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("CUSTOM_POLICY", "true" if request.param == "on" else "false")
    # The import needs this older switch while CUSTOM_POLICY is off.
    monkeypatch.setenv("POLICY_CLASSIFICATION", "true")
    get_settings.cache_clear()
    return str(request.param)


async def _stored() -> list[Any]:
    async with get_sessionmaker()() as session:
        return [
            *(await session.execute(select(TenantPolicy))).scalars().all(),
            *(await session.execute(select(PolicyRevision))).scalars().all(),
            *(await session.execute(select(ApprovalRequest))).scalars().all(),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "yaml_type"),
    [("!!bool maybe", "bool"), ("!!timestamp abc", "timestamp"), ("!!int abc", "int")],
    ids=["bool", "timestamp", "int"],
)
@pytest.mark.parametrize("where", sorted(_FILES))
async def test_a_tagged_value_yaml_cannot_build_is_refused_with_its_line(
    client: TestClient, embedding: AsyncMock, switch: str, value: str, yaml_type: str, where: str
) -> None:
    await h.setup_ops(embedding)
    template, line = _FILES[where]
    content = template.format(value=value)
    assert value in content.splitlines()[line - 1]
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEYPAIR))
        bearer = h.token(_KEYPAIR)
        checked = h.post(client, "validate", bearer, content)
        preview = h.post(client, "import", bearer, content, preview="true")
        asked = h.post(client, "import", bearer, content)
    expected = [
        f"Line {line}: the value cannot be read as `!!{yaml_type}`; fix the value or drop the tag."
    ]
    assert checked.status_code == 200, checked.text
    assert checked.json()["mistakes"] == expected, checked.text
    assert preview.status_code == 200, preview.text
    assert preview.json()["mistakes"] == expected, preview.text
    assert asked.status_code == 422, asked.text
    assert asked.json()["mistakes"] == expected, asked.text
    bad_text = value.split()[-1]
    for answer in (checked, preview, asked):
        assert bad_text not in answer.text
    assert await _stored() == []
