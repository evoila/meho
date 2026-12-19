# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Harbor URL path values that are not one safe path part are refused.

``encode_segment`` percent-encodes ``/``, ``?``, ``#`` and ``%`` but leaves
dots alone, and the HTTP client resolves a ``..`` part before it sends. So
a ``project_name`` of ``..`` would turn one project's repository list into
``GET /api/v2.0/repositories``, the list across all projects. These tests
check that such a value raises ``UnsafePathSegmentError`` and that no
request leaves MEHO.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
import respx

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared.url_safety import (
    MAX_SEGMENT_LENGTH,
    UnsafePathSegmentError,
)
from meho_backplane.connectors.harbor import HarborConnector
from meho_backplane.connectors.harbor._paths import (
    _ARTIFACT_PATH,
    _PROJECT_REPOSITORIES_PATH,
    encode_segment,
    fill_path,
)
from meho_backplane.connectors.harbor.typed_reads import (
    harbor_artifact_info_impl,
    harbor_artifact_list_impl,
    harbor_project_info_impl,
    harbor_repository_info_impl,
    harbor_repository_list_impl,
)
from meho_backplane.connectors.schemas import AuthModel
from meho_backplane.settings import get_settings

from ._vault_fakes import install_fake_client

_SECRET = "p4ss-made-up-harbor-path-secret"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.setenv("VAULT_TIMEOUT_SECONDS", "5.0")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    fake = install_fake_client(monkeypatch, secret={"username": "svc-harbor", "password": _SECRET})
    get_settings.cache_clear()
    yield fake
    get_settings.cache_clear()


@dataclass
class _StubTarget:
    name: str
    host: str
    tenant_id: UUID
    port: int | None = 443
    secret_ref: str = "targets/harbor/harbor-test"
    auth_model: str | None = AuthModel.SHARED_SERVICE_ACCOUNT.value
    id: UUID = field(default_factory=uuid4)


_TENANT_A = UUID("00000000-0000-0000-0000-0000000000a1")
_TENANT_B = UUID("00000000-0000-0000-0000-0000000000b2")
_TARGET_A = _StubTarget(name="harbor-a", host="harbor-a.test.invalid", tenant_id=_TENANT_A)
_TARGET_B = _StubTarget(name="harbor-b", host="harbor-b.test.invalid", tenant_id=_TENANT_B)


def _operator(tenant_id: UUID = _TENANT_A) -> Operator:
    return Operator(
        sub="op-harbor-path",
        name="Harbor Path Operator",
        email=None,
        raw_jwt="op.harbor.path.jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


# ---------------------------------------------------------------------------
# encode_segment / fill_path
# ---------------------------------------------------------------------------

_BAD_ANY = [
    "",
    ".",
    "..",
    "%2e%2e",
    "%2E%2E",
    ".%2e",
    "a%2fb",
    "a%2Fb",
    "a%5cb",
    "a\\b",
    "a\nb",
    "a\x00b",
    "a\x7fb",
    "..;x",
    ";x",
    "a?b",
    "a#b",
    "a b",
    "caf\u00e9",
    "x" * 2049,
]


@pytest.mark.parametrize("value", [*_BAD_ANY, "a/b", "../x", "/", "a/..", None, 42, True, b"x"])
def test_single_part_value_that_is_not_one_safe_part_is_refused(value: Any) -> None:
    with pytest.raises(UnsafePathSegmentError):
        encode_segment(value)


@pytest.mark.parametrize(
    "value", [*_BAD_ANY, "/", "a/", "/a", "a//b", "a/./b", "a/../b", "../a", "a/..", "a/..;x", None]
)
def test_repository_name_with_empty_or_dot_part_is_refused(value: Any) -> None:
    with pytest.raises(UnsafePathSegmentError):
        encode_segment(value, nested=True)


@pytest.mark.parametrize(
    ("value", "encoded"),
    [
        ("library", "library"),
        ("1.27", "1.27"),
        ("v1..2", "v1..2"),
        (".hidden", ".hidden"),
        ("my_project-1", "my_project-1"),
        ("sha256:" + "a" * 64, "sha256%3A" + "a" * 64),
    ],
)
def test_safe_value_is_kept_inside_one_part(value: str, encoded: str) -> None:
    assert encode_segment(value) == encoded
    path = fill_path(_PROJECT_REPOSITORIES_PATH, {"project_name": encode_segment(value)})
    assert path == f"/api/v2.0/projects/{encoded}/repositories"


def test_long_repository_name_made_of_short_parts_is_refused() -> None:
    value = "a/" * (MAX_SEGMENT_LENGTH // 2) + "a"
    with pytest.raises(UnsafePathSegmentError) as info:
        encode_segment(value, nested=True)
    assert info.value.reason == "too_long"


def test_repository_name_at_the_length_limit_is_kept() -> None:
    value = "a/" * (MAX_SEGMENT_LENGTH // 2 - 1) + "aa"
    assert len(value) == MAX_SEGMENT_LENGTH
    assert encode_segment(value, nested=True) == value.replace("/", "%2F")


@pytest.mark.parametrize(
    ("value", "encoded"),
    [("nginx", "nginx"), ("team/nginx", "team%2Fnginx"), ("a/b.c/d", "a%2Fb.c%2Fd")],
)
def test_repository_name_may_hold_slashes(value: str, encoded: str) -> None:
    assert encode_segment(value, nested=True) == encoded


@pytest.mark.parametrize(
    "value", ["", ".", "..", "a/b", "a\\b", "a?b", "a#b", "..;x", "a b", "a\tb", "a\x00b"]
)
def test_fill_path_refuses_values_given_without_encoding(value: str) -> None:
    with pytest.raises(UnsafePathSegmentError):
        fill_path(_PROJECT_REPOSITORIES_PATH, {"project_name": value})


def test_error_message_holds_no_value_from_the_call() -> None:
    with pytest.raises(UnsafePathSegmentError) as info:
        encode_segment(f"{_SECRET}/../x", nested=True)
    assert _SECRET not in str(info.value)


def test_fill_path_still_refuses_a_missing_placeholder() -> None:
    with pytest.raises(ValueError, match="placeholders"):
        fill_path(_ARTIFACT_PATH, {"project_name": "p", "repository_name": "r"})


# ---------------------------------------------------------------------------
# Handlers: a bad value sends nothing
# ---------------------------------------------------------------------------

_BAD_CALLS: list[tuple[Any, dict[str, Any]]] = [
    (harbor_repository_list_impl, {"project_name": ".."}),
    (harbor_repository_list_impl, {"project_name": "%2e%2e"}),
    (harbor_project_info_impl, {"project_name": "."}),
    (harbor_repository_info_impl, {"project_name": "p", "repository_name": "../../robots"}),
    (harbor_repository_info_impl, {"project_name": "p", "repository_name": "a%2F..%2Fb"}),
    (harbor_artifact_list_impl, {"project_name": "..", "repository_name": "r"}),
    (harbor_artifact_list_impl, {"project_name": "p", "repository_name": "r/.."}),
    (
        harbor_artifact_info_impl,
        {"project_name": "p", "repository_name": "r", "reference": ".."},
    ),
    (
        harbor_artifact_info_impl,
        {"project_name": "p", "repository_name": "r", "reference": "a/b"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("impl", "params"), _BAD_CALLS)
async def test_typed_read_with_bad_path_value_sends_nothing(
    impl: Any, params: dict[str, Any]
) -> None:
    connector = HarborConnector()
    with respx.mock(assert_all_mocked=False) as mock:
        with pytest.raises(UnsafePathSegmentError):
            await impl(connector, _operator(), _TARGET_A, params)
        assert mock.calls.call_count == 0
    await connector.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("project_summary", {"project_name": ".."}),
        (
            "artifact_vulnerabilities",
            {"project_name": "p", "repository_name": "..", "reference": "latest"},
        ),
        (
            "artifact_copy",
            {"project": "..", "repository": "nginx", "from": f"cache/nginx@sha256:{'a' * 64}"},
        ),
        ("artifact_copy", {"project": "apps", "repository": "nginx", "from": "../x/nginx:1"}),
        ("artifact_copy", {"project": "apps", "repository": "nginx", "from": "cache/nginx:.."}),
        # Tag mode reads the source first: a bad target must still stop it.
        ("artifact_copy", {"project": "..", "repository": "nginx", "from": "cache/nginx:1.27"}),
        ("artifact_copy", {"project": "apps", "repository": "../x", "from": "cache/nginx:1.27"}),
        # Digest mode reads no source: the source parts must still be checked.
        (
            "artifact_copy",
            {"project": "apps", "repository": "nginx", "from": f"../x/img@sha256:{'a' * 64}"},
        ),
        (
            "artifact_copy",
            {"project": "apps", "repository": "nginx", "from": f"%2e%2e/img@sha256:{'a' * 64}"},
        ),
        (
            "artifact_copy",
            {"project": "apps", "repository": "nginx", "from": f"cache/a/../b@sha256:{'a' * 64}"},
        ),
    ],
)
async def test_connector_op_with_bad_path_value_sends_nothing(
    method: str, params: dict[str, Any], _settings_env: Any
) -> None:
    kv = _settings_env.secrets.kv.v2
    connector = HarborConnector()
    with respx.mock(assert_all_mocked=False) as mock:
        with pytest.raises(UnsafePathSegmentError):
            await getattr(connector, method)(_operator(), _TARGET_A, params)
        assert mock.calls.call_count == 0
    assert kv.read_calls == []
    await connector.aclose()


@pytest.mark.asyncio
async def test_second_tenant_bad_value_sends_nothing_and_first_tenant_reads_its_own_target() -> (
    None
):
    connector = HarborConnector()
    url = "https://harbor-a.test.invalid/api/v2.0/projects/team-a/repositories"
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(url).mock(
            return_value=respx.MockResponse(200, json=[{"name": "team-a/nginx"}])
        )
        with pytest.raises(UnsafePathSegmentError):
            await harbor_repository_list_impl(
                connector, _operator(_TENANT_B), _TARGET_B, {"project_name": ".."}
            )
        rows = await harbor_repository_list_impl(
            connector, _operator(_TENANT_A), _TARGET_A, {"project_name": "team-a"}
        )
        assert route.call_count == 1
        assert [call.request.url.host for call in mock.calls] == ["harbor-a.test.invalid"]
    assert rows == [{"name": "team-a/nginx"}]
    await connector.aclose()
