# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for the Private AI Services reads (``k8s.pais.*``).

They use the fake Supervisor of the VKS tests, so the real client, paths and
paging run. The objects are written by hand from the vendor's API reference,
with made-up names.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import jsonschema
import pytest
from kubernetes_asyncio import client

from meho_backplane.connectors.kubernetes import KUBERNETES_OPS, KubernetesConnector
from meho_backplane.connectors.kubernetes._vks_api import (
    VksAnswerError,
    VksKind,
    VksNameError,
    VksNotServedError,
)
from meho_backplane.connectors.kubernetes.ops_pais import (
    MODEL_ENDPOINT,
    OPS,
    PAIS_CONFIGURATION,
)
from meho_backplane.connectors.kubernetes.redaction import (
    LAST_APPLIED_ANNOTATION,
    REDACTED_PREFIX,
)
from meho_backplane.flight_recorder import capture
from tests.test_connectors_k8s_vks import (
    _condition,
    _FakeSupervisor,
    _operator,
    _recorded,
    _required_settings_env,  # noqa: F401 -- the settings every test here needs
    _Target,
    _with_manifest_annotation,
    scope,  # noqa: F401 -- records the trace of a call
)

_STATUS = "k8s.pais.status"
_ENDPOINTS = "k8s.pais.model_endpoint.list"
_OP_IDS = (_STATUS, _ENDPOINTS)
_PLURALS = {_STATUS: "paisconfigurations", _ENDPOINTS: "modelendpoints"}
_SERVED = {"pais.vmware.com/v1alpha1": ("paisconfigurations", "modelendpoints")}
_SECRET = "made-up-token-value"
_ALL = {"all_namespaces": True}


def _object(
    spec: dict[str, Any],
    *,
    name: str = "default",
    namespace: str = "team-a",
    status: Any = None,
    **metadata: Any,
) -> dict[str, Any]:
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "generation": 3,
            "creationTimestamp": "2026-12-01T09:00:00Z",
            **metadata,
        },
        "spec": spec,
        "status": {"observedGeneration": 3, "conditions": [_condition("Ready")]}
        if status is None
        else status,
    }


def _configuration(**more: Any) -> dict[str, Any]:
    return _object(
        {
            "defaultStorageClassName": "gold",
            "database": {"username": "made-up-login", "passwordRef": {"name": "db-password"}},
            "runtimeConfig": {"env": [{"name": "TOKEN", "value": _SECRET}]},
            "observability": {"llmTraces": {"endpoint": f"https://u:{_SECRET}@t.test.invalid"}},
        },
        **more,
    )


def _endpoint(name: str = "demo-chat", **more: Any) -> dict[str, Any]:
    return _object(
        {
            "type": "Completions",
            "engine": "vLLM",
            "model": {
                "ociRef": "registry.test.invalid/models/demo:1",
                "pullSecrets": [{"name": "made-up-pull-secret"}],
            },
            "replicas": 2,
            "routingName": "demo-chat-model",
            "virtualMachineClassName": "gpu-large",
            "storageClassName": "gold",
            "failureDomain": "zone-1",
            "inferenceServerCustomization": {
                "cliArgs": ["--api-key", _SECRET],
                "envVars": [{"name": "TOKEN", "value": _SECRET}],
            },
        },
        name=name,
        **more,
    )


async def _run(
    api: _FakeSupervisor, op_id: str, params: dict[str, Any], *, tenant: int = 1
) -> dict[str, Any]:
    """Run one operation, and check its answer against its own response schema."""
    op = next(op for op in OPS if op.op_id == op_id)
    connector = KubernetesConnector()
    target = _Target(tenant_id=UUID(int=tenant))
    clients = AsyncMock(return_value=api)
    with patch.object(connector, "_get_api_client", clients):
        answer: dict[str, Any] = await getattr(connector, op.handler_attr)(
            _operator(UUID(int=tenant)), target, params
        )
    # The login of the caller's own tenant and target, never another one.
    asked_target, asked_operator = clients.await_args.args  # type: ignore[union-attr]
    assert (asked_target, asked_operator.tenant_id) == (target, UUID(int=tenant))
    jsonschema.validate(answer, op.response_schema)
    return answer


def _one(answer: dict[str, Any]) -> dict[str, Any]:
    assert answer["total"] == len(answer["rows"]) == 1
    row: dict[str, Any] = answer["rows"][0]
    return row


def test_both_operations_are_safe_reads_in_the_pais_group() -> None:
    registered = {op.op_id: op for op in KUBERNETES_OPS}
    assert {op.op_id for op in OPS} == set(_OP_IDS)
    for op in OPS:
        assert registered[op.op_id] is op
        assert (op.group_key, op.safety_level, op.requires_approval) == ("pais", "safe", False)


def test_vendor_kinds_are_the_ones_in_the_vendor_reference() -> None:
    """Pinned by hand from the vendor's API reference (3.1.0).

    https://developer.broadcom.com/xapis/vmware-private-ai-service-kubernetes-api/latest/api-docs.html
    """
    group, versions = "pais.vmware.com", ("v1alpha1",)
    assert VksKind("PAISConfiguration", group, versions, "paisconfigurations") == PAIS_CONFIGURATION
    assert VksKind("ModelEndpoint", group, versions, "modelendpoints") == MODEL_ENDPOINT


async def test_status_shows_what_runs() -> None:
    item = _configuration(
        status={
            "observedGeneration": 3,
            "conditions": [_condition("Ready", reason="paisAvailable")],
            "controllerVersion": "3.1.0",
            "databaseRequired": True,
            "plannedComponents": ["api", "", None, "indexing"],
            "ingressServiceRef": {"name": "pais-ingress-default"},
        }
    )
    row = _one(await _run(_FakeSupervisor(_SERVED, {"paisconfigurations": [item]}), _STATUS, _ALL))
    assert (row["state"], row["reason"]) == ("ready", "paisAvailable")
    assert row["planned_components"] == ["api", "indexing"]
    assert row["database_required"] is True
    assert row["ingress_service"] == "pais-ingress-default"
    assert row["default_storage_class"] == "gold"
    assert row["controller_version"] == "3.1.0"


async def test_an_older_release_that_says_less_gives_null() -> None:
    api = _FakeSupervisor(_SERVED, {"paisconfigurations": [_configuration()]})
    row = _one(await _run(api, _STATUS, _ALL))
    assert row["planned_components"] is None
    assert row["database_required"] is None
    assert row["ingress_service"] is None


async def test_endpoint_row() -> None:
    api = _FakeSupervisor(_SERVED, {"modelendpoints": [_endpoint()]})
    row = _one(await _run(api, _ENDPOINTS, {"namespace": "team-a"}))
    assert row["state"] == "ready"
    assert row["model"] == "registry.test.invalid/models/demo:1"
    assert row["model_id"] == "demo-chat-model"
    assert (row["model_type"], row["engine"]) == ("Completions", "vLLM")
    assert row["replicas_wanted"] == 2
    assert (row["vm_class"], row["storage_class"], row["zone"]) == ("gpu-large", "gold", "zone-1")


async def test_no_secret_and_no_login_is_in_the_rows() -> None:
    api = _FakeSupervisor(
        _SERVED, {"paisconfigurations": [_configuration()], "modelendpoints": [_endpoint()]}
    )
    for op_id in _OP_IDS:
        text = json.dumps(await _run(api, op_id, _ALL))
        for hidden in (_SECRET, "made-up-login", "db-password", "made-up-pull-secret"):
            assert hidden not in text


@pytest.mark.parametrize("op_id", _OP_IDS)
async def test_the_trace_of_a_read_holds_no_secret(
    scope: capture._CaptureScope,  # noqa: F811
    op_id: str,
) -> None:
    """The trace records the whole answer of the API server, not only the rows."""
    policy = {"env": [{"name": "TOKEN", "value": _SECRET}]}
    configuration = _configuration()
    configuration["status"]["gpuOperator"] = {"clusterPolicySpec": json.dumps(policy)}
    supervisor = _FakeSupervisor(
        _SERVED,
        {
            "paisconfigurations": [_with_manifest_annotation(configuration)],
            "modelendpoints": [_with_manifest_annotation(_endpoint())],
        },
    )
    kinds = {kind.plural: kind.kind for kind in (PAIS_CONFIGURATION, MODEL_ENDPOINT)}
    async with _recorded(supervisor, kinds) as api:
        await _run(api, op_id, _ALL)  # type: ignore[arg-type]
    recorded = json.dumps([dict(span.attributes) for span in scope.spans])
    assert _SECRET not in recorded
    # The objects were recorded, with the values masked: not just left out.
    assert REDACTED_PREFIX in recorded
    assert LAST_APPLIED_ANNOTATION in recorded
    assert "TOKEN" in recorded


@pytest.mark.parametrize("op_id", _OP_IDS)
@pytest.mark.parametrize(
    ("status", "state"),
    [
        ({"conditions": [_condition("Ready")]}, "ready"),
        ({"conditions": [_condition("Ready", "False", reason="NoGpu")]}, "not_ready"),
        ({"conditions": [_condition("Ready", "Unknown")]}, "unknown"),
        ({"conditions": [_condition("Ready", "true")]}, "unknown"),
        ({"conditions": [{**_condition("Ready"), "status": True}]}, "unknown"),
        ({"conditions": [{**_condition("Ready"), "status": False}]}, "unknown"),
        ({"conditions": [_condition("Routable")]}, "unknown"),
        # The vendor's status is about the object before its last change.
        ({"observedGeneration": 2, "conditions": [_condition("Ready")]}, "updating"),
        (
            {
                "observedGeneration": 3,
                "conditions": [{**_condition("Ready"), "observedGeneration": 2}],
            },
            "updating",
        ),
        ({"observedGeneration": "x", "conditions": [_condition("Ready")]}, "ready"),
        ({"conditions": []}, "unknown"),
        ({"conditions": "text"}, "unknown"),
        ({"conditions": [None, 5, {"type": None}]}, "unknown"),
        ({}, "unknown"),
        ("text", "unknown"),
    ],
)
async def test_state(op_id: str, status: Any, state: str) -> None:
    item = _object({}, status=status)
    row = _one(await _run(_FakeSupervisor(_SERVED, {_PLURALS[op_id]: [item]}), op_id, _ALL))
    assert row["state"] == state


@pytest.mark.parametrize("op_id", _OP_IDS)
async def test_an_object_that_is_going_away_is_not_ready(op_id: str) -> None:
    item = _object({}, deletionTimestamp="2026-12-02T09:00:00Z")
    row = _one(await _run(_FakeSupervisor(_SERVED, {_PLURALS[op_id]: [item]}), op_id, _ALL))
    assert row["state"] == "deleting"


@pytest.mark.parametrize("op_id", _OP_IDS)
async def test_wrong_types_in_the_spec_give_null(op_id: str) -> None:
    item = _object({"model": "text", "replicas": True, "engine": 5, "defaultStorageClassName": []})
    row = _one(await _run(_FakeSupervisor(_SERVED, {_PLURALS[op_id]: [item]}), op_id, _ALL))
    for name in ("model", "replicas_wanted", "engine", "default_storage_class"):
        assert row.get(name) is None


@pytest.mark.parametrize("op_id", _OP_IDS)
async def test_every_page_is_read(op_id: str) -> None:
    items = [_object({}, name=f"demo-{number}") for number in range(5)]
    api = _FakeSupervisor(_SERVED, {_PLURALS[op_id]: items}, page_size=2)
    answer = await _run(api, op_id, _ALL)
    assert [row["name"] for row in answer["rows"]] == [f"demo-{number}" for number in range(5)]


@pytest.mark.parametrize("op_id", _OP_IDS)
async def test_one_namespace_shows_only_its_own_objects(op_id: str) -> None:
    items = [_object({}, namespace="team-a"), _object({}, namespace="team-b")]
    api = _FakeSupervisor(_SERVED, {_PLURALS[op_id]: items})
    assert _one(await _run(api, op_id, {"namespace": "team-b"}))["namespace"] == "team-b"
    assert (await _run(api, op_id, {"namespace": "team-c"})) == {"rows": [], "total": 0}


@pytest.mark.parametrize("op_id", _OP_IDS)
async def test_a_second_tenant_reads_with_its_own_login(op_id: str) -> None:
    api = _FakeSupervisor(_SERVED, {_PLURALS[op_id]: [_object({}, namespace="team-b")]})
    assert _one(await _run(api, op_id, _ALL, tenant=2))["namespace"] == "team-b"


@pytest.mark.parametrize("op_id", _OP_IDS)
@pytest.mark.parametrize("served", [{}, {"pais.vmware.com/v1alpha1": ("inferencegatewayroutes",)}])
async def test_a_target_without_the_kind_is_an_error(op_id: str, served: dict[str, Any]) -> None:
    with pytest.raises(VksNotServedError, match="Private AI Services is installed"):
        await _run(_FakeSupervisor(served), op_id, _ALL)


@pytest.mark.parametrize("op_id", _OP_IDS)
@pytest.mark.parametrize("status", [401, 403, 404, 500, 504])
async def test_a_refused_or_failed_list_is_an_error(op_id: str, status: int) -> None:
    api = _FakeSupervisor(
        _SERVED, errors={f"/{_PLURALS[op_id]}": client.ApiException(status=status)}
    )
    with pytest.raises(client.ApiException):
        await _run(api, op_id, _ALL)


@pytest.mark.parametrize("op_id", _OP_IDS)
@pytest.mark.parametrize(
    "body", [None, [], {}, {"items": None}, {"items": [None]}, {"items": [{"metadata": {}}]}]
)
async def test_a_broken_list_is_an_error(op_id: str, body: Any) -> None:
    api = _FakeSupervisor(_SERVED, errors={f"/{_PLURALS[op_id]}": body})
    with pytest.raises(VksAnswerError):
        await _run(api, op_id, _ALL)


@pytest.mark.parametrize("op_id", _OP_IDS)
@pytest.mark.parametrize("namespace", ["", "../kube-system", "Team", "a/b", "a" * 64])
async def test_a_bad_namespace_sends_no_list(op_id: str, namespace: str) -> None:
    api = _FakeSupervisor(_SERVED)
    with pytest.raises(VksNameError):
        await _run(api, op_id, {"namespace": namespace})
    assert not any(_PLURALS[op_id] in path for path, _ in api.requests)


@pytest.mark.parametrize(
    "params", [{}, {"namespace": "a", "all_namespaces": True}, {"namespace": 5}, {"other": 1}]
)
def test_the_schema_refuses_wrong_params(params: dict[str, Any]) -> None:
    for op in OPS:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(params, op.parameter_schema)
