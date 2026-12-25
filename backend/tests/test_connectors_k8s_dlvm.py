# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for ``k8s.dlvm.create``.

They use the fake Supervisor of the model endpoint changes, which does what an
API server does with a write. The tests there also cover the shared code: the
retry, a lost answer, an approval without a card. The expected object is the
vendor's example for a deep learning VM, with made-up names.
"""

from __future__ import annotations

import copy
import json
from typing import Any
from uuid import UUID

import pytest
from kubernetes_asyncio import client

from meho_backplane.connectors.kubernetes._pais_changes import PaisChangeError
from meho_backplane.connectors.kubernetes._vks_api import (
    VksAnswerError,
    VksKind,
    VksNotServedError,
)
from meho_backplane.connectors.kubernetes.ops_dlvm import OP_ID, OPS, VIRTUAL_MACHINE
from meho_backplane.connectors.kubernetes.redaction import REDACTED_PREFIX
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.flight_recorder import capture
from meho_backplane.operations._validate import validate_params
from tests.test_connectors_k8s_pais_write import (
    _approved,
    _card,
    _dispatch,
    _k8s_target,  # noqa: F401 -- a fixture
    _registered,  # noqa: F401 -- a fixture
    _run,
    _Supervisor,
)
from tests.test_connectors_k8s_vks import (
    _recorded,
    _required_settings_env,  # noqa: F401 -- the settings every test here needs
    scope,  # noqa: F401 -- records the trace of a call
)

_SECRET = "made-up-vm-password-4417"
_NEW = {
    "namespace": "team-a",
    "name": "demo-dlvm",
    "vm_class": "gpu-large",
    "image": "vmi-0123456789abcdef0",
    "storage_class": "gold",
    "settings_from": "demo-dlvm-config",
}
_SETTINGS = ("vm_class", "image", "storage_class", "settings_from")
_SPEC = {
    "className": "gpu-large",
    "imageName": "vmi-0123456789abcdef0",
    "storageClass": "gold",
    "powerState": "PoweredOn",
    "bootstrap": {"linuxPrep": {}, "vAppConfig": {"rawProperties": "demo-dlvm-config"}},
}


def _served(*versions: str) -> dict[str, tuple[str, ...]]:
    return {f"vmoperator.vmware.com/{version}": ("virtualmachines",) for version in versions}


def _supervisor(
    *items: dict[str, Any], versions: tuple[str, ...] = ("v1alpha2", "v1alpha3"), **more: Any
) -> _Supervisor:
    api = _Supervisor(*items, plural="virtualmachines", **more)
    api.served = _served(*versions)
    return api


def _stored(spec: Any = None, **metadata: Any) -> dict[str, Any]:
    head = {"name": "demo-dlvm", "namespace": "team-a", "uid": "uid-1", "resourceVersion": "10"}
    return {
        "metadata": {**head, "generation": 2, **metadata},
        "spec": copy.deepcopy(_SPEC) if spec is None else spec,
        "status": {"powerState": "PoweredOn"},
    }


def test_level_marks_and_vendor_kind() -> None:
    [op] = OPS
    assert (op.group_key, op.safety_level, op.requires_approval) == ("pais", "dangerous", True)
    assert (op.effect, op.runs_caller_code, op.deletes) == ("change", True, False)
    # https://github.com/vmware-tanzu/vm-operator/blob/v1.10.0/config/crd/bases/vmoperator.vmware.com_virtualmachines.yaml
    assert (
        VksKind(
            "VirtualMachine", "vmoperator.vmware.com", ("v1alpha3", "v1alpha2"), "virtualmachines"
        )
        == VIRTUAL_MACHINE
    )


@pytest.mark.parametrize(
    ("versions", "used"),
    [
        (("v1alpha1", "v1alpha2"), "v1alpha2"),  # vSphere 8.0 Update 3
        (("v1alpha1", "v1alpha2", "v1alpha3"), "v1alpha3"),
        (("v1alpha2", "v1alpha3", "v1alpha4", "v1alpha5"), "v1alpha3"),
    ],
)
async def test_create_sends_the_vendor_example(versions: tuple[str, ...], used: str) -> None:
    api = _supervisor(versions=versions)
    answer = await _run(api, OP_ID, _NEW)
    assert (answer["action"], answer["uid"], answer["generation"]) == ("created", "uid-new", 1)
    assert answer["status_read"] == "k8s.cr.info"
    [(method, path, body)] = api.writes
    assert method == "POST"
    assert path == f"/apis/vmoperator.vmware.com/{used}/namespaces/team-a/virtualmachines"
    assert body == {
        "apiVersion": f"vmoperator.vmware.com/{used}",
        "kind": "VirtualMachine",
        "metadata": {"name": "demo-dlvm", "namespace": "team-a", "labels": {"app": "demo-dlvm"}},
        "spec": _SPEC,
    }
    # A field the target does not know must be an error, not silently dropped.
    assert api.sent[0]["query"] == {"fieldManager": "meho", "fieldValidation": "Strict"}


async def test_two_creates_do_not_share_their_settings() -> None:
    api = _supervisor()
    await _run(api, OP_ID, _NEW)
    await _run(api, OP_ID, {**_NEW, "name": "demo-other", "settings_from": "other-config"})
    names = [body["spec"]["bootstrap"]["vAppConfig"] for _, _, body in api.writes]
    assert names == [{"rawProperties": "demo-dlvm-config"}, {"rawProperties": "other-config"}]


async def test_the_same_call_again_changes_nothing() -> None:
    api = _supervisor()
    await _run(api, OP_ID, _NEW)
    # VM Service adds fields of its own to the object.
    api.items[0]["spec"]["image"] = {"kind": "VirtualMachineImage", "name": _NEW["image"]}
    answer = await _run(api, OP_ID, _NEW)
    assert (answer["action"], answer["changes"], answer["uid"]) == ("unchanged", [], "uid-new")
    assert len(api.writes) == 1


@pytest.mark.parametrize("param", _SETTINGS)
async def test_a_vm_with_other_settings_is_refused(param: str) -> None:
    api = _supervisor(_stored())
    with pytest.raises(PaisChangeError, match=rf"already a VM .* another {param}\."):
        await _run(api, OP_ID, {**_NEW, param: "something-else"})
    assert api.writes == []


@pytest.mark.parametrize(
    ("item", "error"),
    [
        (_stored({}), PaisChangeError),
        (_stored({**_SPEC, "bootstrap": None}), PaisChangeError),
        (_stored({**_SPEC, "className": 5}), PaisChangeError),
        (_stored({**_SPEC, "bootstrap": "text"}), VksAnswerError),
        ({**_stored(), "spec": None}, VksAnswerError),
        (_stored(uid=None), VksAnswerError),
        (_stored(deletionTimestamp="2026-12-02T09:00:00Z"), PaisChangeError),
    ],
)
async def test_a_vm_that_is_not_the_wanted_one_is_no_success(
    item: dict[str, Any], error: type[Exception]
) -> None:
    api = _supervisor(item)
    with pytest.raises(error):
        await _run(api, OP_ID, _NEW)
    assert api.writes == []


async def test_a_vm_in_another_namespace_does_not_count() -> None:
    api = _supervisor(_stored(namespace="team-b"))
    assert (await _run(api, OP_ID, _NEW))["action"] == "created"


@pytest.mark.parametrize("versions", [(), ("v1alpha1",), ("v1alpha9",)])
async def test_a_target_without_a_known_version_is_an_error(versions: tuple[str, ...]) -> None:
    api = _supervisor(versions=versions)
    with pytest.raises(VksNotServedError, match=r"vSphere 8\.0 Update 3 or newer"):
        await _run(api, OP_ID, _NEW)
    assert api.writes == []


@pytest.mark.parametrize("status", [401, 403, 500, 504])
async def test_a_failed_read_sends_no_change(status: int) -> None:
    error = client.ApiException(status=status, reason="no")
    api = _supervisor(errors={"/virtualmachines/": error})
    with pytest.raises(client.ApiException):
        await _run(api, OP_ID, _NEW)
    assert api.writes == []


@pytest.mark.parametrize(
    "error", [client.ApiException(status=s) for s in (400, 403, 422, 500)] + [TimeoutError()]
)
async def test_a_failed_create_is_an_error_and_is_sent_once(error: Exception) -> None:
    api = _supervisor()
    api.write_answer = error
    with pytest.raises(type(error)):
        await _run(api, OP_ID, _NEW)
    assert len(api.writes) == 1


@pytest.mark.parametrize("answer", ["text", [], {"metadata": None}, {"metadata": {}}])
async def test_a_broken_answer_is_never_a_success(answer: Any) -> None:
    api = _supervisor()
    api.write_answer = answer
    with pytest.raises(VksAnswerError, match="may have been made"):
        await _run(api, OP_ID, _NEW)


@pytest.mark.parametrize("left_out", sorted(_NEW))
def test_every_parameter_is_needed(left_out: str) -> None:
    params = {key: value for key, value in _NEW.items() if key != left_out}
    assert validate_params(OPS[0].parameter_schema, params) != []


@pytest.mark.parametrize(
    "more",
    [
        {"namespace": "../kube-system"},
        {"namespace": "Team"},
        {"name": "a.b"},
        {"name": "a" * 64},
        {"name": ""},
        {"name": "demo\n"},
        {"vm_class": None},
        {"vm_class": 5},
        {"image": ""},
        {"image": "two words"},
        {"settings_from": f"password={_SECRET}"},
        {"settings_from": {"password": _SECRET}},
        {"password": _SECRET},
    ],
)
def test_the_schema_refuses_wrong_input(more: dict[str, Any]) -> None:
    assert validate_params(OPS[0].parameter_schema, {**_NEW, **more}) != []


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


def _with_secrets() -> dict[str, Any]:
    """A VM made by somebody else, with its settings written into the object."""
    item = _stored()
    item["spec"]["bootstrap"] = {
        "cloudInit": {"cloudConfig": {"write_files": [{"path": "/x", "content": _SECRET}]}},
        "vAppConfig": {"properties": [{"key": "password", "value": {"value": _SECRET}}]},
    }
    return item


async def test_a_refusal_shows_no_value_of_the_other_vm() -> None:
    with pytest.raises(PaisChangeError) as refused:
        await _run(_supervisor(_with_secrets()), OP_ID, _NEW)
    assert _SECRET not in str(refused.value)


async def test_the_trace_holds_no_secret_of_the_other_vm(
    scope: capture._CaptureScope,  # noqa: F811
) -> None:
    supervisor = _supervisor(_with_secrets())
    async with _recorded(supervisor, {"virtualmachines": "VirtualMachine"}) as api:
        with pytest.raises(PaisChangeError):
            await _run(api, OP_ID, _NEW)  # type: ignore[arg-type]
    recorded = json.dumps([dict(span.attributes) for span in scope.spans])
    assert _SECRET not in recorded
    # The object was recorded, with the values masked: not just left out.
    assert REDACTED_PREFIX in recorded
    assert "write_files" in recorded


# ---------------------------------------------------------------------------
# Approval
# ---------------------------------------------------------------------------


async def test_the_card_says_what_starts() -> None:
    preview = (await _card(_supervisor(), OP_ID, _NEW))["preview"]
    assert preview["action"] == "create"
    assert {change["field"]: change["to"] for change in preview["changes"]} == {
        param: _NEW[param] for param in _SETTINGS
    }
    assert "takes the GPU" in preview["effect"]
    assert "Secret demo-dlvm-config, as root" in preview["effect"]
    unchanged = (await _card(_supervisor(_stored()), OP_ID, _NEW))["preview"]
    assert (unchanged["action"], unchanged["changes"]) == ("none", [])
    assert "changes nothing" in unchanged["effect"]


async def test_an_approved_create_leaves_a_vm_made_meanwhile_alone() -> None:
    api = _supervisor()
    card = await _card(api, OP_ID, _NEW)
    api.items.append(_stored())
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, OP_ID, _NEW, card)
    assert api.writes == []


async def test_a_create_that_loses_the_race_looks_again() -> None:
    api = _supervisor()
    api.before_write = lambda: api.items.append(_stored()) if not api.items else None
    answer = await _run(api, OP_ID, _NEW)
    assert (answer["action"], answer["uid"], len(api.writes)) == ("unchanged", "uid-1", 1)


async def test_a_second_tenant_uses_its_own_login() -> None:
    api = _supervisor()
    # ``_run`` checks that the login of this tenant's target was used.
    await _run(api, OP_ID, _NEW, tenant=2)
    assert len(api.writes) == 1


async def test_a_call_waits_and_the_approved_run_creates(
    _registered: None,  # noqa: F811
    _k8s_target: Any,  # noqa: F811
) -> None:
    api = _supervisor()
    result = await _dispatch(api, _k8s_target, OP_ID, _NEW)
    assert result.status == "awaiting_approval", result
    assert api.writes == []
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, UUID(result.extras["approval_request_id"]))
        assert row is not None
        effect = dict(row.proposed_effect)
    await _approved(api, OP_ID, _NEW, effect)
    assert len(api.writes) == 1


async def test_a_call_that_can_only_fail_does_not_wait(
    _registered: None,  # noqa: F811
    _k8s_target: Any,  # noqa: F811
) -> None:
    refused = _supervisor(errors={"/virtualmachines/": client.ApiException(status=403)})
    for api, says in (
        (_supervisor(_stored({**_SPEC, "className": "small"})), "another vm_class"),
        (_supervisor(versions=()), "8.0 Update 3"),
        (refused, "HTTP 403"),
    ):
        result = await _dispatch(api, _k8s_target, OP_ID, _NEW)
        assert result.status == "error", result
        assert says in str(result.error) + json.dumps(result.extras, default=str)
        assert api.writes == []
