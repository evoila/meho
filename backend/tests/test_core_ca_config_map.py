# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``secrets`` Job writes the CA of the made TLS Secret into a ConfigMap.

The chart makes the ConfigMap ``<release>-core-ca`` empty; the Job fills key
``ca.crt`` with the one self-signed CA that signed the server certificate,
and with nothing else. The chart side is in ``test_chart_core_secrets.py``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from kubernetes_asyncio.client.exceptions import ApiException
from pydantic import ValidationError

from meho_backplane.core.secrets import (
    CoreSecretsError,
    KubernetesSecretStore,
    Plan,
    reconcile,
)
from meho_backplane.core.tls import install_ca, self_signed_tls

_TLS = "rel-core-tls"
_CA_MAP = "rel-core-ca"
_PLAN = Plan.model_validate(
    {"make": [{"name": _TLS, "kind": "tls", "host": "meho.test", "ca_config_map": _CA_MAP}]}
)


class FakeStore:
    """In-memory Secrets and ConfigMaps for the Job."""

    def __init__(
        self,
        secrets: Mapping[str, Mapping[str, str]] | None = None,
        config_maps: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self.secrets = {name: dict(data) for name, data in (secrets or {}).items()}
        self.config_maps = {name: dict(data) for name, data in (config_maps or {}).items()}

    async def read_keys(self, name: str) -> frozenset[str] | None:
        secret = self.secrets.get(name)
        return None if secret is None else frozenset(secret)

    async def create(self, name: str, data: Mapping[str, str], secret_type: str) -> bool:
        if name in self.secrets:
            return False
        self.secrets[name] = dict(data)
        return True

    async def read_data(self, name: str) -> dict[str, str] | None:
        secret = self.secrets.get(name)
        return None if secret is None else dict(secret)

    async def fill_config_map(self, name: str, data: Mapping[str, str | None]) -> bool:
        config_map = self.config_maps.get(name)
        if config_map is None:
            return False
        for key, value in data.items():
            if value is None:
                config_map.pop(key, None)
            else:
                config_map[key] = value
        return True


def _cert(
    subject: str, key: ec.EllipticCurvePrivateKey, issuer: str, issuer_key: Any, *, ca: bool
) -> x509.Certificate:
    start = datetime.now(UTC) - timedelta(minutes=5)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .sign(issuer_key, hashes.SHA256())
    )


def _pem(cert: x509.Certificate) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _chain_secret() -> dict[str, str]:
    """A customer's shape: root CA, intermediate CA, server certificate."""
    root_key, mid_key, leaf_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(3))
    root = _cert("Root", root_key, "Root", root_key, ca=True)
    mid = _cert("Mid", mid_key, "Root", root_key, ca=True)
    leaf = _cert("meho.test", leaf_key, "Mid", mid_key, ca=False)
    return {"tls.crt": _pem(leaf), "tls.key": "k", "ca.crt": _pem(mid) + _pem(root)}


async def test_fresh_install_fills_the_chart_config_map_with_the_made_ca(
    capfd: pytest.CaptureFixture[str],
) -> None:
    store = FakeStore(config_maps={_CA_MAP: {}})
    await reconcile(_PLAN, store)

    ca = store.config_maps[_CA_MAP]["ca.crt"]
    assert ca == store.secrets[_TLS]["ca.crt"]
    assert set(store.config_maps[_CA_MAP]) == {"ca.crt"}
    assert f'configmap {_CA_MAP}: holds the CA of Secret "{_TLS}"' in capfd.readouterr().out


async def test_before_the_install_the_missing_config_map_is_left_for_the_next_run(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """The pre-install run: Helm has not made the ConfigMap yet."""
    store = FakeStore()
    await reconcile(_PLAN, store)

    assert _TLS in store.secrets
    assert store.config_maps == {}
    assert f"configmap {_CA_MAP}: not there yet" in capfd.readouterr().out


async def test_upgrade_of_an_older_install_fills_the_ca_from_the_kept_secret() -> None:
    kept = self_signed_tls("meho.test")
    store = FakeStore(secrets={_TLS: kept}, config_maps={_CA_MAP: {}})
    await reconcile(_PLAN, store)

    assert store.secrets[_TLS] == kept
    assert store.config_maps[_CA_MAP] == {"ca.crt": kept["ca.crt"]}


async def test_a_private_key_in_ca_crt_never_reaches_the_config_map() -> None:
    made = self_signed_tls("meho.test")
    kept = {**made, "ca.crt": made["ca.crt"] + made["tls.key"]}
    store = FakeStore(secrets={_TLS: kept}, config_maps={_CA_MAP: {}})
    await reconcile(_PLAN, store)

    published = store.config_maps[_CA_MAP]["ca.crt"]
    assert "PRIVATE KEY" not in published
    assert published == made["ca.crt"]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda d: _chain_secret(), id="a-chain-of-two-cas"),
        pytest.param(
            lambda d: {**d, "ca.crt": self_signed_tls("meho.test")["ca.crt"]}, id="another-ca"
        ),
        pytest.param(lambda d: {**d, "ca.crt": d["ca.crt"] * 2}, id="two-certificates"),
        pytest.param(lambda d: {**d, "ca.crt": d["tls.crt"]}, id="the-server-certificate"),
        pytest.param(lambda d: {**d, "ca.crt": ""}, id="empty"),
    ],
)
async def test_any_other_shape_publishes_no_ca_and_says_so(
    change: Any, capfd: pytest.CaptureFixture[str]
) -> None:
    """Also a CA an earlier run wrote goes away, so the ConfigMap never holds a wrong CA."""
    old = self_signed_tls("meho.test")
    store = FakeStore(secrets={_TLS: change(old)}, config_maps={_CA_MAP: {"ca.crt": old["ca.crt"]}})
    await reconcile(_PLAN, store)

    assert store.config_maps[_CA_MAP] == {}
    out = capfd.readouterr().out
    assert f'configmap {_CA_MAP}: holds no CA; Secret "{_TLS}" does not hold one' in out


def test_a_certificate_that_may_not_act_as_a_ca_is_not_published() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    not_ca = _cert("Self", key, "Self", key, ca=False)
    leaf = _cert("meho.test", ec.generate_private_key(ec.SECP256R1()), "Self", key, ca=False)
    assert install_ca({"ca.crt": _pem(not_ca), "tls.crt": _pem(leaf)}) is None


def test_only_the_tls_entry_names_a_ca_config_map() -> None:
    with pytest.raises(ValidationError, match="has no CA"):
        Plan.model_validate(
            {"make": [{"name": "x", "kind": "params-hash", "ca_config_map": _CA_MAP}]}
        )


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status
        self.reason = "Reason"
        self.data = json.dumps({"message": f"status {status} message"}).encode()

    def getheaders(self) -> dict[str, str]:
        return {}


class _ConfigMapApi:
    def __init__(self, status: int | None = None) -> None:
        self.status = status
        self.calls: list[tuple[str, str, Any]] = []

    async def patch_namespaced_config_map(
        self, name: str, namespace: str, body: Any, **kwargs: Any
    ) -> Any:
        assert kwargs == {"_request_timeout": 30}
        self.calls.append((name, namespace, body))
        if self.status is not None:
            raise ApiException(http_resp=_Response(self.status))
        return body


async def test_kubernetes_store_fills_only_the_named_keys() -> None:
    api = _ConfigMapApi()
    store = KubernetesSecretStore(api, "ns")

    assert await store.fill_config_map(_CA_MAP, {"ca.crt": "pem"}) is True
    assert await store.fill_config_map(_CA_MAP, {"ca.crt": None}) is True
    assert api.calls == [
        (_CA_MAP, "ns", {"data": {"ca.crt": "pem"}}),
        (_CA_MAP, "ns", {"data": {"ca.crt": None}}),
    ]


async def test_kubernetes_store_maps_a_missing_config_map_and_reports_errors() -> None:
    assert await KubernetesSecretStore(_ConfigMapApi(404), "ns").fill_config_map("x", {}) is False
    with pytest.raises(CoreSecretsError, match=r'cannot fill ConfigMap "x": HTTP 403 Reason'):
        await KubernetesSecretStore(_ConfigMapApi(403), "ns").fill_config_map("x", {})
