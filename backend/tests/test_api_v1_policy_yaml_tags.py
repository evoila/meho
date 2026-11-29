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
from meho_backplane.policy.limits import not_read_mistake
from meho_backplane.policy.risk_levels import RISK_LEVELS_NOT_IN_THIS_VERSION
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


def _ask(client: TestClient, content: str) -> list[Any]:
    """Validate, preview and import *content* as a tenant admin."""
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEYPAIR))
        bearer = h.token(_KEYPAIR)
        return [
            h.post(client, "validate", bearer, content),
            h.post(client, "import", bearer, content, preview="true"),
            h.post(client, "import", bearer, content),
        ]


async def _assert_refused(answers: list[Any], expected: list[str], hidden: str | None) -> None:
    """200, 200 and 422, each with *expected*; nothing stored and *hidden* never shown."""
    checked, preview, asked = answers
    assert checked.status_code == 200, checked.text
    assert preview.status_code == 200, preview.text
    assert asked.status_code == 422, asked.text
    for answer in answers:
        assert answer.json()["mistakes"] == expected, answer.text
        if hidden is not None:
            assert hidden not in answer.text
    assert await _stored() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("merge", "line"),
    [
        ("<<: !!bool {risk_levels: []}", 2),
        ("<<: !!int {risk_levels: []}", 2),
        ("<<: !!seq {risk_levels: []}", 2),
        ("<<: [!!bool {risk_levels: []}]", 2),
        ("description: x\n<<: !!str {risk_levels: []}", 3),
    ],
    ids=["bool", "int", "seq", "in-a-list", "str-on-line-3"],
)
async def test_a_tagged_merge_value_that_brings_in_risk_levels_is_a_mistake(
    client: TestClient, embedding: AsyncMock, switch: str, merge: str, line: int
) -> None:
    await h.setup_ops(embedding)
    content = f"policy: v1\n{merge}\n"
    assert content.splitlines()[line - 1].startswith("<<:")
    if switch == "on":
        expected = [
            f"Line {line}: `risk_levels` comes in through a merge key (`<<`). "
            f"{RISK_LEVELS_NOT_IN_THIS_VERSION}"
        ]
    else:
        expected = [not_read_mistake("risk_levels")]
    await _assert_refused(_ask(client, content), expected, None)
