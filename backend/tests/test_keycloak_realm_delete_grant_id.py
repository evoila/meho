# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A realm delete under a delete grant compares the realm id before the DELETE.

In sandbox mode a service login may run ``keycloak.realm.delete`` under a
delete grant, with no approval card. MEHO builds a fresh preview of the
call to check the preview hash. The handler compares the realm id of its
own read, right before the DELETE, with the realm id of that preview:

* another id: the call is refused with ``realm_id_changed`` and no DELETE
  is sent;
* the same id: the DELETE is sent;
* the fresh preview stays with its own call: after the call, no preview is
  left for the next call.

Drives the real dispatch stack against a respx-mocked Keycloak. Fixture
values are made up.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from tests._sandbox_mode_helpers import (
    turn_sandbox_mode_off,
    turn_sandbox_mode_on,
)
from tests.test_connectors_keycloak_realm_delete import (
    _TENANT_ID,
    _required_settings_env,  # noqa: F401 -- autouse fixture: the settings these tests need
    _reset_module_state,  # noqa: F401 -- autouse fixture: fresh dispatcher caches
    kc,  # noqa: F401 -- the Keycloak connector fixture
)

_SERVICE = "svc-kc-realm-delete-grant"
_OTHER_ID = "4f6c2a1e-0000-0000-0000-00000000d004"


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    turn_sandbox_mode_on(monkeypatch)
    yield
    turn_sandbox_mode_off(monkeypatch)


def _service() -> Operator:
    return Operator(
        sub=_SERVICE,
        raw_jwt="<kc-realm-delete-grant-raw-jwt>",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.SERVICE,
    )
