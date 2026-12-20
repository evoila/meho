# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Argo CD list and diff reads refuse a 200 answer in the wrong shape.

``argocd.app.list``, ``argocd.appproject.list``, ``argocd.repo.list`` and
``argocd.cluster.list`` need ``{"items": null | [objects], ...}``.
``argocd.app.diff`` needs a JSON object with no gRPC error field and items
that are objects. Before, a gRPC-gateway error body passed with a 200 status
(``{"error": ..., "code": 7, "message": ...}``) read as "no applications" or
"nothing differs".

The tests check the real empty answers still work, every broken shape fails
the call with a fixed text, a made-up secret in the answer reaches no result
or log line, and a second tenant's call is not touched by the first one's
broken answer.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
import respx

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.argocd import ArgoCdConnector
from meho_backplane.connectors.argocd.answer import (
    ArgoCdAnswerError,
    checked_diff,
    checked_list,
)
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import reset_handler_cache
from meho_backplane.settings import get_settings

from ._vault_fakes import install_fake_client

_TOKEN = "argocd-list-answer-token-canary"
#: A made-up secret the broken answers carry. It must reach no result or log.
_SECRET = "made-up-argocd-secret-in-answer-7f3a"

_CONNECTOR_ID = "argocd-api-3.x"
_HOST_A = "argocd-answers-a.test.invalid"
_HOST_B = "argocd-answers-b.test.invalid"

#: Each list read: op id, params, path.
_LIST_OPS: list[tuple[str, dict[str, Any], str]] = [
    ("argocd.app.list", {}, "/api/v1/applications"),
    ("argocd.appproject.list", {}, "/api/v1/projects"),
    ("argocd.repo.list", {}, "/api/v1/repositories"),
    ("argocd.cluster.list", {}, "/api/v1/clusters"),
]
_DIFF_OP: tuple[str, dict[str, Any], str] = (
    "argocd.app.diff",
    {"name": "guestbook"},
    "/api/v1/applications/guestbook/managed-resources",
)
_ALL_OPS = [*_LIST_OPS, _DIFF_OP]

#: The gRPC-gateway error body, passed with a 200 status by a proxy.
_ERROR_BODY: dict[str, Any] = {"error": _SECRET, "code": 7, "message": _SECRET}

#: Answers in a broken shape, sent as JSON with a 200 status. Each holds the
#: made-up secret where it can, so the tests also check it stays out of view.
_BROKEN_FOR_ALL: list[Any] = [
    _ERROR_BODY,
    {**_ERROR_BODY, "items": []},
    {"code": 5, "items": None},
    {"error": "", "items": []},
    {"message": _SECRET},
    {"status": "Failure", "reason": _SECRET},
    {"version": "1.0"},
    {"items": _SECRET},
    {"items": {"name": _SECRET}},
    {"items": [_SECRET]},
    {"items": [{"metadata": {"name": "ok"}}, 7]},
    {"items": [None]},
    {"items": True},
    {"items": 0},
    [{"metadata": {"name": _SECRET}}],
    _SECRET,
    7,
    True,
]
#: Shapes only a list read refuses: a real list answer always holds ``items``.
#: respx sends no body for ``json=None``, and the shared reader turns an
#: empty body into ``{}``, so ``None`` belongs here too.
_BROKEN_FOR_LISTS: list[Any] = [{}, {"metadata": {"resourceVersion": _SECRET}}, None]


# ---------------------------------------------------------------------------
# The checks on their own
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"metadata": {}, "items": None},
        {"metadata": {"resourceVersion": "9"}, "items": []},
        {"items": [{"metadata": {"name": "a"}}, {}]},
    ],
)
def test_checked_list_keeps_a_real_list_answer(payload: dict[str, Any]) -> None:
    """``items: null``, an empty list and a list of objects are real answers."""
    assert checked_list(payload, "argocd.app.list") is payload


@pytest.mark.parametrize("payload", [*_BROKEN_FOR_ALL, *_BROKEN_FOR_LISTS])
def test_checked_list_refuses_a_broken_answer(payload: Any) -> None:
    """Any other shape raises, and the text holds nothing from the answer."""
    with pytest.raises(ArgoCdAnswerError) as caught:
        checked_list(payload, "argocd.app.list")
    assert _SECRET not in str(caught.value)
    assert str(caught.value).startswith("argocd.app.list: ")


@pytest.mark.parametrize(
    "payload",
    [{}, {"items": None}, {"items": []}, {"items": [{"kind": "Deployment", "modified": True}]}],
)
def test_checked_diff_keeps_a_real_diff_answer(payload: dict[str, Any]) -> None:
    """``{}`` (nothing managed) and a list of objects are real answers."""
    assert checked_diff(payload, "argocd.app.diff") is payload


@pytest.mark.parametrize("payload", [*_BROKEN_FOR_ALL, {"code": 5}])
def test_checked_diff_refuses_a_broken_answer(payload: Any) -> None:
    """An error field, a non-empty object without items, or items that are
    not objects, raises with a fixed text."""
    with pytest.raises(ArgoCdAnswerError) as caught:
        checked_diff(payload, "argocd.app.diff")
    assert _SECRET not in str(caught.value)


def test_answer_error_is_a_value_error() -> None:
    """The dispatcher shows a ``ValueError`` text as ``connector_error``."""
    assert issubclass(ArgoCdAnswerError, ValueError)


# ---------------------------------------------------------------------------
# Through dispatch
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.setenv("VAULT_TIMEOUT_SECONDS", "5.0")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_module_state() -> Iterator[None]:
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()
    register_connector_v2(
        product="argocd", version="3.x", impl_id="argocd-api", cls=ArgoCdConnector
    )
    yield
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()


@pytest.fixture
async def _registered(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Register the Argo CD ops with a stub embedding and a fake Vault token."""
    monkeypatch.setattr(
        "meho_backplane.operations.typed_register.encode_endpoint_text",
        AsyncMock(return_value=[0.1] * 384),
    )
    await ArgoCdConnector.register_operations()
    install_fake_client(monkeypatch, secret={"token": _TOKEN})
    yield


class _Target:
    """An Argo CD target in one tenant. Two tenants may use the same name."""

    def __init__(self, *, tenant_id: UUID, host: str) -> None:
        self.product = "argocd"
        self.fingerprint = type("_FP", (), {"version": "3.3.9"})()
        self.preferred_impl_id: str | None = None
        self.id: UUID = uuid.uuid4()
        self.tenant_id = tenant_id
        self.name = "argocd-shared-name"
        self.host = host
        self.port = 443
        self.secret_ref = "targets/argocd/answers"
        self.auth_model = "shared_service_account"


def _operator(tenant_id: UUID, sub: str) -> Operator:
    return Operator(
        sub=sub,
        name="Argo CD answers operator",
        email=None,
        raw_jwt="op.argocd.answers.jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


_TENANT_A = UUID("00000000-0000-0000-0000-0000000a11a1")
_TENANT_B = UUID("00000000-0000-0000-0000-0000000b22b2")


async def _call(op_id: str, params: dict[str, Any], *, tenant_id: UUID, host: str) -> Any:
    return await dispatch(
        operator=_operator(tenant_id, f"argocd-answers-{tenant_id.hex[-4:]}"),
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        target=_Target(tenant_id=tenant_id, host=host),
        params=params,
    )


#: A few typical broken answers per op; the checks above cover every shape.
_DISPATCH_BROKEN: dict[str, Any] = {
    "error-body": _ERROR_BODY,
    "error-body-with-items": {**_ERROR_BODY, "items": []},
    "proxy-message": {"message": _SECRET},
    "proxy-status": {"status": "Failure", "reason": _SECRET},
    "items-text": {"items": _SECRET},
    "item-not-object": {"items": [{"metadata": {"name": "ok"}}, _SECRET]},
    "bare-list": [{"metadata": {"name": _SECRET}}],
}


def _broken_cases() -> list[Any]:
    cases = [
        pytest.param(op_id, params, path, body, id=f"{op_id}-{label}")
        for op_id, params, path in _ALL_OPS
        for label, body in _DISPATCH_BROKEN.items()
    ]
    cases += [
        pytest.param(op_id, params, path, {"metadata": {}}, id=f"{op_id}-no-items")
        for op_id, params, path in _LIST_OPS
    ]
    return cases


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize(("op_id", "params", "path", "body"), _broken_cases())
async def test_broken_200_answer_fails_the_call_and_hides_the_answer(
    op_id: str,
    params: dict[str, Any],
    path: str,
    body: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 200 answer in the wrong shape fails the call. Nothing from it is shown."""
    caplog.set_level(logging.DEBUG)
    async with respx.mock(base_url=f"https://{_HOST_A}", assert_all_called=True) as mock:
        mock.get(path).respond(200, json=body)
        result = await _call(op_id, params, tenant_id=_TENANT_A, host=_HOST_A)

    assert result.status == "error"
    assert result.result is None
    assert result.extras["error_code"] == "connector_error"
    assert result.error == "connector_error: ArgoCdAnswerError"
    assert f"{op_id}: argocd answered with a body that is not" in repr(result.extras)
    shown = f"{result!r} {caplog.text}"
    assert _SECRET not in shown
    assert _TOKEN not in shown


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize(("op_id", "params", "path"), _LIST_OPS)
async def test_real_empty_list_answer_still_works(
    op_id: str, params: dict[str, Any], path: str
) -> None:
    """Argo CD's real empty list (``items: null``) is still a good answer."""
    body = {"metadata": {"resourceVersion": "12"}, "items": None}
    async with respx.mock(base_url=f"https://{_HOST_A}", assert_all_called=True) as mock:
        mock.get(path).respond(200, json=body)
        result = await _call(op_id, params, tenant_id=_TENANT_A, host=_HOST_A)

    assert result.status == "ok", result.error
    assert result.result == body


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registered")
async def test_real_empty_diff_answer_still_works() -> None:
    """The managed-resources answer for an app with nothing managed is ``{}``."""
    op_id, params, path = _DIFF_OP
    async with respx.mock(base_url=f"https://{_HOST_A}", assert_all_called=True) as mock:
        mock.get(path).respond(200, json={})
        result = await _call(op_id, params, tenant_id=_TENANT_A, host=_HOST_A)

    assert result.status == "ok", result.error
    assert result.result == {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize("body", [b"", b"null", b"<html>proxy page</html>", b"{not json"])
@pytest.mark.parametrize(("op_id", "params", "path"), _LIST_OPS)
async def test_empty_or_non_json_200_body_fails_a_list_read(
    op_id: str, params: dict[str, Any], path: str, body: bytes
) -> None:
    """An empty, ``null`` or non-JSON 200 body fails a list read, not an empty list."""
    async with respx.mock(base_url=f"https://{_HOST_A}", assert_all_called=True) as mock:
        mock.get(path).respond(200, content=body, headers={"content-type": "application/json"})
        result = await _call(op_id, params, tenant_id=_TENANT_A, host=_HOST_A)

    assert result.status == "error"
    assert result.result is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize("body", [b"null", b"<html>proxy page</html>", b"{not json"])
async def test_null_or_non_json_200_body_fails_the_diff(body: bytes) -> None:
    """A ``null`` or non-JSON 200 body fails ``app.diff``. It never reads as "nothing differs"."""
    op_id, params, path = _DIFF_OP
    async with respx.mock(base_url=f"https://{_HOST_A}", assert_all_called=True) as mock:
        mock.get(path).respond(200, content=body, headers={"content-type": "application/json"})
        result = await _call(op_id, params, tenant_id=_TENANT_A, host=_HOST_A)

    assert result.status == "error"
    assert result.result is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize("status_code", [403, 500])
@pytest.mark.parametrize(("op_id", "params", "path"), _ALL_OPS)
async def test_error_status_fails_the_call_and_hides_the_token(
    op_id: str,
    params: dict[str, Any],
    path: str,
    status_code: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 403, 404 or 5xx fails the call. A token the server echoes back is hidden.

    The shared error path shows the vendor's ``message`` as
    ``upstream_message`` after it hides secret shapes, so the echo here is
    the bearer token MEHO sent.
    """
    caplog.set_level(logging.DEBUG)
    echo = {"error": "denied", "code": 7, "message": f"Authorization: Bearer {_TOKEN}"}
    async with respx.mock(base_url=f"https://{_HOST_A}", assert_all_called=False) as mock:
        mock.get(path).respond(status_code, json=echo)
        result = await _call(op_id, params, tenant_id=_TENANT_A, host=_HOST_A)

    assert result.status == "error"
    assert result.result is None
    assert result.extras["http_status"] == status_code
    assert _TOKEN not in f"{result!r} {caplog.text}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize(("op_id", "params", "path"), _ALL_OPS)
async def test_second_tenant_with_same_target_name_gets_its_own_answer(
    op_id: str, params: dict[str, Any], path: str
) -> None:
    """Tenant A's broken answer fails only A's call; tenant B's good answer still works.

    Both targets have the same name. Each call goes to its own tenant's host.
    """
    good: dict[str, Any] = {"metadata": {}, "items": [{"metadata": {"name": "tenant-b-only"}}]}
    with respx.mock(assert_all_called=True) as mock:
        route_a = mock.get(f"https://{_HOST_A}{path}").respond(200, json=_ERROR_BODY)
        route_b = mock.get(f"https://{_HOST_B}{path}").respond(200, json=good)
        result_a = await _call(op_id, params, tenant_id=_TENANT_A, host=_HOST_A)
        result_b = await _call(op_id, params, tenant_id=_TENANT_B, host=_HOST_B)

    assert route_a.call_count == 1
    assert route_b.call_count == 1
    assert result_a.status == "error"
    assert result_a.result is None
    assert "tenant-b-only" not in repr(result_a)
    assert result_b.status == "ok", result_b.error
    assert [item["metadata"]["name"] for item in result_b.result["items"]] == ["tenant-b-only"]
    assert _SECRET not in repr(result_b)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize(("op_id", "params", "path"), _ALL_OPS)
async def test_connect_error_fails_the_call(op_id: str, params: dict[str, Any], path: str) -> None:
    """A connection that never opens fails the call. It never reads as an empty list."""
    async with respx.mock(base_url=f"https://{_HOST_A}", assert_all_called=False) as mock:
        mock.get(path).mock(side_effect=httpx.ConnectError(_SECRET))
        result = await _call(op_id, params, tenant_id=_TENANT_A, host=_HOST_A)

    assert result.status == "error"
    assert result.result is None
