# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The optional ``background_secret_ref`` of a target: who may set it, to what (#7447).

* It is stored, shown to people and removed with ``null``; an agent does not see it.
* It must be a plain path inside the caller's tenant, and never the same
  stored secret as ``secret_ref``, however the two are written.
* A machine login cannot set it on a new target without a person's approval.
* Only the scheduler and the write path read it: no call, sensor or runner does.

The refresh that uses it is tested in ``test_topology_background_login.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import meho_backplane
from meho_backplane.api.v1.targets import _CONNECTION_FIELDS, _to_full
from meho_backplane.api.v1.targets import router as targets_router
from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.targets.ops import targets_register
from meho_backplane.db.models import PermissionVerdict, Target
from meho_backplane.gateway.assignment_service import descriptor_from_target
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations._audit import policy_decision_var
from meho_backplane.settings import get_settings
from meho_backplane.targets.background_login import (
    BackgroundLoginUnavailableError,
    same_stored_secret,
    with_background_login,
)
from meho_backplane.targets.schemas import TargetCreate, TargetUpdate, project_target_to_summary
from tests._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from tests._oidc_jwt_helpers import (
    DEFAULT_TENANT_ID,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests._oidc_jwt_helpers import ISSUER as _ISSUER
from tests._rest_write_helpers import run_writes_at_once

_OWN = f"tenants/{DEFAULT_TENANT_ID}"
_MAIN = f"{_OWN}/vc-01"
_BACKGROUND = f"{_OWN}/background/vc-01"
_OTHER_TENANT = str(uuid.UUID(int=77))
_BASE = {"name": "vc-01", "product": "linux", "host": "vc-01.example.test"}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_jwks_cache()
    yield
    clear_jwks_cache()
    get_settings.cache_clear()


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(targets_router)
    return run_writes_at_once(app)


class _Api:
    """The targets routes, called as a person who is Admin of one tenant."""

    def __init__(self) -> None:
        self._key = make_rsa_keypair("kid-A")
        self._client = TestClient(_app())

    def call(
        self, method: str, path: str = "", *, tenant: str = DEFAULT_TENANT_ID, **body: Any
    ) -> Any:
        token = mint_token(
            self._key, sub="admin-1", tenant_role=TenantRole.TENANT_ADMIN.value, tenant_id=tenant
        )
        with respx.mock as router:
            mock_discovery_and_jwks(router, public_jwks(self._key))
            return self._client.request(
                method,
                f"/api/v1/targets{path}",
                headers={"Authorization": f"Bearer {token}"},
                json=body or None,
            )


@pytest.fixture
def api() -> _Api:
    return _Api()


def _row(**changes: Any) -> Target:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.UUID(DEFAULT_TENANT_ID),
        "aliases": [],
        "extras": {"site": "a"},
        "auth_model": "shared_service_account",
        "vpn_required": False,
        "verify_tls": True,
        "secret_ref": _MAIN,
        "secret_field_map": {"username": "login"},
        "background_secret_ref": _BACKGROUND,
        **_BASE,
        **changes,
    }
    return Target(**values)


# --- the field over REST ----------------------------------------------------


def test_create_change_and_remove(api: _Api) -> None:
    created = api.call("POST", **_BASE, background_secret_ref=_BACKGROUND)
    assert created.status_code == 201, created.text
    assert created.json()["background_secret_ref"] == _BACKGROUND
    assert created.json()["secret_ref"] == _MAIN

    listed = api.call("GET").json()["items"][0]
    assert listed["background_secret_ref"] == _BACKGROUND

    changed = api.call("PATCH", "/vc-01", background_secret_ref=f"{_BACKGROUND}-2")
    assert changed.json()["background_secret_ref"] == f"{_BACKGROUND}-2"
    untouched = api.call("PATCH", "/vc-01", notes="n")
    assert untouched.json()["background_secret_ref"] == f"{_BACKGROUND}-2"
    removed = api.call("PATCH", "/vc-01", background_secret_ref=None)
    assert removed.json()["background_secret_ref"] is None


def test_a_target_without_it_shows_null(api: _Api) -> None:
    assert api.call("POST", **_BASE).json()["background_secret_ref"] is None


def test_a_second_tenant_neither_sees_nor_changes_it(api: _Api) -> None:
    api.call("POST", **_BASE, background_secret_ref=_BACKGROUND)

    seen = api.call("GET", "/vc-01", tenant=_OTHER_TENANT)
    changed = api.call("PATCH", "/vc-01", tenant=_OTHER_TENANT, background_secret_ref=None)

    assert seen.status_code == changed.status_code == 404
    assert _BACKGROUND not in seen.text + changed.text
    assert api.call("GET", "/vc-01").json()["background_secret_ref"] == _BACKGROUND


@pytest.mark.parametrize("value", ["", "  ", "a b", "../x", "-x", "a//b", "x\n", 7, ["x"], {}])
def test_a_malformed_path_is_refused(value: Any) -> None:
    with pytest.raises(ValidationError, match="background_secret_ref"):
        TargetCreate(**_BASE, background_secret_ref=value)
    with pytest.raises(ValidationError, match="background_secret_ref"):
        TargetUpdate(background_secret_ref=value)


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        (f"tenants/{_OTHER_TENANT}/vc-01", "secret_ref_outside_tenant_scope"),
        (f"{_OWN}-evil/vc-01", "secret_ref_outside_tenant_scope"),
        ("gsm:not-allowed-project/login", "secret_ref_project_not_allowed"),
    ],
    ids=["other-tenant", "look-alike-prefix", "gsm-project-not-listed"],
)
def test_a_path_this_tenant_may_not_read_is_refused(api: _Api, path: str, kind: str) -> None:
    created = api.call("POST", **_BASE, background_secret_ref=path)
    assert created.status_code == 422
    assert created.json()["detail"]["kind"] == kind
    assert created.json()["detail"]["field"] == "background_secret_ref"
    assert "expected_secret_ref" not in created.json()["detail"]
    assert api.call("GET", "/vc-01").status_code == 404

    api.call("POST", **_BASE)
    assert api.call("PATCH", "/vc-01", background_secret_ref=path).status_code == 422
    assert api.call("GET", "/vc-01").json()["background_secret_ref"] is None


@pytest.mark.parametrize("written", [_MAIN, f"vault:{_MAIN}", f"/{_MAIN}", f"{_MAIN}#password"])
def test_the_main_secret_is_refused_as_background_login(api: _Api, written: str) -> None:
    same = "background_secret_ref_same_as_secret_ref"
    # secret_ref is left out here, so MEHO derives _MAIN from the name.
    created = api.call("POST", **_BASE, background_secret_ref=written)
    assert (created.status_code, created.json()["detail"]["kind"]) == (422, same)

    api.call("POST", **_BASE)
    patched = api.call("PATCH", "/vc-01", background_secret_ref=written)
    assert (patched.status_code, patched.json()["detail"]["kind"]) == (422, same)


def test_the_main_path_cannot_move_onto_the_background_login(api: _Api) -> None:
    api.call("POST", **_BASE, background_secret_ref=_BACKGROUND)

    moved = api.call("PATCH", "/vc-01", secret_ref=_BACKGROUND)
    assert moved.json()["detail"]["kind"] == "background_secret_ref_same_as_secret_ref"
    assert api.call("GET", "/vc-01").json()["secret_ref"] == _MAIN

    swapped = api.call(
        "PATCH", "/vc-01", secret_ref=_BACKGROUND, background_secret_ref=f"{_OWN}/other"
    )
    assert swapped.status_code == 200, swapped.text


# --- same_stored_secret and the copy ----------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ("gsm:proj/login", "gsm:proj/login/versions/3#password", True),
        ("gsm:proj/login", "gsm:proj/other", False),
        ("gsm:a/b", "vault:a/b", False),
        ("a/b", "vault:/a/b/", True),
        ("a/b", "a/B", False),
        ("a/b", None, False),
        (None, None, False),
        ("", "", False),
    ],
)
def test_same_stored_secret(first: str | None, second: str | None, same: bool) -> None:
    assert same_stored_secret(first, second) is same


def test_the_copy_carries_only_the_background_login() -> None:
    row = _row()
    copy = with_background_login(row)

    assert (copy.secret_ref, copy.secret_field_map) == (_BACKGROUND, None)
    assert (copy.id, copy.tenant_id, copy.host, copy.extras) == (
        row.id,
        row.tenant_id,
        row.host,
        row.extras,
    )
    assert (row.secret_ref, row.secret_field_map) == (_MAIN, {"username": "login"})


@pytest.mark.parametrize("ref", [None, "", _MAIN, f"vault:{_MAIN}"])
def test_no_copy_without_a_separate_login(ref: str | None) -> None:
    with pytest.raises(BackgroundLoginUnavailableError) as refused:
        with_background_login(_row(background_secret_ref=ref))
    assert _MAIN not in str(refused.value)


# --- who sees it, who may set it, who reads it --------------------------------


def test_an_agent_does_not_see_the_path() -> None:
    from datetime import UTC, datetime

    row = _row(created_at=datetime.now(UTC), updated_at=datetime.now(UTC))
    for project in (_to_full, project_target_to_summary):
        assert project(row).background_secret_ref == _BACKGROUND
        assert _BACKGROUND not in project(row, hide_secret_ref=True).model_dump_json()


async def test_a_machine_login_cannot_set_it_without_a_person() -> None:
    operator = Operator(
        sub="svc:onboarding",
        raw_jwt="fixture-jwt-not-real",
        name=None,
        email=None,
        tenant_id=uuid.UUID(DEFAULT_TENANT_ID),
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.SERVICE,
    )
    params = {**_BASE, "background_secret_ref": _BACKGROUND}

    token = policy_decision_var.set(PermissionVerdict.AUTO_EXECUTE.value)
    try:
        with pytest.raises(ValueError, match="background_secret_ref_needs_person") as refused:
            await targets_register(operator, None, params)
    finally:
        policy_decision_var.reset(token)
    assert _BACKGROUND not in str(refused.value)

    token = policy_decision_var.set(PermissionVerdict.NEEDS_APPROVAL.value)
    try:
        assert (await targets_register(operator, None, params))["name"] == "vc-01"
    finally:
        policy_decision_var.reset(token)


def test_a_change_drops_kept_logins() -> None:
    assert "background_secret_ref" in _CONNECTION_FIELDS


def test_the_runner_descriptor_does_not_carry_it() -> None:
    from datetime import UTC, datetime

    descriptor = descriptor_from_target(_row(updated_at=datetime.now(UTC)))
    assert descriptor.secret_ref == _MAIN
    assert _BACKGROUND not in descriptor.model_dump_json()


def test_only_the_write_path_and_the_scheduler_name_the_field() -> None:
    """A call, a preview, a sensor or a runner must never read the background login."""
    source = Path(meho_backplane.__file__).resolve().parent
    named = {
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if "background_secret_ref" in path.read_text(encoding="utf-8")
    }
    assert named == {
        "api/v1/targets.py",
        "connectors/targets/__init__.py",
        "connectors/targets/card_view.py",  # Quotes the field on write-approval cards only.
        "connectors/targets/register_secret_ref.py",
        "connectors/targets/schemas.py",
        "connectors/targets/update.py",
        "db/models/tenancy.py",
        "instance_settings/schema.py",
        "instance_settings/service.py",
        "operations/ingest/setup_file.py",  # Refuses exporting the path in a setup file.
        "targets/background_login.py",
        "targets/file_schema.py",
        "targets/schemas.py",
        "topology/refresh.py",  # Only in a comment on the audit value.
        "topology/scheduler.py",
        "ui/routes/connectors/import_view.py",
    }
