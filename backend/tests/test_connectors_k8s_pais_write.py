# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for the changes of AI model endpoints (``k8s.pais.model_endpoint.*``).

The fake Supervisor keeps the objects and does what an API server does with a
write: it refuses an old ``resourceVersion``, applies a JSON merge patch and
counts ``generation`` up. The real Kubernetes client builds every request. All
names are made up.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import jsonschema
import pytest
from kubernetes_asyncio import client

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.connectors.kubernetes import KUBERNETES_OPS, KubernetesConnector
from meho_backplane.connectors.kubernetes._pais_changes import PaisChangeError
from meho_backplane.connectors.kubernetes._vks_api import (
    VksAnswerError,
    VksNameError,
    VksNotServedError,
)
from meho_backplane.connectors.kubernetes.ops_pais import model_endpoint_row
from meho_backplane.connectors.kubernetes.ops_pais_write import (
    DELETE_OP_ID,
    OPS,
    SET_OP_ID,
)
from meho_backplane.connectors.registry import (
    clear_registry,
    register_connector,
    register_connector_v2,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._preview import PreviewContext, build_proposed_effect
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations._validate import validate_params
from meho_backplane.operations.approval_queue import composite_resume_binding
from tests.test_connectors_k8s_pais import _SECRET, _SERVED, _endpoint
from tests.test_connectors_k8s_vks import (
    _FakeSupervisor,
    _operator,
    _required_settings_env,  # noqa: F401 -- the settings every test here needs
    _Target,
)

_WHERE = {"namespace": "team-a", "name": "demo-chat"}
_NEW = {
    **_WHERE,
    "model": "registry.test.invalid/models/demo:2",
    "model_id": "demo-chat-model",
    "model_type": "Completions",
    "engine": "vLLM",
    "vm_class": "gpu-large",
    "storage_class": "gold",
}
_OP = {op.op_id: op for op in KUBERNETES_OPS}
_BOTH_CALLS = [(SET_OP_ID, {**_WHERE, "replicas": 3}), (DELETE_OP_ID, dict(_WHERE))]
_both = pytest.mark.parametrize(("op_id", "params"), _BOTH_CALLS)


def _stored(**more: Any) -> dict[str, Any]:
    return _endpoint(uid="uid-1", resourceVersion="10", **more)


def _merge(old: Any, patch_: Any) -> Any:
    """JSON merge patch (RFC 7386)."""
    if not isinstance(patch_, dict):
        return patch_
    out = dict(old) if isinstance(old, dict) else {}
    for key, value in patch_.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = _merge(out.get(key), value)
    return out


class _Supervisor(_FakeSupervisor):
    """The fake Supervisor of the reads, which also takes writes."""

    def __init__(self, *items: dict[str, Any], plural: str = "modelendpoints", **more: Any) -> None:
        super().__init__(_SERVED, {plural: copy.deepcopy(list(items))}, **more)
        self.plural = plural
        self.writes: list[tuple[str, str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        #: Runs before each write, like another writer that is faster.
        self.before_write: Callable[[], None] = lambda: None
        #: Raised by, or given as the answer of, each write.
        self.write_answer: Any = None

    @property
    def items(self) -> list[dict[str, Any]]:
        return self.objects[self.plural]

    async def call_api(self, resource_path: str, method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "GET":
            return await super().call_api(resource_path, method, *args, **kwargs)
        path_params, query, headers = args[0], dict(args[1]), args[2]
        body = self.sanitize_for_serialization(kwargs["body"])
        self.before_write()
        self.writes.append((method, resource_path.format(**path_params), body))
        self.sent.append({"query": query, "headers": headers})
        if isinstance(self.write_answer, Exception):
            raise self.write_answer
        answer = getattr(self, f"_{method.lower()}")(path_params, body)
        return answer if self.write_answer is None else self.write_answer

    def _find(self, path: dict[str, Any], name: str) -> dict[str, Any] | None:
        for item in self.items:
            if (item["metadata"]["namespace"], item["metadata"]["name"]) == (
                path["namespace"],
                name,
            ):
                return item
        return None

    def _post(self, path: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        if self._find(path, body["metadata"]["name"]):
            raise client.ApiException(status=409, reason="AlreadyExists")
        new = copy.deepcopy(body)
        new["metadata"].update(uid="uid-new", resourceVersion="1", generation=1)
        self.items.append(new)
        return new

    def _patch(self, path: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        item = self._existing(path, body["metadata"]["resourceVersion"])
        item["spec"] = _merge(item["spec"], body["spec"])
        item["metadata"]["generation"] += 1
        item["metadata"]["resourceVersion"] += "1"
        return item

    def _delete(self, path: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        item = self._existing(path, body["preconditions"]["resourceVersion"])
        assert body["preconditions"]["uid"] == item["metadata"]["uid"]
        self.items.remove(item)
        return {"kind": "Status", "status": "Success"}

    def _existing(self, path: dict[str, Any], version: str) -> dict[str, Any]:
        item = self._find(path, path["name"])
        if item is None:
            raise client.ApiException(status=404, reason="Not Found")
        if item["metadata"]["resourceVersion"] != version:
            raise client.ApiException(status=409, reason="Conflict")
        return item


async def _run(
    api: _Supervisor, op_id: str, params: dict[str, Any], *, tenant: int = 1
) -> dict[str, Any]:
    """Check the input like the dispatcher, run the operation, check its answer."""
    op = _OP[op_id]
    assert validate_params(op.parameter_schema, params) == []
    connector, target = KubernetesConnector(), _Target(tenant_id=UUID(int=tenant))
    clients = AsyncMock(return_value=api)
    with patch.object(connector, "_get_api_client", clients):
        answer: dict[str, Any] = await getattr(connector, op.handler_attr)(
            _operator(UUID(int=tenant)), target, params
        )
    asked_target, asked_operator = clients.await_args.args  # type: ignore[union-attr]
    assert (asked_target, asked_operator.tenant_id) == (target, UUID(int=tenant))
    jsonschema.validate(answer, op.response_schema)
    return answer


async def _card(api: _Supervisor, op_id: str, params: dict[str, Any]) -> dict[str, Any]:
    """What the approval request stores for the call."""
    connector = KubernetesConnector()
    ctx = PreviewContext(
        descriptor=_OP[op_id],  # type: ignore[arg-type]
        connector_instance=connector,
        operator=_operator(),
        target=_Target(),
        params=params,
        connector_id="k8s-1.x",
    )
    with patch.object(connector, "_get_api_client", AsyncMock(return_value=api)):
        effect = await build_proposed_effect(ctx)
    assert effect is not None
    return effect


async def _approved(
    api: _Supervisor, op_id: str, params: dict[str, Any], card: dict[str, Any]
) -> dict[str, Any]:
    with composite_resume_binding(
        subop_op_id=op_id, subop_params_hash="h", resume_parent=None, proposed_effect=card
    ):
        return await _run(api, op_id, params)


def test_levels_and_approval() -> None:
    levels = {SET_OP_ID: "dangerous", DELETE_OP_ID: "destructive"}
    assert {op.op_id for op in OPS} == set(levels)
    for op_id, level in levels.items():
        op = _OP[op_id]
        assert (op.group_key, op.safety_level, op.requires_approval) == ("pais", level, True)


# ---------------------------------------------------------------------------
# set
# ---------------------------------------------------------------------------


async def test_create_sends_the_vendor_fields() -> None:
    api = _Supervisor()
    answer = await _run(
        api,
        SET_OP_ID,
        {**_NEW, "replicas": 2, "registry_login": "made-up-login", "zone": "zone-1"},
    )
    assert (answer["action"], answer["uid"], answer["generation"]) == ("created", "uid-new", 1)
    [(method, path, body)] = api.writes
    assert method == "POST"
    assert path == "/apis/pais.vmware.com/v1alpha1/namespaces/team-a/modelendpoints"
    assert (body["apiVersion"], body["kind"]) == ("pais.vmware.com/v1alpha1", "ModelEndpoint")
    assert body["metadata"] == _WHERE
    assert body["spec"] == {
        "model": {
            "ociRef": "registry.test.invalid/models/demo:2",
            "pullSecrets": [{"name": "made-up-login"}],
        },
        "routingName": "demo-chat-model",
        "type": "Completions",
        "engine": "vLLM",
        "replicas": 2,
        "virtualMachineClassName": "gpu-large",
        "storageClassName": "gold",
        "failureDomain": "zone-1",
    }
    # A field the target does not know must be an error, not silently dropped.
    assert api.sent[0]["query"] == {"fieldManager": "meho", "fieldValidation": "Strict"}


async def test_create_leaves_out_what_is_null() -> None:
    api = _Supervisor()
    await _run(api, SET_OP_ID, {**_NEW, "zone": None, "registry_login": None})
    spec = api.writes[0][2]["spec"]
    assert "failureDomain" not in spec
    assert spec["model"] == {"ociRef": "registry.test.invalid/models/demo:2"}


@pytest.mark.parametrize("left_out", sorted(set(_NEW) - set(_WHERE)))
async def test_create_names_the_missing_field(left_out: str) -> None:
    api = _Supervisor()
    params = {key: value for key, value in _NEW.items() if key != left_out}
    with pytest.raises(PaisChangeError, match=rf"also needs: {left_out}\."):
        await _run(api, SET_OP_ID, params)
    assert api.writes == []


async def test_a_change_sends_only_what_differs_and_keeps_the_rest() -> None:
    api = _Supervisor(_stored())
    before = copy.deepcopy(api.items[0]["spec"])
    answer = await _run(api, SET_OP_ID, {**_WHERE, "replicas": 5, "engine": "vLLM"})
    assert answer["action"] == "changed"
    assert answer["changes"] == [{"field": "replicas", "from": 2, "to": 5}]
    assert answer["generation"] == 4
    [(method, path, body)] = api.writes
    assert (method, path.rsplit("/", 1)[1]) == ("PATCH", "demo-chat")
    assert body == {"metadata": {"resourceVersion": "10"}, "spec": {"replicas": 5}}
    assert api.sent[0]["headers"]["Content-Type"] == "application/merge-patch+json"
    assert api.items[0]["spec"] == {**before, "replicas": 5}


async def test_a_new_model_keeps_the_registry_login() -> None:
    api = _Supervisor(_stored())
    await _run(api, SET_OP_ID, {**_WHERE, "model": "registry.test.invalid/models/demo:9"})
    assert api.items[0]["spec"]["model"] == {
        "ociRef": "registry.test.invalid/models/demo:9",
        "pullSecrets": [{"name": "made-up-pull-secret"}],
    }


async def test_every_old_value_can_be_set_back() -> None:
    """The ``from`` values of a change are valid input, also "not set"."""
    first = _stored()
    del first["spec"]["failureDomain"]
    del first["spec"]["model"]["pullSecrets"]
    api = _Supervisor(first)
    new = {
        **_NEW,
        "model_id": "other-model",
        "model_type": "Embeddings",
        "engine": "Infinity",
        "replicas": 0,
        "vm_class": "gpu-small",
        "storage_class": "silver",
        "zone": "zone-2",
        "registry_login": "other-login",
    }
    answer = await _run(api, SET_OP_ID, new)
    assert {change["field"] for change in answer["changes"]} == set(new) - set(_WHERE)
    back = {change["field"]: change["from"] for change in answer["changes"]}
    await _run(api, SET_OP_ID, {**_WHERE, **back})
    assert model_endpoint_row(api.items[0]) == {
        **model_endpoint_row(first),
        # The vendor's status is still about the first version.
        "state": "updating",
    }
    assert "failureDomain" not in api.items[0]["spec"]


async def test_the_same_values_again_change_nothing() -> None:
    api = _Supervisor()
    await _run(api, SET_OP_ID, _NEW)
    answer = await _run(api, SET_OP_ID, _NEW)
    assert (answer["action"], answer["changes"], answer["generation"]) == ("unchanged", [], 1)
    assert len(api.writes) == 1


async def test_set_never_shows_the_extra_settings() -> None:
    api = _Supervisor(_stored())
    answer = await _run(api, SET_OP_ID, {**_WHERE, "replicas": 5})
    cards = [await _card(api, *call) for call in _BOTH_CALLS]
    assert _SECRET not in json.dumps([answer, cards])


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------


async def test_delete_removes_exactly_the_object_that_was_read() -> None:
    other = _stored(name="demo-other")
    same_name = _stored(namespace="team-b")
    api = _Supervisor(other, same_name, _stored())
    answer = await _run(api, DELETE_OP_ID, _WHERE)
    assert (answer["uid"], answer["accepted"]) == ("uid-1", True)
    [(method, path, body)] = api.writes
    assert (method, path.rsplit("/", 1)[1]) == ("DELETE", "demo-chat")
    assert body == {"preconditions": {"uid": "uid-1", "resourceVersion": "10"}}
    assert api.items == [other, same_name]


async def test_delete_card_says_what_goes_away() -> None:
    status = {"children": [{"kind": "Cluster", "name": "demo-c1", "apiGroup": "x"}]}
    card = await _card(_Supervisor(_stored(status=status)), DELETE_OP_ID, _WHERE)
    block = card["preview"]["blast_radius"]
    assert block["object"]["uid"] == "uid-1"
    assert block["object"]["generation"] == 3
    assert block["object"]["model"] == "registry.test.invalid/models/demo:1"
    assert block["children"] == [{"kind": "Cluster", "name": "demo-c1"}]
    assert "does not name" not in card["preview"]["warning"]


@pytest.mark.parametrize("status", [{}, {"children": None}, {"children": [{"kind": "y"}]}, "text"])
async def test_delete_card_says_when_the_children_are_not_known(status: Any) -> None:
    card = await _card(_Supervisor(_stored(status=status)), DELETE_OP_ID, _WHERE)
    assert "does not name every object" in card["preview"]["warning"]


# ---------------------------------------------------------------------------
# Both: refusals
# ---------------------------------------------------------------------------


async def test_delete_of_a_missing_endpoint_is_an_error() -> None:
    api = _Supervisor(_stored(namespace="team-b"))
    with pytest.raises(PaisChangeError, match="There is no model endpoint team-a/demo-chat"):
        await _run(api, DELETE_OP_ID, _WHERE)
    assert api.writes == []


@_both
async def test_an_endpoint_that_goes_away_is_left_alone(op_id: str, params: dict[str, Any]) -> None:
    api = _Supervisor(_stored(deletionTimestamp="2026-12-02T09:00:00Z"))
    with pytest.raises(PaisChangeError, match="being deleted"):
        await _run(api, op_id, params)
    assert api.writes == []


@_both
@pytest.mark.parametrize(
    "broken",
    [{"uid": None}, {"uid": ""}, {"resourceVersion": 10}, {"generation": None}],
)
async def test_an_object_without_its_identity_is_an_error(
    op_id: str, params: dict[str, Any], broken: dict[str, Any]
) -> None:
    item = _stored()
    item["metadata"].update(broken)
    api = _Supervisor(item)
    with pytest.raises(VksAnswerError):
        await _run(api, op_id, params)
    assert api.writes == []


async def test_an_object_without_a_spec_is_not_read_as_empty() -> None:
    api = _Supervisor({**_stored(), "spec": None})
    with pytest.raises(VksAnswerError, match="without a spec"):
        await _run(api, SET_OP_ID, {**_WHERE, "replicas": 3})


@_both
async def test_a_target_without_the_kind_is_an_error(op_id: str, params: dict[str, Any]) -> None:
    api = _Supervisor()
    api.served = {}
    with pytest.raises(VksNotServedError, match="Private AI Services is installed"):
        await _run(api, op_id, params)


@_both
@pytest.mark.parametrize("status", [401, 403, 500, 504])
async def test_a_failed_read_sends_no_change(
    op_id: str, params: dict[str, Any], status: int
) -> None:
    api = _Supervisor(
        _stored(), errors={"/modelendpoints/": client.ApiException(status=status, reason="no")}
    )
    with pytest.raises(client.ApiException):
        await _run(api, op_id, params)
    assert api.writes == []


@_both
@pytest.mark.parametrize(
    "error", [client.ApiException(status=s) for s in (403, 404, 422, 500)] + [TimeoutError()]
)
async def test_a_failed_write_is_an_error_and_is_sent_once(
    op_id: str, params: dict[str, Any], error: Exception
) -> None:
    api = _Supervisor(_stored())
    api.write_answer = error
    with pytest.raises(type(error)):
        await _run(api, op_id, params)
    assert len(api.writes) == 1


@pytest.mark.parametrize("answer", ["text", [], {"metadata": None}, {"metadata": {}}])
async def test_a_broken_answer_to_a_change_is_never_a_success(answer: Any) -> None:
    api = _Supervisor(_stored())
    api.write_answer = answer
    with pytest.raises(VksAnswerError, match="may have been made"):
        await _run(api, SET_OP_ID, {**_WHERE, "replicas": 3})


@pytest.mark.parametrize(
    "where",
    [
        {**_WHERE, "namespace": "../kube-system"},
        {**_WHERE, "namespace": "Team"},
        {**_WHERE, "name": "a/b"},
        {**_WHERE, "name": ".."},
    ],
)
@pytest.mark.parametrize("op_id", [SET_OP_ID, DELETE_OP_ID])
async def test_a_bad_name_sends_nothing_to_the_object(op_id: str, where: dict[str, Any]) -> None:
    api = _Supervisor()
    params = {**_NEW, **where} if op_id == SET_OP_ID else where
    with pytest.raises(VksNameError):
        await _run(api, op_id, params)
    assert api.writes == []
    assert not any("modelendpoints" in path for path, _ in api.requests)


@pytest.mark.parametrize(
    "more",
    [
        {},  # Nothing to set.
        {"replicas": -1},
        {"replicas": True},
        {"replicas": "2"},
        {"replicas": None},
        {"engine": "vllm"},
        {"engine": None},
        {"model_type": "Chat"},
        {"model": ""},
        {"model": "https://registry.test.invalid/demo:1"},
        {"model": f"login:{_SECRET}@registry.test.invalid/demo:1"},
        {"model": "registry.test.invalid/demo:1\n"},
        {"zone": ""},
        {"env": {"TOKEN": "x"}},
    ],
)
def test_the_schema_refuses_wrong_input(more: dict[str, Any]) -> None:
    assert validate_params(_OP[SET_OP_ID].parameter_schema, {**_WHERE, **more}) != []


def test_the_schema_takes_a_model_by_digest() -> None:
    model = f"registry.test.invalid:5000/models/demo@sha256:{'0' * 64}"
    assert validate_params(_OP[SET_OP_ID].parameter_schema, {**_WHERE, "model": model}) == []


@_both
async def test_a_second_tenant_uses_its_own_login(op_id: str, params: dict[str, Any]) -> None:
    api = _Supervisor(_stored())
    await _run(api, op_id, params, tenant=2)
    assert len(api.writes) == 1


# ---------------------------------------------------------------------------
# The object changes while the call runs, or while it waits for approval
# ---------------------------------------------------------------------------


@_both
async def test_a_new_status_during_the_call_is_read_again(
    op_id: str, params: dict[str, Any]
) -> None:
    api = _Supervisor(_stored())

    def _new_status() -> None:
        if not api.writes:
            api.items[0]["metadata"]["resourceVersion"] = "11"

    api.before_write = _new_status
    await _run(api, op_id, params)
    assert len(api.writes) == 2


@_both
async def test_an_object_that_never_rests_is_an_error(op_id: str, params: dict[str, Any]) -> None:
    api = _Supervisor(_stored())

    def _always_new() -> None:
        api.items[0]["metadata"]["resourceVersion"] += "1"

    api.before_write = _always_new
    with pytest.raises(PaisChangeError, match="nothing was changed"):
        await _run(api, op_id, params)
    assert len(api.writes) == 5
    assert api.items[0]["spec"]["replicas"] == 2


@_both
async def test_the_approved_run_does_what_the_card_shows(
    op_id: str, params: dict[str, Any]
) -> None:
    api = _Supervisor(_stored())
    card = await _card(api, op_id, params)
    # The vendor's controller writes a new status meanwhile: still the same object.
    api.items[0]["metadata"]["resourceVersion"] = "99"
    await _approved(api, op_id, params, card)
    assert len(api.writes) == 1


@_both
@pytest.mark.parametrize("change", [{"uid": "uid-2"}, {"generation": 4}])
async def test_an_object_that_changed_after_the_approval_is_left_alone(
    op_id: str, params: dict[str, Any], change: dict[str, Any]
) -> None:
    api = _Supervisor(_stored())
    card = await _card(api, op_id, params)
    api.items[0]["metadata"].update(change)
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, op_id, params, card)
    assert api.writes == []


@_both
async def test_an_object_that_changes_during_the_approved_run_is_left_alone(
    op_id: str, params: dict[str, Any]
) -> None:
    api = _Supervisor(_stored())
    card = await _card(api, op_id, params)

    def _new_spec() -> None:
        api.items[0]["metadata"].update(resourceVersion="11", generation=4)

    api.before_write = _new_spec
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, op_id, params, card)
    assert api.items[0]["spec"]["replicas"] == 2


async def test_an_approved_create_does_not_change_an_endpoint_made_meanwhile() -> None:
    api = _Supervisor()
    card = await _card(api, SET_OP_ID, _NEW)
    assert card["preview"]["action"] == "create"
    api.items.append(_stored())
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, SET_OP_ID, _NEW, card)
    assert api.writes == []


async def test_an_approved_create_that_loses_the_race_changes_nothing() -> None:
    api = _Supervisor()
    card = await _card(api, SET_OP_ID, _NEW)
    api.before_write = lambda: api.items.append(_stored()) if not api.items else None
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, SET_OP_ID, _NEW, card)
    assert model_endpoint_row(api.items[0])["model"] == "registry.test.invalid/models/demo:1"


async def test_an_approved_change_does_not_create_an_endpoint_again() -> None:
    api = _Supervisor(_stored())
    card = await _card(api, SET_OP_ID, {**_NEW, "replicas": 3})
    api.items.clear()
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, SET_OP_ID, {**_NEW, "replicas": 3}, card)
    assert api.writes == []


@_both
@pytest.mark.parametrize("card", [{}, {"preview": {}}, {"preview_error": "ApiException"}])
async def test_an_approval_without_a_card_changes_nothing(
    op_id: str, params: dict[str, Any], card: dict[str, Any]
) -> None:
    api = _Supervisor(_stored())
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, op_id, params, card)
    assert api.writes == []


async def test_set_card_shows_old_and_new_and_the_stop() -> None:
    api = _Supervisor(_stored())
    preview = (await _card(api, SET_OP_ID, {**_WHERE, "replicas": 0}))["preview"]
    assert preview["changes"] == [{"field": "replicas", "from": 2, "to": 0}]
    assert preview["effect"].startswith("With 0 replicas")
    unchanged = (await _card(api, SET_OP_ID, {**_WHERE, "replicas": 2}))["preview"]
    assert (unchanged["action"], unchanged["changes"]) == ("none", [])


# ---------------------------------------------------------------------------
# Through the dispatcher
# ---------------------------------------------------------------------------


@pytest.fixture
async def _registered(monkeypatch: pytest.MonkeyPatch) -> Any:
    from meho_backplane.operations import typed_register
    from meho_backplane.operations._handler_resolve import reset_handler_cache

    clear_registry()
    register_connector("k8s", KubernetesConnector)
    register_connector_v2(product="k8s", version="1.x", impl_id="k8s", cls=KubernetesConnector)
    reset_dispatcher_caches()
    reset_handler_cache()
    monkeypatch.setattr(typed_register, "encode_endpoint_text", AsyncMock(return_value=[0.1] * 384))
    await KubernetesConnector.register_operations()
    yield
    reset_dispatcher_caches()
    clear_registry()


@pytest.fixture
def _k8s_target() -> Iterator[Any]:
    target = _Target()
    target.product = "k8s"  # type: ignore[attr-defined]
    target.fingerprint = None  # type: ignore[attr-defined]
    target.preferred_impl_id = None  # type: ignore[attr-defined]
    target.auth_model = "shared_service_account"  # type: ignore[attr-defined]
    target.fqdn = None  # type: ignore[attr-defined]
    yield target


async def _dispatch(
    api: _Supervisor,
    target: Any,
    op_id: str,
    params: dict[str, Any],
    *,
    operator: Operator | None = None,
) -> Any:
    who = operator or _operator()
    call = {
        "operator": who,
        "connector_id": "k8s-1.x",
        "op_id": op_id,
        "target": target,
        "params": params,
    }
    with patch.object(KubernetesConnector, "_get_api_client", AsyncMock(return_value=api)):
        shown = await preview_dispatch(**call) if op_id == DELETE_OP_ID else {}
        return await dispatch(**call, preview_hash=shown.get("preview_hash"))


@_both
async def test_a_call_waits_and_changes_nothing(
    _registered: None, _k8s_target: Any, op_id: str, params: dict[str, Any]
) -> None:
    api = _Supervisor(_stored())
    result = await _dispatch(api, _k8s_target, op_id, params)
    assert result.status == "awaiting_approval", result
    assert api.writes == []
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, UUID(result.extras["approval_request_id"]))
        assert row is not None
        effect = dict(row.proposed_effect)
    # The stored card is what the approved run compares.
    await _approved(api, op_id, params, effect)
    assert len(api.writes) == 1


async def test_a_call_that_can_only_fail_does_not_wait(_registered: None, _k8s_target: Any) -> None:
    no_model = {**_WHERE, "replicas": 1}
    result = await _dispatch(_Supervisor(), _k8s_target, SET_OP_ID, no_model)
    assert result.status == "error", result
    assert "also needs: model" in str(result.error) + json.dumps(result.extras, default=str)
    refused = _Supervisor(errors={"/modelendpoints/": client.ApiException(status=403)})
    result = await _dispatch(refused, _k8s_target, SET_OP_ID, no_model)
    assert result.status == "error", result
    assert "HTTP 403" in str(result.error) + json.dumps(result.extras, default=str)
    result = await _dispatch(_Supervisor(), _k8s_target, DELETE_OP_ID, dict(_WHERE))
    assert result.status == "denied", result
    assert "There is no model endpoint" in str(result.error)


async def test_an_agent_cannot_delete(_registered: None, _k8s_target: Any) -> None:
    agent = _operator().model_copy(update={"principal_kind": PrincipalKind.AGENT})
    api = _Supervisor(_stored())
    result = await _dispatch(api, _k8s_target, DELETE_OP_ID, dict(_WHERE), operator=agent)
    assert result.status == "denied", result
    assert api.writes == []
