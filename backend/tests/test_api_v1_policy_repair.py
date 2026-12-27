# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An import repairs a stored policy that MEHO cannot read, whatever its JSON shape.

* A Platform Admin repairs the install and an Admin repairs the tenant:
  preview, import, approve, stored.
* The plan names what MEHO cannot read, says that it cannot tell everything
  the file loosens, and is never "No change.".
* An import planned against one damaged value does not run after it changed.
* No answer, log line or database table holds a stored damaged value.
* Nobody else gets in, and a tenant plans nothing while the install is damaged.

The calls go through the real REST routes and the real approve click in the
web console. Fixture values are made up.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from meho_backplane.policy.classification import Scope
from meho_backplane.policy.document import canonical_sha256
from meho_backplane.policy.service import INSTALL_POLICY_UNREADABLE, POLICY_CHANGED

from . import _install_limits_helpers as h
from ._install_limits_helpers import (
    client_fixture,  # noqa: F401
    embedding_fixture,  # noqa: F401
    switch_on_fixture,  # noqa: F401
)
from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._policy_repair_helpers import (
    PARTS,
    REPAIR,
    REPAIRED,
    SECRET,
    SHAPES,
    store,
    stored,
    tables_with_the_secret,
)
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("switch_on")]

_SCOPES = ("install", "tenant")
_OTHER_TENANT = uuid.UUID("99999999-9999-4999-8999-999999999999")
#: Each damaged value by scope. An empty mapping is no policy only for the install.
_DAMAGED = [
    pytest.param(scope, value, id=f"{scope}-{name}")
    for scope in _SCOPES
    for name, value in (SHAPES | ({"empty map": {}} if scope == "install" else {})).items()
]


@pytest.fixture(name="key")
def _key_fixture() -> Iterator[Any]:
    key = make_rsa_keypair("kid-policy-repair")
    with respx.mock as mock:
        mock_discovery_and_jwks(mock, public_jwks(key))
        yield key


def _row(scope: str) -> uuid.UUID | None:
    return None if scope == "install" else h.TENANT


def _token(key: Any, scope: str, **more: Any) -> str:
    """A Platform Admin for the install, an Admin with no more rights for the tenant."""
    return h.token(key, **{"platform_admin": scope == "install", **more})


async def _approve(client: TestClient, key: Any, scope: str, asked: Any) -> Any:
    assert asked.status_code == 202, asked.text
    return await h.console_approve(
        client,
        key,
        uuid.UUID(asked.json()["approval_request_id"]),
        sub="admin-b",
        platform_admin=scope == "install",
    )


def _kinds(plan: dict[str, Any]) -> list[str]:
    return [item["kind"] for item in plan["diff"].get("loosening", [])]


@pytest.mark.parametrize(("scope", "damaged"), _DAMAGED)
async def test_an_import_repairs_a_value_that_is_no_policy(
    client: TestClient,
    embedding: AsyncMock,
    key: Any,
    caplog: pytest.LogCaptureFixture,
    scope: Scope,
    damaged: Any,
) -> None:
    await h.setup_ops(embedding)
    await store(_row(scope), damaged)
    caplog.set_level(logging.DEBUG)
    token = _token(key, scope)
    with capture_logs() as logs:
        checked = h.post(client, "validate", token, REPAIR, scope=scope)
        preview = h.post(client, "import", token, REPAIR, scope=scope, preview="true")
        assert await stored(_row(scope)) == damaged
        asked = h.post(client, "import", token, REPAIR, scope=scope)
        clicked = await _approve(client, key, scope, asked)
    assert checked.json()["ok"] is True, checked.text
    plan = preview.json()
    assert (plan["ok"], plan["no_change"]) == (True, False), plan
    assert plan["based_on"] == canonical_sha256(damaged, scope=scope)
    (warning,) = plan["warnings"]
    assert "is not valid: MEHO cannot read it. The import replaces it." in warning
    # The list never looks empty: MEHO cannot tell what the damaged value held.
    assert _kinds(plan)[0] == "stored_rules_not_readable", plan["diff"]
    assert ("tenants_not_listed" in _kinds(plan)) is (scope == "install")
    assert clicked.status_code == 200, clicked.text
    assert await stored(_row(scope)) == REPAIRED
    texts = (checked.text, preview.text, asked.text, clicked.text, repr(logs), caplog.text)
    assert SECRET not in "".join(texts)
    assert await tables_with_the_secret() == set()


@pytest.mark.parametrize("scope", _SCOPES)
@pytest.mark.parametrize("name", PARTS)
async def test_an_import_repairs_a_policy_with_a_part_that_cannot_be_read(
    client: TestClient,
    embedding: AsyncMock,
    key: Any,
    caplog: pytest.LogCaptureFixture,
    scope: str,
    name: str,
) -> None:
    """The plan names the place, keeps the parts it reads in the diff, and shows no value."""
    await h.setup_ops(embedding)
    part, place = PARTS[name]
    damaged = {"description": "Before", **part}
    await store(_row(scope), damaged)
    caplog.set_level(logging.DEBUG)
    # Only a Platform Admin approves while the approvals part cannot be read.
    approver = "install" if "approvals" in part else scope
    token = _token(key, scope)
    with capture_logs() as logs:
        preview = h.post(client, "import", token, REPAIR, scope=scope, preview="true")
        asked = h.post(client, "import", token, REPAIR, scope=scope)
        clicked = await _approve(client, key, approver, asked)
    plan = preview.json()
    assert (plan["ok"], plan["no_change"]) == (True, False), plan
    (warning,) = plan["warnings"]
    assert f"MEHO cannot read {place}. The import replaces it." in warning
    readable = "description" not in part
    assert bool(plan["diff"]["description"]["changed"]) is readable
    hides_rules = name == "unknown part" or bool({"limits", "agents"} & part.keys())
    assert ("stored_rules_not_readable" in _kinds(plan)) is hides_rules
    assert ("policy_readable_again" in _kinds(plan)) is ("approvals" in part)
    assert clicked.status_code == 200, clicked.text
    assert await stored(_row(scope)) == REPAIRED
    texts = (preview.text, asked.text, clicked.text, repr(logs), caplog.text)
    assert SECRET not in "".join(texts)
    assert await tables_with_the_secret() == set()


@pytest.mark.parametrize("scope", _SCOPES)
async def test_a_file_that_means_nothing_repairs_too(
    client: TestClient, embedding: AsyncMock, key: Any, scope: str
) -> None:
    """The empty file has the hash of an empty policy; it still replaces the damaged value."""
    await h.setup_ops(embedding)
    await store(_row(scope), None)
    asked = h.post(client, "import", _token(key, scope), "policy: v1\n", scope=scope)
    clicked = await _approve(client, key, scope, asked)
    assert clicked.status_code == 200, clicked.text
    assert await stored(_row(scope)) == {"classifications": []}


@pytest.mark.parametrize("now", [None, False, 0, [], [SECRET, SECRET], {"description": "other"}])
@pytest.mark.parametrize("scope", _SCOPES)
async def test_an_import_does_not_run_after_the_damaged_value_changed(
    client: TestClient, embedding: AsyncMock, key: Any, scope: str, now: Any
) -> None:
    await h.setup_ops(embedding)
    await store(_row(scope), [SECRET])
    asked = h.post(client, "import", _token(key, scope), REPAIR, scope=scope)
    await store(_row(scope), now)
    clicked = await _approve(client, key, scope, asked)
    assert POLICY_CHANGED in clicked.text
    assert SECRET not in clicked.text
    assert await stored(_row(scope)) == now


@pytest.mark.parametrize(
    ("scope", "before", "now"),
    [
        ("install", {}, {"limits": []}),
        ("install", {}, {"agents": []}),
        ("install", {"agents": []}, {"agents": None}),
        ("tenant", {"limits": {}}, {"limits": None}),
        ("tenant", {"limits": None}, {}),
        ("tenant", {"limits": []}, {"agents": {}}),
        ("tenant", {"approvals": {"levels": []}}, {"approvals": {"operations": {}}}),
        *(
            (scope, {"description": "Before"}, {"description": "Before", "classifications": None})
            for scope in _SCOPES
        ),
    ],
)
async def test_an_import_does_not_run_after_only_an_empty_value_changed(
    client: TestClient, embedding: AsyncMock, key: Any, scope: str, before: Any, now: Any
) -> None:
    await h.setup_ops(embedding)
    await store(_row(scope), before)
    asked = h.post(client, "import", _token(key, scope), REPAIR, scope=scope)
    await store(_row(scope), now)
    # Only a Platform Admin approves while the approvals part cannot be read.
    clicked = await _approve(client, key, "install" if "approvals" in now else scope, asked)
    assert POLICY_CHANGED in clicked.text
    assert await stored(_row(scope)) == now


@pytest.mark.parametrize(
    "now", [{"agents": {}}, {"limits": {}}], ids=["wrong type", "part of the install"]
)
async def test_an_import_planned_without_a_policy_does_not_run_after_a_damaged_one_came(
    client: TestClient, embedding: AsyncMock, key: Any, now: Any
) -> None:
    await h.setup_ops(embedding)
    asked = h.post(client, "import", _token(key, "tenant"), REPAIR)
    await store(h.TENANT, now)
    clicked = await _approve(client, key, "tenant", asked)
    assert POLICY_CHANGED in clicked.text
    assert await stored(h.TENANT) == now


@pytest.mark.parametrize(
    ("scope", "damaged"),
    [("tenant", {"limits": {}}), ("tenant", {"limits": None}), ("install", {"agents": []})],
)
async def test_an_empty_part_of_the_other_scope_is_repaired(
    client: TestClient, embedding: AsyncMock, key: Any, scope: Scope, damaged: Any
) -> None:
    """The part has no meaning, but it may not be there: an empty file still replaces it."""
    await h.setup_ops(embedding)
    await store(_row(scope), damaged)
    token = _token(key, scope)
    preview = h.post(client, "import", token, "policy: v1\n", scope=scope, preview="true")
    plan = preview.json()
    assert (plan["ok"], plan["no_change"]) == (True, False), plan
    assert plan["based_on"] == canonical_sha256(damaged, scope=scope) != canonical_sha256({})
    (warning,) = plan["warnings"]
    assert f"MEHO cannot read `{next(iter(damaged))}`. The import replaces it." in warning
    asked = h.post(client, "import", token, "policy: v1\n", scope=scope)
    clicked = await _approve(client, key, scope, asked)
    assert clicked.status_code == 200, clicked.text
    assert await stored(_row(scope)) == {"classifications": []}


async def test_the_repair_of_one_tenant_stays_in_that_tenant(
    client: TestClient, embedding: AsyncMock, key: Any
) -> None:
    """An Admin of another tenant plans only the own policy, and cannot approve this repair."""
    await h.setup_ops(embedding)
    await store(h.TENANT, SECRET)
    await store(_OTHER_TENANT, [SECRET])
    other = _token(key, "tenant", sub="admin-other", tenant_id=str(_OTHER_TENANT))
    asked = h.post(client, "import", _token(key, "tenant"), REPAIR)
    assert asked.status_code == 202, asked.text
    request_id = asked.json()["approval_request_id"]

    # The preview of the other Admin is the plan of the other tenant.
    preview = h.post(client, "import", other, REPAIR, preview="true")
    assert preview.json()["based_on"] == canonical_sha256([SECRET])
    assert str(h.TENANT) not in preview.text

    # The other Admin does not see the request, and a click changes nothing.
    listed = client.get("/api/v1/approvals", headers={"Authorization": f"Bearer {other}"})
    assert listed.status_code == 200, listed.text
    assert request_id not in listed.text
    refused = await h.console_approve(
        client,
        key,
        uuid.UUID(request_id),
        sub="admin-other",
        platform_admin=False,
        tenant_id=_OTHER_TENANT,
    )
    assert refused.status_code == 404, refused.text
    assert [str(row.id) for row in await h.pending_requests()] == [request_id]
    assert await stored(h.TENANT) == SECRET

    clicked = await _approve(client, key, "tenant", asked)
    assert clicked.status_code == 200, clicked.text
    assert await stored(h.TENANT) == REPAIRED
    assert await stored(_OTHER_TENANT) == [SECRET]


@pytest.mark.parametrize("damaged", [None, SECRET, {}], ids=["null", "text", "empty map"])
async def test_a_waiting_tenant_import_does_not_run_after_the_install_broke(
    client: TestClient, embedding: AsyncMock, key: Any, damaged: Any
) -> None:
    await h.setup_ops(embedding)
    await store(h.TENANT, SECRET)
    token = _token(key, "tenant")
    asked = h.post(client, "import", token, REPAIR)
    await store(None, damaged)
    listed = client.get("/api/v1/approvals", headers={"Authorization": f"Bearer {token}"})
    assert listed.status_code == 200, listed.text
    clicked = await _approve(client, key, "tenant", asked)
    assert clicked.status_code == 200, clicked.text
    assert SECRET not in listed.text + clicked.text
    assert await stored(h.TENANT) == SECRET


@pytest.mark.parametrize("damaged", [*SHAPES.values(), {}], ids=[*SHAPES, "empty map"])
async def test_a_tenant_plans_nothing_while_the_install_is_damaged(
    client: TestClient, key: Any, damaged: Any
) -> None:
    await store(None, damaged)
    await store(h.TENANT, damaged)
    token = _token(key, "tenant")
    preview = h.post(client, "import", token, REPAIR, preview="true")
    asked = h.post(client, "import", token, REPAIR)
    assert preview.json()["mistakes"] == [INSTALL_POLICY_UNREADABLE]
    assert preview.json()["diff"] is None
    assert asked.status_code == 422, asked.text
    assert SECRET not in preview.text + asked.text
    assert await h.requests() == []


@pytest.mark.parametrize("damaged", SHAPES.values(), ids=list(SHAPES))
@pytest.mark.parametrize(
    ("scope", "claims"),
    [
        ("install", {"platform_admin": False}),
        ("install", {"platform_admin": False, "tenant_role": "operator"}),
        ("install", {"principal_kind": "service"}),
        ("tenant", {"tenant_role": "operator"}),
        ("tenant", {"tenant_role": "read_only"}),
        ("tenant", {"principal_kind": "service"}),
    ],
    ids=["admin", "operator", "service", "tenant-operator", "tenant-reader", "tenant-service"],
)
async def test_nobody_else_may_repair(
    client: TestClient, key: Any, scope: str, claims: dict[str, Any], damaged: Any
) -> None:
    await store(_row(scope), damaged)
    token = _token(key, scope, **claims)
    for more in ({"preview": "true"}, {}):
        answer = h.post(client, "import", token, REPAIR, scope=scope, **more)
        assert answer.status_code == 403, answer.text
        assert SECRET not in answer.text
    assert await stored(_row(scope)) == damaged
    assert await h.requests() == []


async def test_only_a_platform_admin_approves_the_repair_of_the_install(
    client: TestClient, embedding: AsyncMock, key: Any
) -> None:
    await h.setup_ops(embedding)
    await store(None, SECRET)
    asked = h.post(client, "import", _token(key, "install"), REPAIR, scope="install")
    clicked = await _approve(client, key, "tenant", asked)
    assert "Only a platform admin may approve it" in clicked.text
    assert await stored(None) == SECRET
    assert len(await h.pending_requests()) == 1
