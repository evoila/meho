# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Host, directory and database connectors declare what a target needs.

Covers the folders ``rke2``, ``bind9``, ``pfsense``, ``freeipa``, ``msad``,
``winsrv``, ``windows_dns``, ``wsfc``, ``hyperv``, ``mongodb``, ``mssql`` and
``postgres`` (the Linux SSH connector has its own test):

* every registered connector class in these folders declares its login ways,
  so a new class with no declaration fails here, also one in another module;
* the test read of BIND and pfSense fails the call when its command fails;
* the two SSH ways, the several-lines key field and the key-only pfSense way;
* the start check accepts all declarations against the real operation rows,
  and ``GET /api/v1/connectors/target-form`` answers for every product.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from meho_backplane.api.v1.connectors_target_form import router
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors import Connector
from meho_backplane.connectors.adapters.ssh import SshConnector
from meho_backplane.connectors.bind9 import BIND9_OPS
from meho_backplane.connectors.bind9.connector import Bind9Connector
from meho_backplane.connectors.pfsense import PFSENSE_OPS
from meho_backplane.connectors.pfsense.connector import PfSenseConnector
from meho_backplane.connectors.registry import _eager_import_connectors
from meho_backplane.connectors.rke2.connector import Rke2SshConnector
from meho_backplane.connectors.winsrv.connector import WinsrvConnector
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.operations import typed_register
from meho_backplane.operations.connector_declaration_check import registered_connector_classes
from meho_backplane.settings import get_settings

_FOLDERS = (
    "rke2",
    "bind9",
    "pfsense",
    "freeipa",
    "msad",
    "winsrv",
    "windows_dns",
    "wsfc",
    "hyperv",
    "mongodb",
    "mssql",
    "postgres",
)

#: folder -> (default port, test read, way keys). The ports and the test reads
#: are what the code dials and what the code registers today.
_EXPECTED: dict[str, tuple[int, str | None, tuple[str, ...]]] = {
    "rke2": (22, "rke2.node.service.status", ("key", "password")),
    "bind9": (22, None, ("key", "password")),
    "pfsense": (22, "pfsense.user.list", ("key",)),
    "freeipa": (443, "freeipa.about", ("password",)),
    "msad": (22, "msad.domain.info", ("key", "password")),
    "winsrv": (22, "winsrv.system.os-info", ("key", "password")),
    "windows_dns": (22, "windns.zone.list", ("key", "password")),
    "wsfc": (22, "wsfc.cluster.get", ("key", "password")),
    "hyperv": (22, "hyperv.host.info", ("key", "password")),
    "mongodb": (27017, "mongodb.databases", ("password",)),
    "mssql": (1433, "mssql.instance.version", ("password",)),
    "postgres": (5432, "postgres.databases", ("password",)),
}


def _registered_classes() -> list[tuple[str, type[Connector]]]:
    """Every registered class whose module is in one of the folders, in any module."""
    _eager_import_connectors()
    found = []
    for cls in registered_connector_classes():
        for folder in _FOLDERS:
            if f"{cls.__module__}.".startswith(f"meho_backplane.connectors.{folder}."):
                found.append((folder, cls))
    return found


_ALL = _registered_classes()


def test_every_folder_has_a_connector_class() -> None:
    assert sorted({folder for folder, _ in _ALL}) == sorted(_FOLDERS)


@pytest.mark.parametrize(("folder", "cls"), _ALL, ids=[c.__name__ for _, c in _ALL])
def test_every_class_declares_its_target_form(folder: str, cls: type[Connector]) -> None:
    port, test_read, way_keys = _EXPECTED[folder]
    assert cls.credential_ways is not None, f"{cls.__name__} has no credential_ways"
    if folder == "postgres":
        (field,) = cls.target_fields
        assert field.key == "allow_superuser_query"
        assert field.kind == "boolean"
        assert field.required is False
        assert field.default is False
    elif folder == "freeipa":
        (field,) = cls.target_fields
        assert field.key == "scheme"
        assert field.kind == "choice"
        assert field.choices == ("https", "http")
        assert field.required is False
        assert field.default == "https"
    else:
        assert cls.target_fields == ()
    assert cls.default_port == port
    assert cls.test_operation == test_read
    assert tuple(way.key for way in cls.credential_ways) == way_keys
    for way in cls.credential_ways:
        assert way.fields, f"{cls.__name__} way {way.key} has no fields"


@pytest.mark.parametrize("cls", [Rke2SshConnector, Bind9Connector], ids=["rke2", "bind9"])
def test_two_ssh_ways_with_a_multiline_key(cls: type[SshConnector]) -> None:
    assert cls.credential_ways is not None
    ways = {way.key: way for way in cls.credential_ways}
    assert set(ways) == {"key", "password"}
    key_fields = {f.name: f for f in ways["key"].fields}
    assert key_fields["ssh_private_key"].multiline is True
    assert key_fields["ssh_private_key"].required is True
    assert key_fields["known_hosts"].multiline is True
    assert key_fields["username"].required is False
    password_fields = {f.name: f for f in ways["password"].fields}
    assert list(password_fields) == ["username", "password", "known_hosts", "sudo_password"]
    # The sudo password is read by the write operations of these two classes,
    # in both ways.
    for fields in (key_fields, password_fields):
        assert fields["sudo_password"].required is False
        assert fields["sudo_password"].hidden is True


def test_a_windows_password_way_has_no_sudo_password() -> None:
    assert WinsrvConnector.credential_ways is not None
    ways = {way.key: way for way in WinsrvConnector.credential_ways}
    assert [f.name for f in ways["password"].fields] == ["username", "password", "known_hosts"]
    assert "sudo_password" not in {f.name for f in ways["key"].fields}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cls", "ops"),
    [(Bind9Connector, BIND9_OPS), (PfSenseConnector, PFSENSE_OPS)],
    ids=["bind9", "pfsense"],
)
async def test_the_test_read_fails_the_call_when_its_command_fails(
    cls: type[SshConnector], ops: tuple[Any, ...]
) -> None:
    """A login that cannot run the command must not look like a working server."""
    if cls.test_operation is None:
        return
    (op,) = [op for op in ops if op.op_id == cls.test_operation]
    assert op.safety_level == "safe"
    assert not op.parameter_schema.get("required")
    target = SimpleNamespace(name="t", host="h", port=22, extras={})
    failed_answers = (
        SimpleNamespace(exit_status=1, stdout="", stderr="Permission denied"),
        SimpleNamespace(exit_status=1, stdout="<pfsense/>", stderr="Permission denied"),
    )
    for failed in failed_answers:
        connector = cls()
        run = AsyncMock(return_value=failed)
        # Any raise ends the call as failed; a returned answer would count as a success.
        with patch.object(connector, "_run_command", run), pytest.raises(Exception):  # noqa: B017
            await getattr(connector, op.handler_attr)(target, {})
        run.assert_awaited()


def test_bind9_has_no_test_read() -> None:
    # bind9.about and bind9.zone.list answer a failed command as a normal result.
    assert Bind9Connector.test_operation is None


def test_pfsense_has_a_key_way_only() -> None:
    assert PfSenseConnector.credential_ways is not None
    (way,) = PfSenseConnector.credential_ways
    by_name = {f.name: f for f in way.fields}
    assert set(by_name) == {"username", "ssh_private_key", "known_hosts"}
    assert by_name["ssh_private_key"].multiline is True


def test_the_shared_ssh_class_declares_nothing() -> None:
    assert SshConnector.credential_ways is None
    assert SshConnector.test_operation is None


# ---------------------------------------------------------------------------
# The start check and the route, on the real operation rows
# ---------------------------------------------------------------------------


@pytest.fixture
def _real_start_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setattr("meho_backplane.operations.typed_register.AMORTIZE_REGISTRARS", False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


@pytest.mark.asyncio
async def test_the_start_check_and_the_route_accept_every_declaration(
    _real_start_env: None,
) -> None:
    async with typed_register.operation_catalog_write(embedding_service=_embedding_service()):
        pass

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[verify_jwt_and_bind] = lambda: Operator(
        sub="op", raw_jwt="test-jwt", tenant_id=uuid.uuid4(), tenant_role=TenantRole.OPERATOR
    )
    client = TestClient(app)
    products = {
        "rke2": "rke2",
        "bind9": "bind9",
        "pfsense": "pfsense",
        "freeipa": "freeipa",
        "msad": "msad",
        "winsrv": "winsrv",
        "windows_dns": "windns",
        "wsfc": "wsfc",
        "hyperv": "hyperv",
        "mongodb": "mongodb",
        "mssql": "mssql",
        "postgres": "postgres",
    }
    for folder, product in products.items():
        port, test_read, way_keys = _EXPECTED[folder]
        resp = client.get("/api/v1/connectors/target-form", params={"product": product})
        assert resp.status_code == 200, (product, resp.text)
        answer: dict[str, Any] = resp.json()["classes"][0]
        assert answer["default_port"] == port
        if product == "postgres":
            assert [f["key"] for f in answer["target_fields"]] == ["allow_superuser_query"]
        elif product == "freeipa":
            (field,) = answer["target_fields"]
            assert field["key"] == "scheme"
            assert field["choices"] == ["https", "http"]
            assert field["default"] == "https"
        else:
            assert answer["target_fields"] == []
        assert answer["test_operation"] == test_read
        assert tuple(w["key"] for w in answer["credential_ways"]) == way_keys
