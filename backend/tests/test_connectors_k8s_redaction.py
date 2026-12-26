# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for read-side Kubernetes ``Secret`` redaction (#3501).

Two layers:

* the pure structural redactor
  (:func:`~meho_backplane.connectors.kubernetes.redaction.redact_kubernetes_payload`)
  -- single object, list envelope, nested, digest correctness, immutability;
* the wired read path -- ``custom_resource_row`` and the ``k8s.cr.list`` /
  ``k8s.cr.info`` handlers projecting a raw ``Secret`` (the dynamic read
  pointed at core ``v1/secrets``), proving no base64 ``data`` value ever
  rides back in the envelope and that the per-value digest is present.

No event loop is needed for the pure layer; the handler layer stubs
``CustomObjectsApi`` at the connector boundary (no Docker, no real
secret), matching ``test_connectors_k8s_storage_cr.py``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.kubernetes import KubernetesConnector, KubernetesTargetLike
from meho_backplane.connectors.kubernetes.ops_customresource import custom_resource_row
from meho_backplane.connectors.kubernetes.redaction import (
    LAST_APPLIED_ANNOTATION,
    REDACTED_PREFIX,
    redact_kubernetes_payload,
    redact_secret_value,
)
from meho_backplane.operations._validate import compute_value_fingerprint
from meho_backplane.settings import get_settings

# A base64 ``data`` value and a plaintext ``stringData`` value that match
# NO named credential pattern (no ``key=value`` label, no ``Bearer`` /
# JWT shape) -- so a green assertion proves the redaction is *structural*,
# not a lucky Tier-1 pattern hit.
_TLS_KEY_B64 = "TFMwdExTMUNSVWRKVGlCUVVrbFdRVlJGSUV0RldRPT0="
_APP_TOKEN_B64 = "cGxhaW4tYXBwLXRva2VuLXdpdGgtbm8tbGFiZWw="  # gitleaks:allow
_STRINGDATA_PLAINTEXT = "hunter2-no-pattern-here"


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass
class _StubTarget:
    name: str = "rke2-meho"
    host: str = "rke2-meho.test.invalid"
    port: int | None = 6443
    secret_ref: str = "k8s/rke2-meho"
    id: object = field(default_factory=uuid4)
    tenant_id: object = field(default_factory=lambda: UUID(int=0))


_TARGET = _StubTarget()


def _stub_kubeconfig() -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "default",
        "clusters": [{"name": "c", "cluster": {"server": "https://rke2-meho.test.invalid:6443"}}],
        "contexts": [{"name": "default", "context": {"cluster": "c", "user": "u"}}],
        "users": [{"name": "u", "user": {"token": "kubeconfig-token"}}],
    }


def _make_connector() -> KubernetesConnector:
    async def _loader(_target: KubernetesTargetLike, _operator: Operator) -> dict[str, Any]:
        return _stub_kubeconfig()

    return KubernetesConnector(kubeconfig_loader=_loader)


def _make_operator() -> Operator:
    return Operator(
        sub="op-k8s-redaction-test",
        name="K8s Redaction Test Operator",
        email=None,
        raw_jwt="op.k8s.redaction.jwt",
        tenant_id=UUID("00000000-0000-0000-0000-00000000b0b0"),
        tenant_role=TenantRole.OPERATOR,
    )


def _make_secret(
    *, namespace: str | None = "team-a", with_string_data: bool = False
) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {
            "name": "app-secret",
            "namespace": namespace,
            "creationTimestamp": "2026-09-01T00:00:00Z",
            "labels": {"app": "demo"},
        },
        "data": {"tls.key": _TLS_KEY_B64, "app-token": _APP_TOKEN_B64},
    }
    if with_string_data:
        obj["stringData"] = {"config.ini": _STRINGDATA_PLAINTEXT}
    return obj


# ---------------------------------------------------------------------------
# Pure redactor
# ---------------------------------------------------------------------------


def test_redact_secret_value_is_placeholder_plus_stable_digest() -> None:
    out = redact_secret_value(_TLS_KEY_B64)
    assert out.startswith(REDACTED_PREFIX + ";hmac-sha256:")
    assert out.endswith("]")
    # Deterministic across calls (correlatable), and NOT the raw value.
    assert out == redact_secret_value(_TLS_KEY_B64)
    assert _TLS_KEY_B64 not in out
    # 12 hex chars of digest between the prefix and the closing bracket.
    digest = out[len(REDACTED_PREFIX) + len(";hmac-sha256:") : -1]
    assert len(digest) == 12
    assert all(c in "0123456789abcdef" for c in digest)


@pytest.mark.parametrize("value", ["1234", "hunter2", _TLS_KEY_B64])
def test_redact_secret_value_is_keyed_not_a_plain_sha256_prefix(value: str) -> None:
    out = redact_secret_value(value)
    plain = hashlib.sha256(value.encode("utf-8")).hexdigest()
    assert plain[:12] not in out
    expected = compute_value_fingerprint(value.encode("utf-8"))[:12]
    assert out == f"{REDACTED_PREFIX};hmac-sha256:{expected}]"


def test_redact_secret_value_changes_with_the_server_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PARAMS_HASH_KEY", "made-up-install-key-one")
    get_settings.cache_clear()
    first = redact_secret_value("1234")
    assert first == redact_secret_value("1234")
    monkeypatch.setenv("PARAMS_HASH_KEY", "made-up-install-key-two")
    get_settings.cache_clear()
    second = redact_secret_value("1234")
    assert second.startswith(REDACTED_PREFIX + ";hmac-sha256:")
    assert second != first


def test_redact_secret_value_coerces_a_non_string_value() -> None:
    assert redact_secret_value(1234) == redact_secret_value("1234")


def test_single_secret_object_data_and_stringdata_redacted() -> None:
    out = redact_kubernetes_payload(_make_secret(with_string_data=True))
    # Key names preserved.
    assert set(out["data"]) == {"tls.key", "app-token"}
    assert set(out["stringData"]) == {"config.ini"}
    # Values redacted with a digest; raw bytes gone.
    assert out["data"]["tls.key"] == redact_secret_value(_TLS_KEY_B64)
    assert out["data"]["app-token"] == redact_secret_value(_APP_TOKEN_B64)
    assert out["stringData"]["config.ini"] == redact_secret_value(_STRINGDATA_PLAINTEXT)
    blob = str(out)
    assert _TLS_KEY_B64 not in blob
    assert _APP_TOKEN_B64 not in blob
    assert _STRINGDATA_PLAINTEXT not in blob
    # Non-secret fields survive.
    assert out["type"] == "Opaque"
    assert out["metadata"]["name"] == "app-secret"


def test_list_envelope_of_secrets_all_redacted() -> None:
    """A ``kind: List`` (or any list) of Secrets — every item scrubbed."""
    envelope = {
        "apiVersion": "v1",
        "kind": "List",
        "items": [_make_secret(namespace="a"), _make_secret(namespace="b")],
    }
    out = redact_kubernetes_payload(envelope)
    for item in out["items"]:
        assert item["data"]["tls.key"] == redact_secret_value(_TLS_KEY_B64)
    assert _TLS_KEY_B64 not in str(out)


def test_secret_list_items_without_kind_are_redacted() -> None:
    """``GET .../secrets`` returns a ``SecretList`` whose items carry no ``kind``."""
    item = _make_secret(with_string_data=True)
    del item["kind"]
    del item["apiVersion"]
    envelope = {"apiVersion": "v1", "kind": "SecretList", "items": [item]}
    out = redact_kubernetes_payload(envelope)
    (redacted,) = out["items"]
    assert redacted["data"]["tls.key"] == redact_secret_value(_TLS_KEY_B64)
    assert redacted["stringData"]["config.ini"] == redact_secret_value(_STRINGDATA_PLAINTEXT)
    assert _TLS_KEY_B64 not in str(out)
    assert _STRINGDATA_PLAINTEXT not in str(out)


def test_kindless_items_outside_a_secret_list_are_untouched() -> None:
    """Only a ``SecretList`` envelope makes a kind-less item a Secret."""
    item = {"metadata": {"name": "cm"}, "data": {"config.ini": _STRINGDATA_PLAINTEXT}}
    out = redact_kubernetes_payload({"kind": "ConfigMapList", "items": [item]})
    assert out["items"][0]["data"]["config.ini"] == _STRINGDATA_PLAINTEXT


def test_last_applied_annotation_on_secret_is_redacted() -> None:
    """``kubectl apply`` repeats every value in the last-applied annotation."""
    secret = _make_secret()
    secret["metadata"]["annotations"] = {
        LAST_APPLIED_ANNOTATION: f'{{"data":{{"tls.key":"{_TLS_KEY_B64}"}}}}',
        "owner": "team-a",
    }
    out = redact_kubernetes_payload(secret)
    annotations = out["metadata"]["annotations"]
    assert annotations[LAST_APPLIED_ANNOTATION].startswith(REDACTED_PREFIX)
    assert annotations["owner"] == redact_secret_value("team-a")
    assert _TLS_KEY_B64 not in str(out)
    # The annotation on a non-Secret object stays as it is.
    config_map = {"kind": "ConfigMap", "metadata": {"annotations": {LAST_APPLIED_ANNOTATION: "x"}}}
    assert redact_kubernetes_payload(config_map) == config_map


def test_every_annotation_value_on_secret_is_redacted_keys_kept() -> None:
    """Any annotation can hold a copy of the manifest, so all values are hidden."""
    secret = _make_secret()
    secret["metadata"]["annotations"] = {
        "owner": "platform-group",
        "deploy-tool.example/original": f'{{"data":{{"app-token":"{_APP_TOKEN_B64}"}}}}',
    }
    out = redact_kubernetes_payload(secret)
    annotations = out["metadata"]["annotations"]
    assert set(annotations) == {"owner", "deploy-tool.example/original"}
    assert all(value.startswith(REDACTED_PREFIX) for value in annotations.values())
    assert _APP_TOKEN_B64 not in str(out)
    assert "platform-group" not in str(out)
    # The same annotations on a non-Secret object stay as they are.
    config_map = {"kind": "ConfigMap", "metadata": {"annotations": dict(annotations)}}
    config_map["metadata"]["annotations"]["owner"] = "platform-group"
    assert redact_kubernetes_payload(config_map) == config_map


def test_nested_secret_deep_in_structure_is_caught() -> None:
    nested = {"outer": {"inner": [{"wrap": _make_secret()}]}}
    out = redact_kubernetes_payload(nested)
    assert out["outer"]["inner"][0]["wrap"]["data"]["app-token"] == redact_secret_value(
        _APP_TOKEN_B64
    )
    assert _APP_TOKEN_B64 not in str(out)


def test_non_secret_object_is_untouched() -> None:
    """A ConfigMap-shaped object (has ``data`` but kind != Secret) is not redacted."""
    cm = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "data": {"log-level": "debug", "feature-flag": "on"},
    }
    assert redact_kubernetes_payload(cm) == cm


def test_input_is_not_mutated() -> None:
    original = _make_secret()
    snapshot = {"tls.key": _TLS_KEY_B64, "app-token": _APP_TOKEN_B64}
    redact_kubernetes_payload(original)
    assert original["data"] == snapshot


def test_scalars_pass_through() -> None:
    assert redact_kubernetes_payload("x") == "x"
    assert redact_kubernetes_payload(7) == 7
    assert redact_kubernetes_payload(None) is None


# ---------------------------------------------------------------------------
# custom_resource_row -- single CR read of a Secret surfaces redacted data
# ---------------------------------------------------------------------------


def test_custom_resource_row_secret_surfaces_redacted_data_with_digest() -> None:
    row = custom_resource_row(_make_secret(with_string_data=True))
    assert row["kind"] == "Secret"
    assert row["name"] == "app-secret"
    # Secret-only fields present, values redacted (key inventory kept).
    assert set(row["data"]) == {"tls.key", "app-token"}
    assert row["data"]["tls.key"].startswith(REDACTED_PREFIX)
    assert row["string_data"]["config.ini"].startswith(REDACTED_PREFIX)
    assert _TLS_KEY_B64 not in str(row)
    assert _APP_TOKEN_B64 not in str(row)
    assert _STRINGDATA_PLAINTEXT not in str(row)


def test_custom_resource_row_secret_keeps_annotation_keys_but_hides_values() -> None:
    """A Secret row shows its annotation keys, never their values."""
    secret = _make_secret()
    secret["metadata"]["annotations"] = {
        LAST_APPLIED_ANNOTATION: f'{{"data":{{"tls.key":"{_TLS_KEY_B64}"}}}}',
        "owner": "platform-group",
        "deploy-tool.example/original": f'{{"data":{{"app-token":"{_APP_TOKEN_B64}"}}}}',
    }
    row = custom_resource_row(secret)
    assert set(row["annotations"]) == {"owner", "deploy-tool.example/original"}
    assert row["annotations"]["owner"] == redact_secret_value("platform-group")
    assert all(value.startswith(REDACTED_PREFIX) for value in row["annotations"].values())
    assert row["annotations_truncated"] is False
    assert row["status_excerpt"] is None
    assert row["data"]["tls.key"].startswith(REDACTED_PREFIX)
    assert _TLS_KEY_B64 not in str(row)
    assert _APP_TOKEN_B64 not in str(row)
    assert "platform-group" not in str(row)


def test_custom_resource_row_non_secret_has_no_data_fields() -> None:
    row = custom_resource_row(
        {"apiVersion": "v1", "kind": "IPAddressPool", "metadata": {"name": "default"}}
    )
    assert "data" not in row
    assert "string_data" not in row


# ---------------------------------------------------------------------------
# Wired handler path -- k8s.cr.info / k8s.cr.list projecting a raw Secret
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cr_info_of_secret_returns_no_bytes_but_keeps_keys() -> None:
    connector = _make_connector()
    api_client = MagicMock(close=AsyncMock(), call_api=AsyncMock(return_value=_make_secret()))
    with patch(
        "kubernetes_asyncio.config.new_client_from_config_dict",
        new_callable=AsyncMock,
        return_value=api_client,
    ):
        result = await connector.k8s_cr_info(
            _make_operator(),
            _TARGET,
            {
                "group": "",
                "version": "v1",
                "plural": "secrets",
                "name": "app-secret",
                "namespace": "team-a",
            },
        )

    assert result["kind"] == "Secret"
    assert set(result["data"]) == {"tls.key", "app-token"}
    assert result["data"]["tls.key"] == redact_secret_value(_TLS_KEY_B64)
    assert _TLS_KEY_B64 not in str(result)
    assert _APP_TOKEN_B64 not in str(result)


@pytest.mark.asyncio
async def test_cr_list_of_secrets_returns_no_bytes_in_envelope() -> None:
    connector = _make_connector()
    # The API server does not repeat ``kind`` on the items of a SecretList;
    # only the list carries it. The rows must still be redacted.
    items = []
    for _ in range(2):
        item = _make_secret(namespace="team-a")
        del item["kind"]
        del item["apiVersion"]
        items.append(item)
    list_resp = {"apiVersion": "v1", "kind": "SecretList", "items": items}
    api_client = MagicMock(close=AsyncMock(), call_api=AsyncMock(return_value=list_resp))
    with patch(
        "kubernetes_asyncio.config.new_client_from_config_dict",
        new_callable=AsyncMock,
        return_value=api_client,
    ):
        result = await connector.k8s_cr_list(
            _make_operator(),
            _TARGET,
            {"group": "", "version": "v1", "plural": "secrets", "namespace": "team-a"},
        )

    assert result["total"] == 2
    for row in result["rows"]:
        assert row["kind"] == "Secret"
        assert row["data"]["tls.key"] == redact_secret_value(_TLS_KEY_B64)
    # No base64 value survives anywhere in the rows/total envelope.
    assert _TLS_KEY_B64 not in str(result)
    assert _APP_TOKEN_B64 not in str(result)


# ---------------------------------------------------------------------------
# HelmChart values (k3s / RKE2 ``helm.cattle.io/v1``)
# ---------------------------------------------------------------------------

_CHART_VALUES_TEXT = "adminPassword: made-up-chart-values-4471"
_CHART_SET_VALUE = "made-up-set-value-8832"


def _make_helm_chart(*, with_kind: bool = True) -> dict[str, Any]:
    chart: dict[str, Any] = {
        "apiVersion": "helm.cattle.io/v1",
        "metadata": {"name": "meho", "namespace": "kube-system"},
        "spec": {
            "chart": "https://charts.example/meho-1.4.0.tgz",
            "version": "1.4.0",
            "targetNamespace": "meho",
            "valuesContent": _CHART_VALUES_TEXT,
            "set": {"image.tag": "1.4.0", "adminPassword": _CHART_SET_VALUE},
        },
    }
    if with_kind:
        chart["kind"] = "HelmChart"
    return chart


def test_helm_chart_values_are_redacted_and_the_rest_kept() -> None:
    out = redact_kubernetes_payload(_make_helm_chart())
    spec = out["spec"]
    assert spec["valuesContent"] == redact_secret_value(_CHART_VALUES_TEXT)
    assert set(spec["set"]) == {"image.tag", "adminPassword"}
    assert spec["set"]["adminPassword"] == redact_secret_value(_CHART_SET_VALUE)
    assert spec["set"]["image.tag"].startswith(REDACTED_PREFIX)
    assert spec["chart"] == "https://charts.example/meho-1.4.0.tgz"
    assert spec["version"] == "1.4.0"
    assert spec["targetNamespace"] == "meho"
    assert out["metadata"] == {"name": "meho", "namespace": "kube-system"}
    blob = str(out)
    assert _CHART_VALUES_TEXT not in blob
    assert _CHART_SET_VALUE not in blob


def test_helm_chart_list_items_without_kind_are_redacted() -> None:
    envelope = {
        "kind": "HelmChartList",
        "apiVersion": "helm.cattle.io/v1",
        "metadata": {"continue": ""},
        "items": [_make_helm_chart(with_kind=False), _make_helm_chart()],
    }
    out = redact_kubernetes_payload(envelope)
    for item in out["items"]:
        assert item["spec"]["valuesContent"].startswith(REDACTED_PREFIX)
        assert item["spec"]["set"]["adminPassword"].startswith(REDACTED_PREFIX)
    assert _CHART_VALUES_TEXT not in str(out)


def test_helm_chart_without_values_is_unchanged() -> None:
    chart = _make_helm_chart()
    del chart["spec"]["valuesContent"]
    del chart["spec"]["set"]
    assert redact_kubernetes_payload(chart) == chart


def test_values_fields_on_another_kind_are_untouched() -> None:
    """Only a ``HelmChart`` has Helm values; the same field names elsewhere stay."""
    other = {
        "kind": "Workflow",
        "spec": {"valuesContent": "not: a-chart", "set": {"x": "1"}},
    }
    assert redact_kubernetes_payload(other) == other


def test_helm_chart_input_is_not_mutated() -> None:
    original = _make_helm_chart()
    redact_kubernetes_payload(original)
    assert original["spec"]["valuesContent"] == _CHART_VALUES_TEXT
    assert original["spec"]["set"]["adminPassword"] == _CHART_SET_VALUE


def _chart_with_saved_manifest(*, with_kind: bool = True) -> dict[str, Any]:
    """A chart made with ``kubectl apply``: its annotation repeats the manifest."""
    chart = _make_helm_chart(with_kind=with_kind)
    chart["metadata"]["annotations"] = {
        LAST_APPLIED_ANNOTATION: json.dumps(_make_helm_chart()),
        "owner": "platform-group",
    }
    return chart


def test_helm_chart_annotation_values_are_redacted_keys_kept() -> None:
    """The last-applied annotation holds the chart values too, so no value is shown."""
    out = redact_kubernetes_payload(_chart_with_saved_manifest())

    annotations = out["metadata"]["annotations"]
    assert set(annotations) == {LAST_APPLIED_ANNOTATION, "owner"}
    assert all(value.startswith(REDACTED_PREFIX) for value in annotations.values())
    assert annotations["owner"] == redact_secret_value("platform-group")
    assert out["metadata"]["name"] == "meho"
    blob = json.dumps(out)
    assert _CHART_VALUES_TEXT not in blob
    assert _CHART_SET_VALUE not in blob


def test_helm_chart_list_item_annotation_values_are_redacted() -> None:
    """A kind-less list item with a saved manifest is masked like a named chart."""
    chart_list = {
        "kind": "HelmChartList",
        "apiVersion": "helm.cattle.io/v1",
        "metadata": {},
        "items": [_chart_with_saved_manifest(with_kind=False)],
    }
    out = redact_kubernetes_payload(chart_list)

    annotations = out["items"][0]["metadata"]["annotations"]
    assert set(annotations) == {LAST_APPLIED_ANNOTATION, "owner"}
    assert all(value.startswith(REDACTED_PREFIX) for value in annotations.values())
    assert _CHART_VALUES_TEXT not in json.dumps(out)


# ---------------------------------------------------------------------------
# Wired handler path -- k8s.cr.info / k8s.cr.list projecting a HelmChart
# ---------------------------------------------------------------------------

_CHART_CR_PARAMS = {"group": "helm.cattle.io", "version": "v1", "plural": "helmcharts"}


def _assert_chart_row_has_no_values(row: dict[str, Any]) -> None:
    """The row keeps the chart's name, version and keys, but no values text."""
    assert row["kind"] == "HelmChart"
    assert row["name"] == "meho"
    spec = json.loads(row["spec_excerpt"])
    assert spec["version"] == "1.4.0"
    assert spec["targetNamespace"] == "meho"
    assert spec["valuesContent"] == redact_secret_value(_CHART_VALUES_TEXT)
    assert set(spec["set"]) == {"image.tag", "adminPassword"}
    assert spec["set"]["adminPassword"] == redact_secret_value(_CHART_SET_VALUE)
    assert set(row["annotations"]) == {"owner"}
    assert row["annotations"]["owner"] == redact_secret_value("platform-group")
    blob = json.dumps(row)
    assert _CHART_VALUES_TEXT not in blob
    assert _CHART_SET_VALUE not in blob
    assert "platform-group" not in blob


def test_custom_resource_row_helm_chart_masks_values_and_annotations() -> None:
    _assert_chart_row_has_no_values(custom_resource_row(_chart_with_saved_manifest()))


def test_custom_resource_row_helm_chart_without_kind_is_not_masked_by_name() -> None:
    """Only the ``kind`` decides; a list item gets it from the envelope first."""
    row = custom_resource_row(_chart_with_saved_manifest(with_kind=False))
    assert row["kind"] is None
    spec = json.loads(row["spec_excerpt"])
    # No chart placeholder; the secret-named field in the text is still hidden.
    assert not spec["valuesContent"].startswith(REDACTED_PREFIX)
    assert spec["valuesContent"] == 'adminPassword: "[REDACTED:param_name]"'
    assert spec["set"]["image.tag"] == "1.4.0"


@pytest.mark.asyncio
async def test_cr_info_of_helm_chart_returns_no_values_text() -> None:
    connector = _make_connector()
    api_client = MagicMock(close=AsyncMock())
    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=api_client,
        ),
        patch("meho_backplane.connectors.kubernetes.connector.client.CustomObjectsApi") as co_cls,
    ):
        co_cls.return_value.get_namespaced_custom_object = AsyncMock(
            return_value=_chart_with_saved_manifest()
        )
        result = await connector.k8s_cr_info(
            _make_operator(),
            _TARGET,
            {**_CHART_CR_PARAMS, "name": "meho", "namespace": "kube-system"},
        )

    _assert_chart_row_has_no_values(result)


@pytest.mark.asyncio
async def test_cr_list_of_helm_charts_returns_no_values_text_in_envelope() -> None:
    connector = _make_connector()
    # The API server leaves ``kind`` off the items of a HelmChartList;
    # only the list carries it. The rows must still be masked.
    list_resp = {
        "apiVersion": "helm.cattle.io/v1",
        "kind": "HelmChartList",
        "metadata": {"continue": ""},
        "items": [
            _chart_with_saved_manifest(with_kind=False),
            _chart_with_saved_manifest(),
        ],
    }
    api_client = MagicMock(close=AsyncMock())
    with (
        patch(
            "kubernetes_asyncio.config.new_client_from_config_dict",
            new_callable=AsyncMock,
            return_value=api_client,
        ),
        patch("meho_backplane.connectors.kubernetes.connector.client.CustomObjectsApi") as co_cls,
    ):
        co_cls.return_value.list_cluster_custom_object = AsyncMock(return_value=list_resp)
        result = await connector.k8s_cr_list(_make_operator(), _TARGET, dict(_CHART_CR_PARAMS))

    assert result["total"] == 2
    for row in result["rows"]:
        _assert_chart_row_has_no_values(row)
    assert _CHART_VALUES_TEXT not in json.dumps(result)


# ---------------------------------------------------------------------------
# VKS clusters and cluster classes
# ---------------------------------------------------------------------------

_PROXY_PASSWORD = "made-up-proxy-password-6620"
_CAPI_VERSION = "cluster.x-k8s.io/v1beta2"


def _vks_cluster() -> dict[str, Any]:
    secret = {"name": "proxy", "value": {"password": _PROXY_PASSWORD}, "definitionFrom": "inline"}
    text_secret = {"name": "proxyPassword", "value": _PROXY_PASSWORD}
    pool = {"name": "pool-1", "replicas": 2, "variables": {"overrides": [text_secret]}}
    return {
        "apiVersion": _CAPI_VERSION,
        "kind": "Cluster",
        "metadata": {
            "name": "demo-a",
            "annotations": {LAST_APPLIED_ANNOTATION: f'{{"value":"{_PROXY_PASSWORD}"}}'},
        },
        "spec": {
            "topology": {
                "version": "v1.34.1",
                "variables": [
                    {"name": "vmClass", "value": "medium"},
                    {"name": "storageClass", "value": "gold"},
                    secret,
                ],
                "controlPlane": {"replicas": 3, "variables": {"overrides": [secret]}},
                "workers": {"machineDeployments": [pool], "machinePools": [pool]},
            }
        },
        "status": {"phase": "Provisioned"},
    }


def test_vks_cluster_variables_are_redacted_and_the_rest_kept() -> None:
    cluster = _vks_cluster()
    out = redact_kubernetes_payload(cluster)
    topology = out["spec"]["topology"]
    assert topology["variables"][:2] == [
        {"name": "vmClass", "value": "medium"},
        {"name": "storageClass", "value": "gold"},
    ]
    masked = {
        "name": "proxy",
        "value": {"password": redact_secret_value(_PROXY_PASSWORD)},
        "definitionFrom": "inline",
    }
    assert topology["variables"][2] == masked
    assert topology["controlPlane"] == {"replicas": 3, "variables": {"overrides": [masked]}}
    assert (topology["version"], out["status"]) == ("v1.34.1", {"phase": "Provisioned"})
    assert topology["workers"]["machineDeployments"][0]["replicas"] == 2
    assert out["metadata"]["annotations"][LAST_APPLIED_ANNOTATION].startswith(REDACTED_PREFIX)
    assert _PROXY_PASSWORD not in json.dumps(out)
    assert cluster == _vks_cluster(), "the input must not change"


@pytest.mark.parametrize("named", [True, False], ids=["named-items", "kind-less-items"])
def test_vks_cluster_list_items_are_redacted(named: bool) -> None:
    item = _vks_cluster()
    if not named:
        del item["kind"], item["apiVersion"]
    envelope = {"apiVersion": _CAPI_VERSION, "kind": "ClusterList", "items": [item]}
    out = redact_kubernetes_payload(envelope)
    assert out["items"][0]["metadata"]["name"] == "demo-a"
    assert _PROXY_PASSWORD not in json.dumps(out)


@pytest.mark.parametrize(
    "variables",
    [
        _PROXY_PASSWORD,
        {"proxy": _PROXY_PASSWORD},
        {"overrides": _PROXY_PASSWORD},
        {"overrides": {"proxy": {"password": _PROXY_PASSWORD}}},
        [_PROXY_PASSWORD],
        [[_PROXY_PASSWORD]],
        [{"value": _PROXY_PASSWORD}],
        [{"name": ["vmClass"], "value": _PROXY_PASSWORD}],
        [{"name": {"x": _PROXY_PASSWORD}}],
        [{"name": "vmClass", "value": {"x": _PROXY_PASSWORD}}],
        [{"name": "proxy", "other": _PROXY_PASSWORD}],
    ],
)
def test_vks_variables_of_an_unexpected_shape_are_redacted(variables: Any) -> None:
    cluster = {
        "apiVersion": _CAPI_VERSION,
        "kind": "Cluster",
        "spec": {"topology": {"variables": variables}},
    }
    assert _PROXY_PASSWORD not in json.dumps(redact_kubernetes_payload(cluster))


def test_vks_cluster_without_variables_is_unchanged() -> None:
    for spec in (None, "text", {}, {"topology": None}, {"topology": {"variables": None}}):
        cluster = {"apiVersion": _CAPI_VERSION, "kind": "Cluster", "spec": spec}
        assert redact_kubernetes_payload(cluster) == cluster


def test_a_cluster_of_another_vendor_is_untouched() -> None:
    other = {
        "apiVersion": "postgresql.example/v1",
        "kind": "Cluster",
        "metadata": {"name": "db", "annotations": {"owner": "platform-group"}},
        "spec": {"variables": [{"name": "size", "value": "small"}]},
    }
    assert redact_kubernetes_payload(other) == other


# ---------------------------------------------------------------------------
# VMware Private AI Services
# ---------------------------------------------------------------------------

_PAIS_VERSION = "pais.vmware.com/v1alpha1"
_PAIS_SECRET = "made-up-pais-value-7731"
_PAIS_ENV = [{"name": "TOKEN", "value": _PAIS_SECRET}]


def _pais_object(kind: str) -> dict[str, Any]:
    """Every field of the vendor's reference that can hold a secret, with one in it."""
    annotations = {LAST_APPLIED_ANNOTATION: f'{{"value":"{_PAIS_SECRET}"}}'}
    parts: dict[str, dict[str, Any]] = {
        "PAISConfiguration": {
            "spec": {
                "defaultStorageClassName": "gold",
                "database": {"username": _PAIS_SECRET, "passwordRef": {"name": _PAIS_SECRET}},
                "runtimeConfig": {"env": _PAIS_ENV, "apiRuntimeConfig": {"env": _PAIS_ENV}},
                "observability": {"llmTraces": {"endpoint": _PAIS_SECRET}},
                "clientTls": {"proxy": {"httpProxy": _PAIS_SECRET}},
            },
            "status": {
                "databaseRequired": True,
                "gpuOperator": {"driverType": "OSS", "clusterPolicySpec": _PAIS_SECRET},
            },
        },
        "ModelEndpoint": {
            "spec": {
                "defaultStorageClassName": "gold",
                "replicas": 2,
                "model": {"ociRef": "registry.test.invalid/demo:1"},
                "inferenceServerCustomization": {
                    "cliArgs": ["--api-key", _PAIS_SECRET],
                    "envVars": _PAIS_ENV,
                    "env": _PAIS_ENV,
                },
                "overrides": _PAIS_SECRET,
            },
            "status": {"controllerVersion": "3.1.0"},
        },
    }
    head = {"apiVersion": _PAIS_VERSION, "kind": kind}
    return {**head, "metadata": {"name": "demo", "annotations": annotations}, **parts[kind]}


@pytest.mark.parametrize("kind", ["PAISConfiguration", "ModelEndpoint"])
def test_private_ai_objects_are_redacted_and_the_rest_kept(kind: str) -> None:
    item = _pais_object(kind)
    out = redact_kubernetes_payload(item)
    assert _PAIS_SECRET not in json.dumps(out)
    assert item == _pais_object(kind), "the input must not change"
    assert out["metadata"]["name"] == "demo"
    assert out["metadata"]["annotations"][LAST_APPLIED_ANNOTATION].startswith(REDACTED_PREFIX)
    assert out["spec"]["defaultStorageClassName"] == "gold"
    masked = {"name": "TOKEN", "value": redact_secret_value(_PAIS_SECRET)}
    if kind == "PAISConfiguration":
        assert out["spec"]["runtimeConfig"]["apiRuntimeConfig"] == {"env": [masked]}
        assert out["status"]["databaseRequired"] is True
        assert out["status"]["gpuOperator"]["driverType"] == "OSS"
    else:
        assert out["spec"]["inferenceServerCustomization"]["envVars"] == [masked]
        assert (out["spec"]["replicas"], out["spec"]["model"]) == (2, item["spec"]["model"])
        assert out["status"] == {"controllerVersion": "3.1.0"}


@pytest.mark.parametrize("kind", ["PAISConfiguration", "ModelEndpoint"])
@pytest.mark.parametrize("named", [True, False], ids=["named-items", "kind-less-items"])
def test_private_ai_list_items_are_redacted(kind: str, named: bool) -> None:
    item = _pais_object(kind)
    if not named:
        del item["kind"], item["apiVersion"]
    out = redact_kubernetes_payload(
        {"apiVersion": _PAIS_VERSION, "kind": f"{kind}List", "items": [item]}
    )
    assert out["items"][0]["metadata"]["name"] == "demo"
    assert _PAIS_SECRET not in json.dumps(out)


@pytest.mark.parametrize(
    "env",
    [
        _PAIS_SECRET,
        {"TOKEN": _PAIS_SECRET},
        [_PAIS_SECRET],
        [[_PAIS_SECRET]],
        [{"name": [_PAIS_SECRET]}],
        [{"name": "TOKEN", "valueFrom": {"name": _PAIS_SECRET}}],
    ],
)
def test_private_ai_env_of_an_unexpected_shape_is_redacted(env: Any) -> None:
    for spec in ({"envVars": env}, {"inferenceServerCustomization": {"envVars": env}}):
        item = {"apiVersion": _PAIS_VERSION, "kind": "ModelEndpoint", "spec": spec}
        assert _PAIS_SECRET not in json.dumps(redact_kubernetes_payload(item))


def test_private_ai_objects_without_values_are_unchanged() -> None:
    for spec in (None, "text", [], {}, {"database": None}, {"runtimeConfig": {"env": []}}):
        item = {"apiVersion": _PAIS_VERSION, "kind": "PAISConfiguration", "spec": spec}
        assert redact_kubernetes_payload(item) == item


@pytest.mark.parametrize("kind", ["PAISConfiguration", "ModelEndpoint"])
async def test_a_custom_resource_read_of_a_private_ai_object_holds_no_secret(kind: str) -> None:
    connector = _make_connector()
    params = {
        "group": "pais.vmware.com",
        "version": "v1alpha1",
        "plural": f"{kind.lower()}s",
        "fields": ["spec.overrides", "spec.database", "status.gpuOperator"],
    }
    # The API server leaves ``kind`` off the items of a list.
    bare = {k: v for k, v in _pais_object(kind).items() if k not in ("kind", "apiVersion")}
    listed = {"apiVersion": _PAIS_VERSION, "kind": f"{kind}List", "metadata": {}, "items": [bare]}
    api = MagicMock(
        list_cluster_custom_object=AsyncMock(return_value=listed),
        get_namespaced_custom_object=AsyncMock(return_value=_pais_object(kind)),
    )
    module = "meho_backplane.connectors.kubernetes.connector"
    with (
        patch.object(connector, "_get_api_client", AsyncMock()),
        patch(f"{module}.client.CustomObjectsApi", return_value=api),
    ):
        rows = (await connector.k8s_cr_list(_make_operator(), _TARGET, params))["rows"]
        one = await connector.k8s_cr_info(
            _make_operator(), _TARGET, {**params, "name": "demo", "namespace": "team-a"}
        )
    assert len(rows) == 1
    for row in (*rows, one):
        assert row["name"] == "demo"
        assert "gold" in row["spec_excerpt"]
        assert _PAIS_SECRET not in json.dumps(row)


def test_a_model_endpoint_of_another_vendor_is_untouched() -> None:
    other = {
        "apiVersion": "models.example/v1",
        "kind": "ModelEndpoint",
        "metadata": {"annotations": {"owner": "platform-group"}},
        "spec": {"database": {"size": "small"}},
    }
    assert redact_kubernetes_payload(other) == other


def test_older_vks_cluster_proxy_settings_are_redacted() -> None:
    cluster = {
        "apiVersion": "run.tanzu.vmware.com/v1alpha3",
        "kind": "TanzuKubernetesCluster",
        "metadata": {"annotations": {LAST_APPLIED_ANNOTATION: _PROXY_PASSWORD}},
        "spec": {
            "topology": {"controlPlane": {"vmClass": "small"}},
            "settings": {"network": {"proxy": {"httpProxy": _PROXY_PASSWORD, "noProxy": None}}},
        },
    }
    out = redact_kubernetes_payload(cluster)
    assert out["spec"]["topology"] == cluster["spec"]["topology"]  # type: ignore[index]
    assert out["spec"]["settings"]["network"]["proxy"]["httpProxy"].startswith(REDACTED_PREFIX)
    assert _PROXY_PASSWORD not in json.dumps(out)


def test_cluster_class_values_are_redacted_and_names_and_types_kept() -> None:
    schema = {
        "openAPIV3Schema": {
            "type": "object",
            "default": {"password": _PROXY_PASSWORD},
            "properties": {
                # A setting may itself be called "default".
                "default": {"type": "string", "example": _PROXY_PASSWORD},
                "users": {"type": "array", "items": {"type": "string", "default": _PROXY_PASSWORD}},
            },
        }
    }
    cluster_class = {
        "apiVersion": _CAPI_VERSION,
        "kind": "ClusterClass",
        "metadata": {"name": "own", "annotations": {LAST_APPLIED_ANNOTATION: _PROXY_PASSWORD}},
        "spec": {
            "variables": [{"name": "proxy", "required": True, "schema": schema}],
            "patches": [
                {
                    "name": "p",
                    "definitions": [
                        {
                            "jsonPatches": [
                                {"op": "add", "path": "/a", "value": _PROXY_PASSWORD},
                                {"op": "add", "valueFrom": {"template": _PROXY_PASSWORD}},
                            ]
                        }
                    ],
                }
            ],
        },
        "status": {
            "variables": [{"name": "proxy", "definitions": [{"from": "inline", "schema": schema}]}]
        },
    }
    for value in (cluster_class, {"kind": "ClusterClassList", "items": [cluster_class]}):
        assert _PROXY_PASSWORD not in json.dumps(redact_kubernetes_payload(value))
    out = redact_kubernetes_payload(cluster_class)
    variable = out["spec"]["variables"][0]
    assert (variable["name"], variable["required"]) == ("proxy", True)
    properties = variable["schema"]["openAPIV3Schema"]["properties"]
    assert (properties["default"]["type"], properties["users"]["type"]) == ("string", "array")
    assert out["spec"]["patches"][0]["definitions"][0]["jsonPatches"][0]["path"] == "/a"


# ---------------------------------------------------------------------------
# VM Service virtual machines
# ---------------------------------------------------------------------------

_VM_VERSION = "vmoperator.vmware.com/v1alpha5"
_VM_SECRET = "made-up-vm-value-5521"


def _vm_object() -> dict[str, Any]:
    """The places where the vendor's schema takes a value as plain text."""
    return {
        "apiVersion": _VM_VERSION,
        "kind": "VirtualMachine",
        "metadata": {"name": "demo", "annotations": {LAST_APPLIED_ANNOTATION: _VM_SECRET}},
        "spec": {
            "className": "gpu-large",
            "bootstrap": {
                "cloudInit": {
                    "cloudConfig": {
                        "runcmd": [["login", _VM_SECRET]],
                        "write_files": [{"path": "/x", "content": _VM_SECRET}],
                    }
                },
                "vAppConfig": {"properties": [{"key": "pw", "value": {"value": _VM_SECRET}}]},
            },
        },
        "status": {"powerState": "PoweredOn"},
    }


@pytest.mark.parametrize("shape", ["alone", "named-items", "kind-less-items"])
def test_virtual_machines_are_redacted_and_the_rest_kept(shape: str) -> None:
    item = _vm_object()
    if shape == "alone":
        out = redact_kubernetes_payload(item)
    else:
        if shape == "kind-less-items":
            del item["kind"], item["apiVersion"]
        listed = {"apiVersion": _VM_VERSION, "kind": "VirtualMachineList", "items": [item]}
        out = redact_kubernetes_payload(listed)["items"][0]
    assert _VM_SECRET not in json.dumps(out)
    assert item["spec"] == _vm_object()["spec"], "the input must not change"
    assert (out["metadata"]["name"], out["spec"]["className"]) == ("demo", "gpu-large")
    assert out["status"] == {"powerState": "PoweredOn"}
    assert list(out["spec"]["bootstrap"]) == ["cloudInit", "vAppConfig"]


def test_a_virtual_machine_of_another_product_is_unchanged() -> None:
    item = {**_vm_object(), "apiVersion": "kubevirt.io/v1"}
    assert redact_kubernetes_payload(item) == item


@pytest.mark.parametrize("spec", [None, "text", [], {}, {"bootstrap": None}])
def test_a_virtual_machine_without_settings_is_unchanged(spec: Any) -> None:
    item = {"apiVersion": _VM_VERSION, "kind": "VirtualMachine", "spec": spec}
    assert redact_kubernetes_payload(item) == item


async def test_a_custom_resource_read_of_a_virtual_machine_holds_no_secret() -> None:
    connector = _make_connector()
    params = {
        "group": "vmoperator.vmware.com",
        "version": "v1alpha5",
        "plural": "virtualmachines",
        "fields": ["spec.bootstrap"],
    }
    # The API server leaves ``kind`` off the items of a list.
    bare = {k: v for k, v in _vm_object().items() if k not in ("kind", "apiVersion")}
    head = {"apiVersion": _VM_VERSION, "kind": "VirtualMachineList", "metadata": {}}
    api = MagicMock(
        list_cluster_custom_object=AsyncMock(return_value={**head, "items": [bare]}),
        get_namespaced_custom_object=AsyncMock(return_value=_vm_object()),
    )
    module = "meho_backplane.connectors.kubernetes.connector"
    with (
        patch.object(connector, "_get_api_client", AsyncMock()),
        patch(f"{module}.client.CustomObjectsApi", return_value=api),
    ):
        rows = (await connector.k8s_cr_list(_make_operator(), _TARGET, params))["rows"]
        one = await connector.k8s_cr_info(
            _make_operator(), _TARGET, {**params, "name": "demo", "namespace": "team-a"}
        )
    assert len(rows) == 1
    for row in (*rows, one):
        assert "gpu-large" in row["spec_excerpt"]
        assert "PoweredOn" in row["status_excerpt"]
        assert _VM_SECRET not in json.dumps(row)
