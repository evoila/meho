# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for ``k8s.pais.configure``.

They use the fake Supervisor of the model endpoint changes, which does what an
API server does with a write. The tests there also cover the shared code: the
retry, a lost answer, a broken object. The objects are written by hand from
the vendor's API reference, with made-up names.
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
    VksNameError,
    VksNotServedError,
)
from meho_backplane.connectors.kubernetes.ops_pais import pais_configuration_row
from meho_backplane.connectors.kubernetes.ops_pais_configure import OP_ID, OPS
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.operations._validate import validate_params
from tests.test_connectors_k8s_pais import _SECRET, _configuration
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
    _required_settings_env,  # noqa: F401 -- the settings every test here needs
)

_WHERE = {"namespace": "team-a"}
_DATABASE = {
    "database_host": "db.test.invalid",
    "database_name": "demo",
    "database_user": "demo-user",
    "database_login": "demo-db-login",
    "database_login_entry": "password",
}
_NEEDED = {
    "storage_class": "gold",
    "control_plane_vm_class": "small",
    "sign_in_issuer_url": "https://login.test.invalid/realms/demo",
    "sign_in_client_id": "demo-client",
    "sign_in_allowed_groups": ["AI Users"],
}
_NEW = {**_WHERE, **_NEEDED, **_DATABASE}
_EVERY = {
    **_NEW,
    "worker_storage_class": "silver",
    "control_plane_storage_class": "bronze",
    "trusted_authorities": ["demo-ca", "Secret/other-ca"],
    "database_port": 6432,
    "database_tls_check": "VerifyFull",
    "sign_in_scopes": ["openid", "groups"],
    "service_type": "ClusterIP",
    "service_certificate": "demo-tls",
    "gpu_license_config": "demo-license",
    "gpu_registry_login": "demo-ngc",
    "disable_agent_builder": False,
    "disable_indexing": True,
}
_OIDC = {
    "issuerUrl": "https://login.test.invalid/realms/demo",
    "clientId": "demo-client",
    "authorizedGroups": ["AI Users"],
}


def _supervisor(*items: dict[str, Any], **more: Any) -> _Supervisor:
    return _Supervisor(*items, plural="paisconfigurations", **more)


def _stored(auth: Any = None, **more: Any) -> dict[str, Any]:
    item = _configuration(uid="uid-1", resourceVersion="10", **more)
    item["spec"]["auth"] = {"oidc": dict(_OIDC)} if auth is None else auth
    return item


def test_level_and_marks() -> None:
    [op] = OPS
    assert (op.group_key, op.safety_level, op.requires_approval) == ("pais", "dangerous", True)
    assert (op.changes_rights, op.caller_address) == (True, True)
    marked = {
        param
        for param, schema in op.parameter_schema["properties"].items()
        if schema.get("x-meho-caller-address")
    }
    assert marked == {"database_host", "sign_in_issuer_url"}


async def test_create_sends_the_vendor_fields() -> None:
    api = _supervisor()
    answer = await _run(api, OP_ID, _EVERY)
    assert (answer["action"], answer["name"]) == ("created", "default")
    assert answer["status_read"] == "k8s.pais.status"
    [(method, path, body)] = api.writes
    assert method == "POST"
    assert path == "/apis/pais.vmware.com/v1alpha1/namespaces/team-a/paisconfigurations"
    assert (body["apiVersion"], body["kind"]) == ("pais.vmware.com/v1alpha1", "PAISConfiguration")
    assert body["metadata"] == {"name": "default", "namespace": "team-a"}
    assert body["spec"] == {
        "defaultStorageClassName": "gold",
        "worker": {"storageClassName": "silver"},
        "vksControlPlane": {"storageClassName": "bronze", "virtualMachineClassName": "small"},
        "clientTls": {
            "caBundleRefs": [{"name": "demo-ca"}, {"kind": "Secret", "name": "other-ca"}]
        },
        "database": {
            "host": "db.test.invalid",
            "port": 6432,
            "dbname": "demo",
            "username": "demo-user",
            "passwordRef": {"name": "demo-db-login", "fieldPath": "password"},
            "sslMode": "VerifyFull",
        },
        "auth": {"oidc": {**_OIDC, "scope": ["openid", "groups"]}},
        "ingress": {"serviceType": "ClusterIP", "tlsSecretRef": {"name": "demo-tls"}},
        "nvidiaConfig": {
            "licenseConfigRef": {"name": "demo-license"},
            "imagePullSecretRef": {"name": "demo-ngc"},
        },
        "runtimeConfig": {"disableAgentBuilder": False, "disableIndexing": True},
    }
    # A field the target does not know must be an error, not silently dropped.
    assert api.sent[0]["query"] == {"fieldManager": "meho", "fieldValidation": "Strict"}


@pytest.mark.parametrize("left_out", sorted({**_NEEDED, **_DATABASE}))
async def test_create_names_the_missing_field(left_out: str) -> None:
    api = _supervisor()
    params = {key: value for key, value in _NEW.items() if key != left_out}
    with pytest.raises(PaisChangeError, match=rf"also needs: {left_out}\."):
        await _run(api, OP_ID, params)
    assert api.writes == []


async def test_a_database_is_needed_until_both_parts_are_off() -> None:
    no_database = {**_WHERE, **_NEEDED, "disable_agent_builder": True}
    for more in ({}, {"disable_indexing": False}):
        with pytest.raises(PaisChangeError, match="also needs: database_host"):
            await _run(_supervisor(), OP_ID, {**no_database, **more})
    api = _supervisor()
    await _run(api, OP_ID, {**no_database, "disable_indexing": True})
    assert "database" not in api.writes[0][2]["spec"]


async def test_create_takes_the_storage_fields_of_an_older_release() -> None:
    older = {key: value for key, value in _NEW.items() if key != "storage_class"}
    api = _supervisor()
    with pytest.raises(PaisChangeError, match=r"also needs: storage_class\."):
        await _run(api, OP_ID, {**older, "worker_storage_class": "silver"})
    await _run(
        api,
        OP_ID,
        {**older, "worker_storage_class": "silver", "control_plane_storage_class": "silver"},
    )
    spec = api.writes[0][2]["spec"]
    assert "defaultStorageClassName" not in spec
    assert spec["worker"] == {"storageClassName": "silver"}


async def test_a_change_sends_only_what_differs_and_keeps_the_rest() -> None:
    api = _supervisor(_stored())
    before = copy.deepcopy(api.items[0]["spec"])
    answer = await _run(
        api, OP_ID, {**_WHERE, "storage_class": "gold", "database_user": "new-user"}
    )
    assert answer["changes"] == [
        {"field": "database_user", "from": "made-up-login", "to": "new-user"}
    ]
    [(method, path, body)] = api.writes
    assert (method, path.rsplit("/", 1)[1]) == ("PATCH", "default")
    assert body == {
        "metadata": {"resourceVersion": "10"},
        "spec": {"database": {"username": "new-user"}},
    }
    before["database"]["username"] = "new-user"
    assert api.items[0]["spec"] == before


async def test_every_old_value_can_be_set_back() -> None:
    api = _supervisor()
    await _run(api, OP_ID, _EVERY)
    first = copy.deepcopy(api.items[0]["spec"])
    new = {
        **{key: f"new-{value}" for key, value in _EVERY.items() if key.endswith("_class")},
        **dict.fromkeys(_DATABASE, "new-name"),
        "trusted_authorities": ["new-ca"],
        "database_port": 5432,
        "database_tls_check": "VerifyCA",
        "sign_in_issuer_url": "https://new.test.invalid",
        "sign_in_client_id": "new-client",
        "sign_in_scopes": ["openid"],
        "sign_in_allowed_groups": [],
        "service_type": "LoadBalancer",
        "service_certificate": None,
        "gpu_license_config": None,
        "gpu_registry_login": None,
        "disable_agent_builder": True,
        "disable_indexing": False,
    }
    answer = await _run(api, OP_ID, {**_WHERE, **new})
    assert {change["field"] for change in answer["changes"]} == set(_EVERY) - set(_WHERE)
    # null takes the whole reference away, never only the name in it.
    assert api.items[0]["spec"]["ingress"] == {"serviceType": "LoadBalancer"}
    back = {change["field"]: change["from"] for change in answer["changes"]}
    await _run(api, OP_ID, {**_WHERE, **back})
    assert api.items[0]["spec"] == first


async def test_the_same_values_again_change_nothing() -> None:
    api = _supervisor()
    await _run(api, OP_ID, _EVERY)
    answer = await _run(api, OP_ID, _EVERY)
    assert (answer["action"], answer["changes"]) == ("unchanged", [])
    assert len(api.writes) == 1


async def test_only_the_configuration_of_the_namespace_is_changed() -> None:
    other = _stored(namespace="team-b")
    api = _supervisor(other, _stored())
    await _run(api, OP_ID, {**_WHERE, "storage_class": "silver"})
    assert api.items[0] == other
    assert pais_configuration_row(api.items[1])["default_storage_class"] == "silver"


# ---------------------------------------------------------------------------
# Sign-in, and values that must not be shown
# ---------------------------------------------------------------------------


async def test_a_sign_in_list_is_left_alone() -> None:
    api = _supervisor(_stored(auth={"providers": [{"name": "corp", "oidc": dict(_OIDC)}]}))
    with pytest.raises(PaisChangeError, match=r"auth\.providers"):
        await _run(api, OP_ID, {**_WHERE, "sign_in_allowed_groups": ["AI Users"]})
    assert api.writes == []
    await _run(api, OP_ID, {**_WHERE, "storage_class": "silver"})
    assert len(api.writes) == 1


@pytest.mark.parametrize(
    ("part", "stored", "param"),
    [
        ("oidc", {"issuerUrl": f"https://u:{_SECRET}@login.test.invalid"}, "sign_in_issuer_url"),
        (
            "oidc",
            {"issuerUrl": f"https://login.test.invalid/?token={_SECRET}"},
            "sign_in_issuer_url",
        ),
        (
            "oidc",
            {"issuerUrl": f"https://login.test.invalid/#token={_SECRET}"},
            "sign_in_issuer_url",
        ),
        ("database", {"host": f"u:{_SECRET}@db.test.invalid"}, "database_host"),
        ("database", {"host": f"db.test.invalid?password={_SECRET}"}, "database_host"),
    ],
)
async def test_no_answer_and_no_card_shows_a_secret(
    part: str,
    stored: dict[str, str],
    param: str,
    _registered: None,  # noqa: F811
    _k8s_target: Any,  # noqa: F811
) -> None:
    item = _stored()
    place = item["spec"]["auth"]["oidc"] if part == "oidc" else item["spec"]["database"]
    place.update(stored)
    api = _supervisor(item)
    params = {**_WHERE, param: _NEW[param]}
    # The request as it is stored, not only the card.
    result = await _dispatch(api, _k8s_target, OP_ID, params)
    assert result.status == "awaiting_approval", result
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, UUID(result.extras["approval_request_id"]))
        assert row is not None
        effect = dict(row.proposed_effect)
    answer = await _approved(api, OP_ID, params, effect)
    assert _SECRET not in json.dumps([effect, answer]) + result.model_dump_json()
    [change] = answer["changes"]
    assert change["from"] == "(not shown: it holds a login or a query)"
    assert len(api.writes) == 1


_NOT_A_LIST_OF_TEXTS = ["text", 7, {}, ["text", 7], [None]]


@pytest.mark.parametrize(
    ("spec", "param"),
    [
        *(
            ({"clientTls": {"caBundleRefs": refs}}, "trusted_authorities")
            for refs in (
                "text",
                ["text"],
                [{"kind": "Secret"}],
                [{"name": 7}],
                [{"name": ""}],
                [{"kind": "ClusterTrustBundle", "name": "demo-ca"}],
                [{"kind": 7, "name": "demo-ca"}],
                [{"name": "good-ca"}, {"kind": "", "name": "demo-ca"}],
            )
        ),
        *(
            ({"auth": {"oidc": {**_OIDC, "authorizedGroups": groups}}}, "sign_in_allowed_groups")
            for groups in _NOT_A_LIST_OF_TEXTS
        ),
        *(
            ({"auth": {"oidc": {**_OIDC, "scope": scopes}}}, "sign_in_scopes")
            for scopes in _NOT_A_LIST_OF_TEXTS
        ),
        ({"auth": {"oidc": {**_OIDC, "issuerUrl": 7}}}, "sign_in_issuer_url"),
        ({"database": {"host": ["db.test.invalid"]}}, "database_host"),
        # What the value is in cannot be read either.
        ({"auth": "text"}, "sign_in_allowed_groups"),
        ({"auth": {"oidc": []}}, "sign_in_scopes"),
        ({"clientTls": 7}, "trusted_authorities"),
    ],
)
async def test_a_value_that_cannot_be_read_is_not_replaced(
    spec: dict[str, Any], param: str
) -> None:
    item = _stored()
    item["spec"].update(spec)
    api = _supervisor(item)
    with pytest.raises(VksAnswerError, match="cannot read"):
        await _run(api, OP_ID, {**_WHERE, param: _EVERY[param]})
    assert api.writes == []


async def test_lists_that_are_not_set_read_as_not_set() -> None:
    api = _supervisor(_stored(auth={"oidc": {"authorizedGroups": None}}))
    params = {**_WHERE, "sign_in_allowed_groups": ["AI Users"], "sign_in_scopes": ["openid"]}
    answer = await _run(api, OP_ID, {**params, "trusted_authorities": ["demo-ca"]})
    assert [change["from"] for change in answer["changes"]] == [None, None, None]


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "more",
    [
        {},  # Nothing to set.
        {"name": "other"},
        {"storage_class": ""},
        {"storage_class": None},
        {"database_host": "db.test.invalid:5432"},
        {"database_host": f"u:{_SECRET}@db.test.invalid"},
        {"database_port": 0},
        {"database_port": "5432"},
        {"database_login": "Not A Name"},
        {"database_tls_check": "Allow"},
        {"database_tls_check": "Require"},
        {"sign_in_issuer_url": "http://login.test.invalid"},
        {"sign_in_issuer_url": f"https://u:{_SECRET}@login.test.invalid"},
        {"sign_in_issuer_url": f"https://login.test.invalid/?token={_SECRET}"},
        {"sign_in_allowed_groups": None},
        {"sign_in_allowed_groups": "AI Users"},
        {"sign_in_allowed_groups": [""]},
        {"sign_in_allowed_groups": ["a", "a"]},
        {"trusted_authorities": ["ConfigMap/demo-ca"]},
        {"trusted_authorities": ["Secret/"]},
        {"service_type": "NodePort"},
        {"disable_indexing": "true"},
        {"password": "x"},
    ],
)
def test_the_schema_refuses_wrong_input(more: dict[str, Any]) -> None:
    assert validate_params(OPS[0].parameter_schema, {**_WHERE, **more}) != []


@pytest.mark.parametrize("namespace", ["../kube-system", "Team", "a/b"])
async def test_a_bad_namespace_sends_nothing(namespace: str) -> None:
    api = _supervisor()
    with pytest.raises(VksNameError):
        await _run(api, OP_ID, {**_NEW, "namespace": namespace})
    assert api.requests == []


async def test_a_target_without_the_kind_is_an_error() -> None:
    api = _supervisor()
    api.served = {}
    with pytest.raises(VksNotServedError, match="Private AI Services is installed"):
        await _run(api, OP_ID, _NEW)


@pytest.mark.parametrize("status", [401, 403, 500, 504])
async def test_a_failed_read_never_reads_as_not_there(status: int) -> None:
    error = client.ApiException(status=status, reason="no")
    api = _supervisor(_stored(), errors={"/paisconfigurations/": error})
    with pytest.raises(client.ApiException):
        await _run(api, OP_ID, _NEW)
    assert api.writes == []


@pytest.mark.parametrize("status", [400, 403, 422, 500])
async def test_a_refused_change_is_an_error_and_is_sent_once(status: int) -> None:
    api = _supervisor()
    api.write_answer = client.ApiException(status=status)
    with pytest.raises(client.ApiException):
        await _run(api, OP_ID, _NEW)
    assert len(api.writes) == 1


async def test_a_second_tenant_uses_its_own_login() -> None:
    api = _supervisor()
    await _run(api, OP_ID, _NEW, tenant=2)
    assert len(api.writes) == 1


# ---------------------------------------------------------------------------
# The approval
# ---------------------------------------------------------------------------


async def test_the_card_says_what_happens() -> None:
    created = (await _card(_supervisor(), OP_ID, _NEW))["preview"]
    assert (created["action"], created["object"]["name"]) == ("create", "default")
    assert "who can use the AI models" in created["effect"]
    assert "everybody" not in created["effect"]

    async def _text(params: dict[str, Any]) -> str:
        card = await _card(_supervisor(_stored()), OP_ID, {**_WHERE, **params})
        return str(card["preview"]["effect"])

    assert "everybody who can sign in" in await _text({"sign_in_allowed_groups": []})
    assert "Models with one replica" in await _text({"trusted_authorities": ["demo-ca"]})
    assert "stays in the database" in await _text({"disable_indexing": True})
    storage = await _text({"storage_class": "silver"})
    assert "who can use" not in storage
    assert "can stop answering" in storage
    assert "changes nothing" in await _text({"storage_class": "gold"})


@pytest.mark.parametrize("change", [{"uid": "uid-2"}, {"generation": 4}])
async def test_a_change_after_the_approval_is_left_alone(change: dict[str, Any]) -> None:
    api = _supervisor(_stored())
    params = {**_WHERE, "storage_class": "silver"}
    card = await _card(api, OP_ID, params)
    api.items[0]["metadata"].update(change)
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, OP_ID, params, card)
    assert api.writes == []


async def test_an_approved_create_does_not_change_one_made_meanwhile() -> None:
    api = _supervisor()
    card = await _card(api, OP_ID, _NEW)
    api.items.append(_stored())
    with pytest.raises(PaisChangeError, match="Send a new request"):
        await _approved(api, OP_ID, _NEW, card)
    assert api.writes == []


async def test_a_call_waits_and_the_approved_run_does_it(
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
    refused = _supervisor(errors={"/paisconfigurations/": client.ApiException(status=403)})
    providers = _supervisor(_stored(auth={"providers": [{"name": "corp"}]}))
    groups = _supervisor(_stored(auth={"oidc": {**_OIDC, "authorizedGroups": "AI Users"}}))
    for api, params, reason in (
        (_supervisor(), {**_WHERE, "storage_class": "gold"}, "also needs: sign_in_issuer_url"),
        (refused, _NEW, "HTTP 403"),
        (providers, {**_WHERE, "sign_in_client_id": "x"}, "auth.providers"),
        (groups, {**_WHERE, "sign_in_allowed_groups": []}, "groups or scopes MEHO cannot read"),
    ):
        result = await _dispatch(api, _k8s_target, OP_ID, params)
        assert result.status == "error", result
        assert reason in str(result.error) + json.dumps(result.extras, default=str)
        assert api.writes == []
