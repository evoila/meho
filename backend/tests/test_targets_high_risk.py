# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "high risk" mark of a target (``meho_backplane.targets.high_risk``).

MEHO marks its own secret store, login system and database by itself, with
the source ``meho``. Every other Keycloak target is high risk too, until a
Platform Admin lowers it; a change of its address takes the lowering away.
A target at the address of a marked target gets the mark too, with the
source ``admin``. A target change never sets or clears the mark by a sent
value.

The tests run the register and change routes as the web console does
(at once). The test login address is ``https://keycloak.test/realms/meho``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.targets import high_risk
from meho_backplane.targets.high_risk import (
    is_high_risk,
    meho_own_reason,
    normalise_address,
)
from meho_backplane.targets.schemas import TargetCreate, TargetUpdate

from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _admin_token,
    _build_app,
    _empty_connector_registry,  # noqa: F401
    _insert_target,
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_KEY = make_rsa_keypair("high-risk-kid")
_DATABASE_URL = "postgresql+asyncpg://meho:pw@db.meho.example:5432/meho"


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(_build_app())


def _call(client: TestClient, method: str, path: str, body: Any = None) -> Any:
    headers = {"Authorization": f"Bearer {_admin_token(_KEY)}"}
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_KEY))
        return client.request(method, path, json=body, headers=headers)


def _create(client: TestClient, **body: Any) -> dict[str, Any]:
    response = _call(client, "POST", "/api/v1/targets", body)
    assert response.status_code == 201, response.text
    result: dict[str, Any] = response.json()
    return result


async def _stored(name: str) -> TargetORM:
    async with get_sessionmaker()() as session:
        row = (await session.execute(select(TargetORM).where(TargetORM.name == name))).scalar_one()
    return row


def _keycloak(name: str, host: str) -> dict[str, Any]:
    return {"name": name, "product": "keycloak", "host": host, "extras": {"managed_realm": "apps"}}


async def _insert_lowered(
    name: str, host: str, *, product: str = "keycloak", extras: dict[str, Any] | None = None
) -> TargetORM:
    """A row a Platform Admin lowered: ``high_risk`` no, source ``admin``."""
    return await _insert_target(
        name=name,
        product=product,
        host=host,
        port=8443,
        extras={"managed_realm": "apps", "scheme": "https"} if extras is None else extras,
        high_risk=False,
        high_risk_source="admin",
    )


async def _insert_marked_peer(host: str) -> None:
    await _insert_target(
        name="peer", product="k8s", host=host, high_risk=True, high_risk_source="admin"
    )


def _settings(**overrides: Any) -> SimpleNamespace:
    values = {
        "keycloak_issuer_url": "https://keycloak.test/realms/meho",
        "keycloak_admin_url": "",
        "keycloak_discovery_url": None,
        "database_url": _DATABASE_URL,
    }
    return SimpleNamespace(**{**values, **overrides})


# --- 1. Secret store ------------------------------------------------------------


async def test_a_new_vault_target_is_marked_by_meho_whatever_its_host(client: TestClient) -> None:
    created = _create(client, name="store", product="vault", host="10.9.9.9")

    assert (created["high_risk"], created["high_risk_source"]) == (True, "meho")
    row = await _stored("store")
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


# --- 2. Login system ------------------------------------------------------------


@pytest.mark.parametrize("host", ["keycloak.test", "KEYCLOAK.TEST.", "Keycloak.Test"])
async def test_a_keycloak_target_at_meho_login_host_is_marked(
    client: TestClient, host: str
) -> None:
    _create(client, **_keycloak("login", host))

    row = await _stored("login")
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


async def test_a_keycloak_target_found_by_its_tls_server_name_is_marked(
    client: TestClient,
) -> None:
    _create(client, **_keycloak("login", "10.1.1.1"), tls_server_name="keycloak.test")

    assert (await _stored("login")).high_risk is True


async def test_a_keycloak_target_at_another_host_is_high_risk_without_a_stored_mark(
    client: TestClient,
) -> None:
    created = _create(client, **_keycloak("other", "other-keycloak.test"))

    assert (created["high_risk"], created["high_risk_source"]) == (True, "meho")
    described = _call(client, "GET", "/api/v1/targets/other").json()
    assert (described["high_risk"], described["high_risk_source"]) == (True, "meho")
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (False, None)
    assert is_high_risk(row) is True


async def test_a_lowered_keycloak_target_is_not_high_risk(client: TestClient) -> None:
    await _insert_lowered("other", "other-keycloak.test")

    described = _call(client, "GET", "/api/v1/targets/other").json()

    assert (described["high_risk"], described["high_risk_source"]) == (False, None)
    assert is_high_risk(await _stored("other")) is False


async def test_a_lowered_keycloak_target_at_meho_login_address_is_high_risk(
    client: TestClient,
) -> None:
    await _insert_lowered("login", "KeyCloak.Test.")

    described = _call(client, "GET", "/api/v1/targets/login").json()

    assert (described["high_risk"], described["high_risk_source"]) == (True, "meho")
    assert is_high_risk(await _stored("login")) is True


@pytest.mark.parametrize(
    "change",
    [
        {"product": "Keycloak"},
        {"host": "moved-keycloak.test"},
        {"port": 9443},
        {"fqdn": "moved-keycloak.test"},
        {"tls_server_name": "moved-keycloak.test"},
        {"extras_changes": {"scheme": "http"}},
    ],
)
async def test_an_address_change_takes_the_lowering_away(
    client: TestClient, change: dict[str, Any]
) -> None:
    await _insert_lowered("other", "other-keycloak.test")

    response = _call(client, "PATCH", "/api/v1/targets/other", change)

    assert response.status_code == 200, response.text
    assert (response.json()["high_risk"], response.json()["high_risk_source"]) == (True, "meho")
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (False, None)


@pytest.mark.parametrize(
    "change",
    [
        {"notes": "checked by the team"},
        {"host": "other-keycloak.test", "port": 8443},
        {"extras_changes": {"scheme": "https", "note": "kept"}},
    ],
)
async def test_a_change_of_other_fields_keeps_the_lowering(
    client: TestClient, change: dict[str, Any]
) -> None:
    await _insert_lowered("other", "other-keycloak.test")

    response = _call(client, "PATCH", "/api/v1/targets/other", change)

    assert response.status_code == 200, response.text
    assert response.json()["high_risk"] is False
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (False, "admin")


async def test_a_notes_edit_keeps_the_lowering_next_to_a_marked_peer(client: TestClient) -> None:
    await _insert_lowered("other", "other-keycloak.test")
    await _insert_marked_peer("other-keycloak.test")

    response = _call(client, "PATCH", "/api/v1/targets/other", {"notes": "checked"})

    assert response.status_code == 200, response.text
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (False, "admin")
    described = _call(client, "GET", "/api/v1/targets/other").json()
    assert (described["high_risk"], described["high_risk_source"]) == (False, None)


async def test_a_lowered_keycloak_target_moved_to_a_marked_peer_gets_the_mark(
    client: TestClient,
) -> None:
    await _insert_lowered("other", "other-keycloak.test")
    await _insert_marked_peer("10.2.2.2")

    response = _call(client, "PATCH", "/api/v1/targets/other", {"host": "10.2.2.2"})

    assert response.status_code == 200, response.text
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (True, "admin")


async def test_a_notes_edit_of_a_lowered_target_at_meho_login_address_marks_it(
    client: TestClient,
) -> None:
    await _insert_lowered("login", "keycloak.test")

    response = _call(client, "PATCH", "/api/v1/targets/login", {"notes": "checked"})

    assert response.status_code == 200, response.text
    assert (response.json()["high_risk"], response.json()["high_risk_source"]) == (True, "meho")
    row = await _stored("login")
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        ({"managed_realm": "apps"}, {"managed_realm": "apps", "scheme": None}),
        ({"managed_realm": "apps", "scheme": "https"}, {"managed_realm": "apps"}),
        ({"managed_realm": "apps", "scheme": None}, {"managed_realm": "apps"}),
        ({"managed_realm": "apps", "scheme": 1}, {"managed_realm": "apps", "scheme": True}),
    ],
)
async def test_every_change_of_the_scheme_takes_the_lowering_away(
    client: TestClient, stored: dict[str, Any], sent: dict[str, Any]
) -> None:
    await _insert_lowered("other", "other-keycloak.test", extras=stored)

    response = _call(client, "PATCH", "/api/v1/targets/other", {"extras": sent})

    assert response.status_code == 200, response.text
    assert (response.json()["high_risk"], response.json()["high_risk_source"]) == (True, "meho")
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (False, None)


@pytest.mark.parametrize(
    "extras",
    [
        {"managed_realm": "apps", "scheme": "https"},
        {"managed_realm": "apps", "scheme": None},
        {"managed_realm": "apps"},
    ],
)
async def test_sending_the_same_scheme_keeps_the_lowering(
    client: TestClient, extras: dict[str, Any]
) -> None:
    await _insert_lowered("other", "other-keycloak.test", extras=extras)

    response = _call(client, "PATCH", "/api/v1/targets/other", {"extras": dict(extras)})

    assert response.status_code == 200, response.text
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (False, "admin")


@pytest.mark.parametrize("change", [{"port": 9443}, {"host": "moved.test"}])
async def test_an_address_change_keeps_the_stored_pair_of_another_product(
    client: TestClient, change: dict[str, Any]
) -> None:
    await _insert_lowered("web", "web.test", product="linux", extras={})

    response = _call(client, "PATCH", "/api/v1/targets/web", change)

    assert response.status_code == 200, response.text
    row = await _stored("web")
    assert (row.high_risk, row.high_risk_source) == (False, "admin")


@pytest.mark.parametrize(("before", "after"), [("keycloak", "linux"), ("linux", "keycloak")])
async def test_a_product_change_to_or_from_keycloak_takes_the_lowering_away(
    client: TestClient, before: str, after: str
) -> None:
    await _insert_lowered("other", "other-keycloak.test", product=before)

    response = _call(client, "PATCH", "/api/v1/targets/other", {"product": after})

    assert response.status_code == 200, response.text
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (False, None)


@pytest.mark.parametrize("product", ["linux", "k8s", "postgres", "keycloak-proxy"])
async def test_targets_of_other_products_are_not_high_risk_by_default(
    client: TestClient, product: str
) -> None:
    created = _create(client, name="web", product=product, host="web.test")

    assert (created["high_risk"], created["high_risk_source"]) == (False, None)
    response = _call(client, "PATCH", "/api/v1/targets/web", {"host": "moved.test"})
    assert (response.json()["high_risk"], response.json()["high_risk_source"]) == (False, None)


# --- 3. Database ----------------------------------------------------------------


async def test_a_postgres_target_at_meho_database_host_is_marked(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(high_risk, "read_settings", _settings)

    _create(client, name="db", product="postgres", host="db.meho.example", port=5432)
    _create(client, name="other-db", product="postgres", host="db.other.example")

    assert (await _stored("db")).high_risk_source == "meho"
    assert (await _stored("other-db")).high_risk is False


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+asyncpg://meho:pw@db1.example:5432,db.meho.example:5432/meho",
        "postgresql+asyncpg://meho:pw@/meho?host=db1.example:5432&host=db.meho.example:5432",
        "postgresql+psycopg://meho:pw@/meho?host=db1.example,DB.meho.example&port=5432,5432",
        "postgresql+psycopg://meho:pw@/meho?host=%2Fvar%2Frun&hostaddr=db.meho.example",
        "postgresql+asyncpg://meho:p#w@/meho?host=db1.example:5432&host=db.meho.example:5432",
    ],
)
def test_every_host_of_the_database_address_is_meho_database(database_url: str) -> None:
    settings: Any = _settings(database_url=database_url)

    def target(host: str) -> SimpleNamespace:
        return SimpleNamespace(product="postgres", host=host, fqdn=None, tls_server_name=None)

    assert meho_own_reason(target("db.meho.example"), settings) == "database"
    assert meho_own_reason(target("db.other.example"), settings) is None
    assert meho_own_reason(target("/var/run"), settings) is None


def test_meho_own_reason_for_each_component() -> None:
    settings: Any = _settings(keycloak_admin_url="https://kc-admin.test/admin/realms/meho")

    def target(product: str, host: str) -> SimpleNamespace:
        return SimpleNamespace(product=product, host=host, fqdn=None, tls_server_name=None)

    assert meho_own_reason(target("vault", "anywhere"), settings) == "secret_store"
    assert meho_own_reason(target("keycloak", "kc-admin.test"), settings) == "login_system"
    assert meho_own_reason(target("postgres", "DB.meho.example."), settings) == "database"
    assert meho_own_reason(target("postgres", "keycloak.test"), settings) is None
    assert meho_own_reason(target("linux", "db.meho.example"), settings) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Host.Example.", "host.example"),
        ("host.example:8443", "host.example"),
        ("[2001:db8::1]:5432", "2001:db8::1"),
        ("2001:db8::1", "2001:db8::1"),
        ("https://kc.example:8443/realms/x", "kc.example"),
        ("", None),
        (None, None),
    ],
)
def test_addresses_compare_in_lower_case_without_dot_or_port(
    value: str | None, expected: str | None
) -> None:
    assert normalise_address(value) == expected


# --- 4. A meho mark stays -------------------------------------------------------


async def test_changing_the_host_of_a_meho_marked_target_keeps_the_mark(
    client: TestClient,
) -> None:
    _create(client, **_keycloak("login", "keycloak.test"))

    response = _call(client, "PATCH", "/api/v1/targets/login", {"host": "moved.test"})

    assert response.status_code == 200, response.text
    assert (response.json()["high_risk"], response.json()["high_risk_source"]) == (True, "meho")
    row = await _stored("login")
    assert (row.host, row.high_risk, row.high_risk_source) == ("moved.test", True, "meho")


async def test_a_row_from_before_the_mark_keeps_meho_mark_when_its_host_changes(
    client: TestClient,
) -> None:
    await _insert_target(
        name="old-login", product="keycloak", host="keycloak.test", extras={"managed_realm": "apps"}
    )

    response = _call(client, "PATCH", "/api/v1/targets/old-login", {"host": "moved.test"})

    assert response.status_code == 200, response.text
    row = await _stored("old-login")
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


# --- 5. Same address as a marked target -----------------------------------------


async def test_a_target_at_the_host_of_an_admin_marked_target_gets_the_mark(
    client: TestClient,
) -> None:
    await _insert_target(
        name="cluster", product="k8s", host="10.2.2.2", high_risk=True, high_risk_source="admin"
    )

    _create(client, name="same-host", product="linux", host="10.2.2.2")
    _create(client, name="same-fqdn", product="linux", host="10.3.3.3", fqdn="10.2.2.2")
    _create(client, name="elsewhere", product="linux", host="10.4.4.4")

    assert (await _stored("same-host")).high_risk_source == "admin"
    assert (await _stored("same-fqdn")).high_risk_source == "admin"
    assert (await _stored("elsewhere")).high_risk is False


async def test_a_changed_target_moved_to_a_marked_host_gets_the_mark(client: TestClient) -> None:
    await _insert_target(
        name="cluster", product="k8s", host="10.2.2.2", high_risk=True, high_risk_source="admin"
    )
    _create(client, name="mover", product="linux", host="10.4.4.4")

    response = _call(client, "PATCH", "/api/v1/targets/mover", {"host": "10.2.2.2"})

    assert response.status_code == 200, response.text
    assert (await _stored("mover")).high_risk_source == "admin"


@pytest.mark.parametrize("product", ["keycloak", " KeyCloak ", "keycloak\t", "\nkeycloak"])
async def test_a_target_at_the_host_of_an_unmarked_meho_component_gets_the_mark(
    client: TestClient, product: str
) -> None:
    await _insert_target(
        name="old-login", product=product, host="keycloak.test", extras={"managed_realm": "apps"}
    )

    _create(client, name="login-host", product="linux", host="keycloak.test")
    _create(client, name="elsewhere", product="linux", host="10.4.4.4")

    row = await _stored("login-host")
    assert (row.high_risk, row.high_risk_source) == (True, "admin")
    assert (await _stored("elsewhere")).high_risk is False


async def test_a_marked_target_of_another_tenant_gives_no_mark(client: TestClient) -> None:
    await _insert_target(
        name="cluster",
        tenant_id=uuid.uuid4(),
        product="k8s",
        host="10.2.2.2",
        high_risk=True,
        high_risk_source="admin",
    )

    _create(client, name="same-host", product="linux", host="10.2.2.2")

    assert (await _stored("same-host")).high_risk is False


# --- 6. A target change never sets or clears the mark ---------------------------


async def test_patch_with_the_mark_is_refused(client: TestClient) -> None:
    await _insert_target(name="web", product="linux", host="10.2.2.2")

    for body in (
        {"high_risk": False},
        {"high_risk_source": "admin"},
        {"extras_changes": {"high_risk": None}},
        {"extras": {"high_risk_source": "admin"}},
    ):
        response = _call(client, "PATCH", "/api/v1/targets/web", body)
        assert response.status_code == 422, (body, response.text)


def test_create_with_the_mark_is_refused(client: TestClient) -> None:
    for body in (
        {"name": "web", "product": "linux", "host": "10.2.2.2", "high_risk": True},
        {"name": "web", "product": "linux", "host": "10.2.2.2", "extras": {"high_risk": True}},
    ):
        response = _call(client, "POST", "/api/v1/targets", body)
        assert response.status_code == 422, (body, response.text)


def test_the_models_of_the_target_operations_refuse_the_mark_keys() -> None:
    with pytest.raises(ValidationError, match="high_risk"):
        TargetUpdate(extras_changes={"high_risk": False})
    with pytest.raises(ValidationError, match="high_risk_source"):
        TargetCreate(name="web", product="linux", host="10.2.2.2", extras={"high_risk_source": 1})


# --- 7. Settings that cannot be read --------------------------------------------


def test_with_unreadable_settings_every_keycloak_target_is_high_risk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(high_risk, "read_settings", lambda: None)
    target = SimpleNamespace(
        product="keycloak", host="far-away.test", fqdn=None, tls_server_name=None, high_risk=False
    )

    assert meho_own_reason(target, None) == "login_system"
    assert is_high_risk(target) is True


async def test_with_unreadable_settings_every_postgres_target_is_high_risk(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(high_risk, "read_settings", lambda: None)
    target = SimpleNamespace(
        product="postgres", host="far-away.test", fqdn=None, tls_server_name=None, high_risk=False
    )

    assert meho_own_reason(target, None) == "database"
    assert is_high_risk(target) is True
    created = _create(client, name="db", product="postgres", host="far-away.test")
    assert created["high_risk"] is True
    assert (await _stored("db")).high_risk is False


async def test_a_fail_closed_answer_is_not_stored(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(high_risk, "read_settings", lambda: None)

    created = _create(client, **_keycloak("other", "other-keycloak.test"))

    assert created["high_risk"] is True
    assert (await _stored("other")).high_risk is False


def test_is_high_risk_reads_the_stored_mark() -> None:
    target = SimpleNamespace(
        product="linux", host="web.test", fqdn=None, tls_server_name=None, high_risk=True
    )

    assert is_high_risk(target) is True
    assert is_high_risk(SimpleNamespace(**{**vars(target), "high_risk": False})) is False


# --- 8. Read surfaces -----------------------------------------------------------


async def test_describe_and_list_show_the_mark(client: TestClient) -> None:
    _create(client, name="store", product="vault", host="10.9.9.9")
    _create(client, name="web", product="linux", host="10.2.2.2")

    described = _call(client, "GET", "/api/v1/targets/store").json()
    listed = {t["name"]: t for t in _call(client, "GET", "/api/v1/targets").json()["items"]}

    assert (described["high_risk"], described["high_risk_source"]) == (True, "meho")
    assert (listed["store"]["high_risk"], listed["store"]["high_risk_source"]) == (True, "meho")
    assert (listed["web"]["high_risk"], listed["web"]["high_risk_source"]) == (False, None)
