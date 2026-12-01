# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A sign-in that fails for a missing right does not say the credential was refused.

A connector raises :class:`ConnectorAuthError` at the stage ``establish`` with
``reason=AUTH_REASON_MISSING_RIGHT`` when the system accepted the credential
but the account lacks a right. The ``connector_auth_failed`` text then starts
with that, and tells the reader to give the account the missing right. Without
a reason the text is the same as before. The stage stays ``establish``, so a
change operation gets no ``execution_outcome``: nothing was sent.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.connectors._shared.vcf_auth import (
    AUTH_REASON_MISSING_RIGHT,
    AuthFailureReason,
    ConnectorAuthError,
)
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._errors import result_connector_auth_failed
from meho_backplane.settings import get_settings
from tests.test_operations_connector_auth_failed import _FakeTarget, _make_operator
from tests.test_operations_session_expired_hook import (
    _OP_ID,
    _TYPED_REF,
    _insert_descriptor,
    _SendsOkConnector,
)

_EMBEDDING = [0.1] * 384
_HOST = "vcfops.example.test"

#: The text of a refused sign-in with no reason, as MEHO wrote it before the
#: reason existed. It must not change.
_REFUSED_TEXT = (
    "connector_auth_failed: the login itself was rejected (HTTP 403) for "
    "vcfops.example.test -- the credential was refused at session "
    "establish. the credential for target 'lab-target' (secret_ref "
    "'vault:secret/lab-target') appears stale or wrong -- most likely the "
    "upstream service-account password was rotated while the "
    "backplane-side Vault copy lagged. Restage it through MEHO: write the "
    'corrected credential as a JSON object (for example {"username": "", '
    '"password": ""}, with each value filled in) into a file that only '
    "you can read, store it with `meho vault kv put secret "
    "secret/lab-target --data @<file>` (the write waits for a person's "
    "approval), delete the file, then retry. Never put the password on "
    "the command line. The steps are in "
    "docs-site/guides/targets-and-secrets.md (Store the credential "
    "through MEHO). See docs/architecture/connector-auth.md for the "
    "connector auth contract and docs/codebase/error-message-shape.md for "
    "the dispatch error convention."
)


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_module_state() -> Iterator[None]:
    reset_dispatcher_caches()
    clear_registry()
    yield
    reset_dispatcher_caches()
    clear_registry()


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = _EMBEDDING
    return service


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


def _sign_in_error(reason: AuthFailureReason | None) -> ConnectorAuthError:
    kwargs: dict[str, Any] = {} if reason is None else {"reason": reason}
    return ConnectorAuthError(
        "login of target 'lab-target' failed",
        status_code=403,
        cause="session_establish_403",
        target_name="lab-target",
        secret_ref="vault:secret/lab-target",
        **kwargs,
    )


class _MissingRightConnector(_SendsOkConnector):
    """The sign-in fails: the account lacks a right. Nothing is sent."""

    impl_id = "vcfops-missing-right"
    reason: AuthFailureReason | None = AUTH_REASON_MISSING_RIGHT

    def _next(self) -> dict[str, Any]:
        self.calls += 1
        raise _sign_in_error(self.reason)


class _NoReasonConnector(_MissingRightConnector):
    impl_id = "vcfops-no-reason"
    reason = None


class _CredentialRefusedConnector(_MissingRightConnector):
    impl_id = "vcfops-credential-refused"
    reason = "credential_refused"


async def _run(cls: type[_MissingRightConnector], session: AsyncSession, **descriptor: Any) -> Any:
    register_connector_v2(product="vcfops", version="9", impl_id=cls.impl_id, cls=cls)
    await _insert_descriptor(session, cls.impl_id, _EMBEDDING, **descriptor)
    return await dispatch(
        operator=_make_operator(),
        connector_id=f"{cls.impl_id}-9",
        op_id=_OP_ID,
        target=_FakeTarget(name="lab-target", host=_HOST),
        params={},
        _approved=bool(descriptor),
    )


_CHANGE_OP = {"source_kind": "typed", "handler_ref": _TYPED_REF, "safety_level": "caution"}


@pytest.mark.asyncio
async def test_missing_right_text_starts_with_the_missing_right(
    stub_embedding_service: AsyncMock, session: AsyncSession
) -> None:
    result = await _run(_MissingRightConnector, session)

    assert result.status == "error"
    assert result.extras["error_code"] == "connector_auth_failed"
    assert result.extras["cause"] == "session_establish_403"
    assert result.error.startswith(
        "connector_auth_failed: the account lacks a right it needs (HTTP 403) "
        f"-- the system at {_HOST} accepted the credential, but the account may "
        "not do this. Give the account the missing right."
    )
    assert "refused" not in result.error.lower()
    assert "refused" not in result.extras["remediation"].lower()
    assert "meho vault kv put" not in result.error
    assert "give the account of target 'lab-target' the right" in result.extras["remediation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [_NoReasonConnector, _CredentialRefusedConnector])
async def test_refused_credential_text_is_unchanged(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    cls: type[_MissingRightConnector],
) -> None:
    result = await _run(cls, session)

    assert result.error == _REFUSED_TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [_MissingRightConnector, _NoReasonConnector])
async def test_change_operation_gets_no_unknown_outcome(
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    cls: type[_MissingRightConnector],
) -> None:
    result = await _run(cls, session, **_CHANGE_OP)

    assert result.status == "error"
    assert result.extras["error_code"] == "connector_auth_failed"
    assert "execution_outcome" not in result.extras
    assert "retry" not in result.extras
    assert "may or may not have been made" not in result.error


def test_missing_right_without_http_names_the_cause() -> None:
    exc = ConnectorAuthError(
        "the database said: permission denied",
        status_code=403,
        cause="db_missing_right",
        reason=AUTH_REASON_MISSING_RIGHT,
        over_http=False,
    )

    result = result_connector_auth_failed("db.op", exc, _FakeTarget(host="db-a.test"), 1.0)

    assert result.error is not None
    assert result.error.startswith(
        "connector_auth_failed: the account lacks a right it needs (cause db_missing_right)"
    )
    assert "HTTP" not in result.error
    assert "refused" not in result.error.lower()


def test_missing_right_keeps_the_connector_remediation() -> None:
    exc = ConnectorAuthError(
        "denied",
        status_code=403,
        cause="session_establish_403",
        reason=AUTH_REASON_MISSING_RIGHT,
        remediation="Give the account the role 'Auditor'.",
    )

    result = result_connector_auth_failed("x.op", exc, _FakeTarget(), 1.0)

    assert result.extras["remediation"] == "Give the account the role 'Auditor'."
    assert "Give the account the role 'Auditor'." in (result.error or "")


@pytest.mark.parametrize("stage", ["call", "after_relogin"])
def test_reason_is_read_only_at_sign_in(stage: Any) -> None:
    exc = ConnectorAuthError(
        "denied",
        status_code=403,
        cause="vim_fault_NoPermission",
        reason=AUTH_REASON_MISSING_RIGHT,
        stage=stage,
    )

    result = result_connector_auth_failed("x.op", exc, _FakeTarget(), 1.0)

    assert "lacks a right it needs" not in (result.error or "")


@pytest.mark.parametrize("reason", ["", "missing-right", "MISSING_RIGHT", None])
def test_unknown_reason_is_refused(reason: Any) -> None:
    with pytest.raises(ValueError, match="reason"):
        ConnectorAuthError("m", status_code=403, cause="c", reason=reason)
