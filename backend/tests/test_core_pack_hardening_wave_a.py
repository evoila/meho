# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Built-in connectors read lists to the end, flag cut lists, and fail on odd answers.

* Harbor ``project`` / ``repository`` / ``artifact`` / ``robot`` lists read
  every page when the call names no ``page`` (Harbor's own first page holds
  only 10 rows). More than 50 pages, or an answer that is not a list of
  objects, raises with a fixed text.
* ``harbor.quota.list`` raises on a wrong-shaped answer and says
  ``complete: false`` when its page is full.
* ``k8s.event.list`` says ``complete: false`` when the API holds more events
  than it reads, or when ``limit`` leaves events out.
* ``proxmox.task.status`` takes ``node`` and ``upid`` as one path part each
  and raises when the answer has no status. ``proxmox.about`` gives
  ``nodes: None`` (unknown), not ``[]``, for a wrong-shaped node answer.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import jsonschema
import pytest
import respx
from kubernetes_asyncio.client import (
    CoreV1Event,
    V1ListMeta,
    V1ObjectMeta,
    V1ObjectReference,
)

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.harbor import HarborConnector
from meho_backplane.connectors.harbor.answer import (
    MAX_PAGES,
    HarborAnswerError,
    checked_rows,
)
from meho_backplane.connectors.harbor.typed_reads import (
    harbor_artifact_list_impl,
    harbor_project_list_impl,
    harbor_repository_list_impl,
    harbor_robot_list_impl,
)
from meho_backplane.connectors.kubernetes import KubernetesConnector
from meho_backplane.connectors.kubernetes.ops_events import (
    K8S_EVENT_LIST_RESPONSE_SCHEMA,
    MAX_EVENT_LIMIT,
)
from meho_backplane.connectors.proxmox.connector import (
    ProxmoxAnswerError,
    ProxmoxConnector,
    _node_status_list,
)
from meho_backplane.connectors.proxmox.ops import (
    PROXMOX_READ_OPS,
    ProxmoxPathError,
    validate_api_path,
)
from meho_backplane.connectors.schemas import AuthModel
from meho_backplane.settings import get_settings

from ._vault_fakes import install_fake_client

_SECRET = "p4ss-made-up-wave-a-secret"
_TENANT_A = UUID("00000000-0000-0000-0000-0000000000a1")
_TENANT_B = UUID("00000000-0000-0000-0000-0000000000b2")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    install_fake_client(monkeypatch, secret={"username": "svc-harbor", "password": _SECRET})
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator(tenant_id: UUID = _TENANT_A) -> Operator:
    return Operator(
        sub="op-wave-a",
        name="Wave A Operator",
        email=None,
        raw_jwt="op.wave-a.jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


# ---------------------------------------------------------------------------
# Harbor: read lists to the last page
# ---------------------------------------------------------------------------


@dataclass
class _HarborTarget:
    name: str
    host: str
    tenant_id: UUID = _TENANT_A
    port: int | None = 443
    secret_ref: str = "targets/harbor/harbor"
    auth_model: str | None = AuthModel.SHARED_SERVICE_ACCOUNT.value
    id: UUID = field(default_factory=uuid4)


_HARBOR = _HarborTarget(name="harbor", host="harbor-a.test.invalid")


class _PagedHarbor(HarborConnector):
    """Answers each list read from *pages*; records the query of each read."""

    def __init__(self, pages: list[Any]) -> None:
        super().__init__()
        self.pages = pages
        self.queries: list[dict[str, Any]] = []

    async def _get_json(self, target: Any, path: str, **kwargs: Any) -> Any:
        del target, path
        self.queries.append(dict(kwargs.get("params") or {}))
        return self.pages[len(self.queries) - 1]


def _rows(count: int, start: int = 0) -> list[dict[str, Any]]:
    return [{"name": f"row-{n}"} for n in range(start, start + count)]


_LIST_READS = [
    (harbor_project_list_impl, {}),
    (harbor_repository_list_impl, {"project_name": "team"}),
    (harbor_artifact_list_impl, {"project_name": "team", "repository_name": "nginx"}),
    (harbor_robot_list_impl, {}),
]
_LIST_IDS = ["project", "repository", "artifact", "robot"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("impl", "params"), _LIST_READS, ids=_LIST_IDS)
async def test_harbor_list_with_no_page_reads_every_page(impl: Any, params: dict[str, Any]) -> None:
    connector = _PagedHarbor([_rows(100), _rows(100, 100), _rows(7, 200)])
    rows = await impl(connector, _operator(), _HARBOR, params)
    assert rows == _rows(207)
    assert [(q["page"], q["page_size"]) for q in connector.queries] == [
        (1, 100),
        (2, 100),
        (3, 100),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("impl", "params"), _LIST_READS, ids=_LIST_IDS)
async def test_harbor_list_with_a_page_reads_only_that_page(
    impl: Any, params: dict[str, Any]
) -> None:
    connector = _PagedHarbor([_rows(10)])
    rows = await impl(connector, _operator(), _HARBOR, {**params, "page": 3, "page_size": 10})
    assert rows == _rows(10)
    assert connector.queries == [{"page": 3, "page_size": 10}]


@pytest.mark.asyncio
async def test_harbor_list_keeps_the_callers_page_size_and_filters() -> None:
    connector = _PagedHarbor([_rows(5), _rows(2, 5)])
    rows = await harbor_project_list_impl(
        connector, _operator(), _HARBOR, {"page_size": 5, "q": "name=~team", "public": False}
    )
    assert len(rows) == 7
    assert connector.queries == [
        {"q": "name=~team", "public": False, "page": 1, "page_size": 5},
        {"q": "name=~team", "public": False, "page": 2, "page_size": 5},
    ]


@pytest.mark.asyncio
async def test_harbor_list_of_exactly_one_full_page_reads_an_empty_second_page() -> None:
    connector = _PagedHarbor([_rows(100), []])
    rows = await harbor_robot_list_impl(connector, _operator(), _HARBOR, {})
    assert rows == _rows(100)
    assert len(connector.queries) == 2


@pytest.mark.asyncio
async def test_harbor_empty_list_is_an_empty_list() -> None:
    connector = _PagedHarbor([[]])
    assert await harbor_project_list_impl(connector, _operator(), _HARBOR, {}) == []


@pytest.mark.asyncio
async def test_harbor_list_with_more_than_the_page_cap_fails() -> None:
    connector = _PagedHarbor([_rows(100)] * (MAX_PAGES + 1))
    with pytest.raises(HarborAnswerError, match="more than 50 pages"):
        await harbor_project_list_impl(connector, _operator(), _HARBOR, {})
    assert len(connector.queries) == MAX_PAGES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [None, {}, {"items": []}, "rows", 0, [1, 2], [{"name": "a"}, None], [[]]],
    ids=["none", "empty-object", "envelope", "text", "zero", "ints", "null-row", "nested"],
)
async def test_harbor_list_answer_in_the_wrong_shape_fails(answer: Any) -> None:
    connector = _PagedHarbor([answer])
    with pytest.raises(HarborAnswerError):
        await harbor_repository_list_impl(connector, _operator(), _HARBOR, {"project_name": "team"})


@pytest.mark.asyncio
async def test_harbor_wrong_shape_on_a_later_page_fails_the_whole_read() -> None:
    connector = _PagedHarbor([_rows(100), {"errors": [{"message": _SECRET}]}])
    with pytest.raises(HarborAnswerError) as info:
        await harbor_project_list_impl(connector, _operator(), _HARBOR, {})
    assert _SECRET not in str(info.value)
    assert _SECRET not in repr(info.value)


def test_checked_rows_error_text_holds_no_answer_text() -> None:
    with pytest.raises(HarborAnswerError) as info:
        checked_rows({"token": _SECRET}, "robot.list")
    assert (
        str(info.value)
        == "harbor robot.list answer is not a list of objects; the answer is not used"
    )


@pytest.mark.asyncio
async def test_harbor_second_tenant_reads_every_page_from_its_own_target() -> None:
    target_a = _HarborTarget(name="harbor", host="harbor-a.test.invalid", tenant_id=_TENANT_A)
    target_b = _HarborTarget(name="harbor", host="harbor-b.test.invalid", tenant_id=_TENANT_B)
    connector = HarborConnector()
    with respx.mock(assert_all_called=True) as mock:
        route_a = mock.get("https://harbor-a.test.invalid/api/v2.0/projects").mock(
            side_effect=[
                respx.MockResponse(200, json=_rows(100)),
                respx.MockResponse(200, json=_rows(1, 100)),
            ]
        )
        route_b = mock.get("https://harbor-b.test.invalid/api/v2.0/projects").mock(
            return_value=respx.MockResponse(200, json=[{"name": "team-b"}])
        )
        rows_b = await harbor_project_list_impl(connector, _operator(_TENANT_B), target_b, {})
        rows_a = await harbor_project_list_impl(connector, _operator(_TENANT_A), target_a, {})
        hosts = [call.request.url.host for call in mock.calls]
        pages_a = [call.request.url.params["page"] for call in route_a.calls]
    assert rows_b == [{"name": "team-b"}]
    assert len(rows_a) == 101
    assert route_b.call_count == 1
    assert hosts == ["harbor-b.test.invalid", "harbor-a.test.invalid", "harbor-a.test.invalid"]
    assert pages_a == ["1", "2"]
    await connector.aclose()


# ---------------------------------------------------------------------------
# Harbor quota list
# ---------------------------------------------------------------------------


def _quota(n: int) -> dict[str, Any]:
    return {"id": n, "ref": {"name": f"p{n}"}, "hard": {"storage": -1}, "used": {"storage": n}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page_size", "count", "complete"),
    [(50, 49, True), (50, 50, False), (10, 10, False), (10, 0, True)],
)
async def test_harbor_quota_list_flags_a_full_page(
    page_size: int, count: int, complete: bool
) -> None:
    connector = _PagedHarbor([[_quota(n) for n in range(count)]])
    params = {} if page_size == 50 else {"page_size": page_size}
    result = await connector.quota_list(_operator(), _HARBOR, params)
    assert len(result["quotas"]) == count
    assert result["complete"] is complete


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, {}, {"quotas": []}, "x", [_quota(1), "x"]])
async def test_harbor_quota_list_answer_in_the_wrong_shape_fails(answer: Any) -> None:
    connector = _PagedHarbor([answer])
    with pytest.raises(HarborAnswerError):
        await connector.quota_list(_operator(), _HARBOR, {})


# ---------------------------------------------------------------------------
# k8s.event.list
# ---------------------------------------------------------------------------


@dataclass
class _K8sTarget:
    name: str = "k8s"
    host: str = "k8s.test"
    port: int = 6443
    secret_ref: str = "k8s/k8s"
    id: UUID = field(default_factory=uuid4)
    tenant_id: UUID = _TENANT_A


def _k8s_connector() -> KubernetesConnector:
    async def _loader(_target: Any, _operator: Operator) -> dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "Config",
            "current-context": "default",
            "contexts": [{"name": "default", "context": {"cluster": "c1", "user": "u1"}}],
            "clusters": [{"name": "c1", "cluster": {"server": "https://k8s.test:6443"}}],
            "users": [{"name": "u1", "user": {"token": "stub-token"}}],
        }

    return KubernetesConnector(kubeconfig_loader=_loader)


def _events(count: int) -> list[CoreV1Event]:
    now = datetime.now(UTC)
    return [
        CoreV1Event(
            metadata=V1ObjectMeta(name=f"evt-{n}", namespace="team"),
            involved_object=V1ObjectReference(kind="Pod", name=f"pod-{n}", namespace="team"),
            last_timestamp=now - timedelta(seconds=n),
        )
        for n in range(count)
    ]


async def _event_list(
    items: list[CoreV1Event], params: dict[str, Any], continue_token: str | None = None
) -> tuple[dict[str, Any], AsyncMock]:
    resp = MagicMock()
    resp.items = items
    resp.metadata = V1ListMeta(_continue=continue_token)
    connector = _k8s_connector()
    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch("meho_backplane.connectors.kubernetes.connector.client.CoreV1Api") as core_v1_cls,
    ):
        list_call = AsyncMock(return_value=resp)
        core_v1_cls.return_value.list_namespaced_event = list_call
        result = await connector.k8s_event_list(
            _operator(), _K8sTarget(), {"namespace": "team", **params}
        )
    return result, list_call


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "limit", "complete"),
    [(0, 50, True), (49, 50, True), (50, 50, True), (51, 50, False), (120, 50, False)],
)
async def test_k8s_event_list_flags_events_that_limit_leaves_out(
    count: int, limit: int, complete: bool
) -> None:
    result, _ = await _event_list(_events(count), {"limit": limit})
    assert result["complete"] is complete
    assert result["total"] == min(count, limit)
    jsonschema.validate(result, K8S_EVENT_LIST_RESPONSE_SCHEMA)


@pytest.mark.asyncio
async def test_k8s_event_list_flags_events_past_the_read_cap() -> None:
    # The API holds more than MAX_EVENT_LIMIT events: it sends a continue
    # token, and the newest events may be among the ones not read.
    result, list_call = await _event_list(
        _events(10), {"limit": MAX_EVENT_LIMIT}, continue_token="more"
    )
    assert result["complete"] is False
    assert list_call.await_args.kwargs["limit"] == MAX_EVENT_LIMIT


@pytest.mark.asyncio
async def test_k8s_event_list_empty_continue_token_is_complete() -> None:
    result, _ = await _event_list(_events(3), {}, continue_token="")
    assert result["complete"] is True


# ---------------------------------------------------------------------------
# Proxmox
# ---------------------------------------------------------------------------


class _RecordingProxmox(ProxmoxConnector):
    """Answers every read with *answer*; records the paths; no wire."""

    def __init__(self, answer: Any) -> None:
        super().__init__()
        self.answer = answer
        self.paths: list[str] = []

    async def _get_json(self, target: Any, path: str, **kwargs: Any) -> Any:
        del target, kwargs
        self.paths.append(path)
        return self.answer


_UPID = "UPID:pve:0001A2B3:0C4D5E6F:6750A1B2:qmstop:100:root@pam:"
_TASK_SCHEMA = next(op for op in PROXMOX_READ_OPS if op.op_id == "proxmox.task.status")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node", "upid"),
    [
        ("pve/qemu/100", _UPID),
        ("pve", "x/../../version"),
        ("pve", "a/b"),
        (".", _UPID),
        ("..", _UPID),
        ("pve", "."),
        ("pve", ".."),
        ("", _UPID),
        ("pve", ""),
    ],
)
async def test_proxmox_task_status_refuses_a_value_that_is_not_one_path_part(
    node: str, upid: str
) -> None:
    connector = _RecordingProxmox({"data": {"status": "stopped"}})
    with pytest.raises(ProxmoxPathError):
        await connector.task_status(object(), object(), {"node": node, "upid": upid})
    assert connector.paths == []
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"node": node, "upid": upid}, _TASK_SCHEMA.parameter_schema)


_UPID_START = "UPID:pve:0001A2B3:0C4D5E6F:6750A1B2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "upid",
    [
        f"{_UPID_START}:qmstart:100:root@pam:",
        f"{_UPID_START}:qmstart:100:root@pam!ci:",
        f"{_UPID_START}:vzdump:100:ops.bot@corp-ad.example!deploy_key-1.b:",
        # A task with no worker id, and a node that is up for over 497 days.
        f"{_UPID_START}:aptupdate::root@pam!ci:",
        "UPID:pve-01:0001a2b3:10C4D5E6F:6750a1b2:qmclone:100:root@pam!ci:",
    ],
)
async def test_proxmox_task_status_takes_the_upid_of_a_person_and_of_an_api_token(
    upid: str,
) -> None:
    connector = _RecordingProxmox({"data": {"status": "stopped", "exitstatus": "OK"}})
    params = {"node": "pve", "upid": upid}
    jsonschema.validate(params, _TASK_SCHEMA.parameter_schema)
    assert (await connector.task_status(object(), object(), params))["exitstatus"] == "OK"
    assert connector.paths == [f"/api2/json/nodes/pve/tasks/{upid}/status"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "upid",
    [
        # Not a UPID, or not a whole one.
        "UPID",
        "100",
        "UPID:pve:0001:qmstop:100:root@pam:",
        _UPID.removesuffix(":"),
        f"{_UPID}extra",
        _UPID.lower(),
        f"x{_UPID}",
        "UPID::0001A2B3:0C4D5E6F:6750A1B2:qmstop:100:root@pam:",
        "UPID:pve:0001A2BG:0C4D5E6F:6750A1B2:qmstop:100:root@pam:",
        "UPID:pve:0001A2B3:0C4D5E6F:6750A1B2::100:root@pam:",
        # A user that is not name@realm or name@realm!tokenid.
        f"{_UPID_START}:qmstop:100::",
        f"{_UPID_START}:qmstop:100:root:",
        f"{_UPID_START}:qmstop:100:root!ci:",
        f"{_UPID_START}:qmstop:100:!ci:",
        f"{_UPID_START}:qmstop:100:root@pam!:",
        f"{_UPID_START}:qmstop:100:root@pam!ci!two:",
        f"{_UPID_START}:qmstop:100:root!ci@pam:",
        # A "!" outside the user field.
        "UPID:pve!x:0001A2B3:0C4D5E6F:6750A1B2:qmstop:100:root@pam:",
        f"{_UPID_START}:qm!stop:100:root@pam:",
        f"{_UPID_START}:qmstop:1!00:root@pam:",
        # Another path, a second URL part, whitespace, or a control character.
        f"{_UPID_START}:qmstop:100:root@pam!../../version:",
        f"{_UPID_START}:qmstop:100:root@pam!a..b:",
        f"{_UPID_START}:qmstop:..:root@pam!ci:",
        f"{_UPID_START}:qmstop:100:root@pam!ci/log:",
        f"{_UPID_START}:qmstop:100:root@pam!ci%2Flog:",
        f"{_UPID_START}:qmstop:100:root@pam!ci\\log:",
        f"{_UPID_START}:qmstop:100:root@pam!ci?a=1:",
        f"{_UPID_START}:qmstop:100:root@pam!ci#a:",
        f"{_UPID_START}:qmstop:100:root@pam!c i:",
        f" {_UPID}",
        f"{_UPID}\n",
        f"{_UPID_START}:qmstop:100:root@pam!ci\r\nX-Made-Up: 1:",
        f"{_UPID_START}:qmstop:100:root@pam!ci\x00:",
        f"{_UPID_START}:qmstop:100:root@pam!c\u0456:",
    ],
)
async def test_proxmox_task_status_refuses_a_value_that_is_not_a_upid(upid: str) -> None:
    connector = _RecordingProxmox({"data": {"status": "stopped"}})
    params = {"node": "pve", "upid": upid}
    with pytest.raises(ProxmoxPathError):
        await connector.task_status(object(), object(), params)
    assert connector.paths == []
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(params, _TASK_SCHEMA.parameter_schema)


@pytest.mark.asyncio
@pytest.mark.parametrize("upid", [None, 100, True, ["x"], {"upid": "x"}])
async def test_proxmox_task_status_refuses_a_upid_of_another_type(upid: Any) -> None:
    connector = _RecordingProxmox({"data": {"status": "stopped"}})
    params = {"node": "pve", "upid": upid}
    with pytest.raises(ProxmoxPathError):
        await connector.task_status(object(), object(), params)
    assert connector.paths == []
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(params, _TASK_SCHEMA.parameter_schema)


@pytest.mark.asyncio
async def test_proxmox_task_status_does_not_repeat_a_pasted_token_secret() -> None:
    made_up = "made-up-token-secret-0123"
    connector = _RecordingProxmox({"data": {"status": "stopped"}})
    with pytest.raises(ProxmoxPathError) as caught:
        await connector.task_status(
            object(), object(), {"node": "pve", "upid": f"root@pam!ci={made_up}"}
        )
    assert made_up not in str(caught.value)


@pytest.mark.parametrize(
    "path",
    ["access/users/root@pam!ci", f"nodes/pve/tasks/{_UPID_START}:qmstop:100:root@pam!ci:/log"],
)
def test_proxmox_passthrough_paths_still_refuse_an_exclamation_mark(path: str) -> None:
    with pytest.raises(ProxmoxPathError):
        validate_api_path(path)


@pytest.mark.asyncio
async def test_proxmox_task_status_reads_one_task() -> None:
    connector = _RecordingProxmox(
        {"data": {"upid": _UPID, "status": "stopped", "exitstatus": "OK"}}
    )
    result = await connector.task_status(object(), object(), {"node": "pve-1.node", "upid": _UPID})
    assert result["status"] == "stopped"
    assert result["timed_out"] is False
    assert connector.paths == [f"/api2/json/nodes/pve-1.node/tasks/{_UPID}/status"]
    jsonschema.validate({"node": "pve-1.node", "upid": _UPID}, _TASK_SCHEMA.parameter_schema)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [None, {}, {"data": None}, {"data": {}}, {"data": {"status": None}}, {"data": []}, [1]],
    ids=["none", "empty", "null-data", "no-status", "null-status", "list-data", "list"],
)
@pytest.mark.parametrize("wait", [False, True])
async def test_proxmox_task_status_with_no_status_fails(answer: Any, wait: bool) -> None:
    connector = _RecordingProxmox(answer)
    with pytest.raises(ProxmoxAnswerError):
        await connector.task_status(
            object(), object(), {"node": "pve", "upid": _UPID, "wait": wait}
        )
    assert len(connector.paths) == 1


@pytest.mark.parametrize(
    "payload",
    [None, {}, {"data": None}, {"data": {}}, {"data": "x"}, {"data": [{"node": "a"}, "b"]}],
)
def test_proxmox_node_list_in_the_wrong_shape_is_unknown(payload: Any) -> None:
    assert _node_status_list(payload) is None


def test_proxmox_node_list_reads_good_and_empty_answers() -> None:
    assert _node_status_list({"data": []}) == []
    assert _node_status_list({"data": [{"node": "pve", "status": "online", "cpu": 0.1}]}) == [
        {"node": "pve", "status": "online"}
    ]
