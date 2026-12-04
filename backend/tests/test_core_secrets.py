# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The built-in core's ``secrets`` Job (#4041): make missing Secrets, keep the rest.

The Job runs against a fake Secret store here. The chart side (hooks, rights,
the rendered plan) is covered by ``test_chart_core_secrets.py``. Tests check
the length, alphabet and format of made values, never a fixed value.
"""

from __future__ import annotations

import base64
import json
import re
import string
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from kubernetes_asyncio.client.exceptions import ApiException
from pydantic import ValidationError

from meho_backplane.core import secrets as core_secrets
from meho_backplane.core.secrets import (
    MANAGED_BY_LABELS,
    PLAN_ENV,
    CoreSecretsError,
    KubernetesSecretStore,
    Plan,
    load_plan,
    reconcile,
)
from meho_backplane.core.tls import VALIDITY_DAYS, self_signed_tls

_ALNUM_32 = re.compile(r"^[A-Za-z0-9]{32}$")

_FULL_PLAN: dict[str, Any] = {
    "make": [
        {"name": "rel-core-postgres-superuser", "kind": "postgres-superuser"},
        {"name": "rel-core-postgres-meho", "kind": "postgres-meho", "host": "rel-postgres"},
        {"name": "rel-core-postgres-meho-app", "kind": "postgres-meho-app", "host": "rel-postgres"},
        {"name": "rel-core-postgres-keycloak", "kind": "postgres-keycloak"},
        {"name": "rel-core-keycloak-bootstrap", "kind": "keycloak-bootstrap"},
        {"name": "rel-core-keycloak-admin", "kind": "keycloak-admin"},
        {"name": "rel-core-ui-auth", "kind": "ui-auth"},
        {"name": "rel-core-check-runner", "kind": "check-runner"},
        {"name": "rel-core-approval-handoff", "kind": "approval-handoff"},
        {"name": "rel-core-params-hash", "kind": "params-hash"},
        {"name": "rel-core-broadcast-auth", "kind": "broadcast-auth"},
        {
            "name": "rel-core-tls",
            "kind": "tls",
            "host": "meho.example.org",
            "ca_config_map": "rel-core-ca",
        },
    ],
    "check": [],
}

_EXPECTED_KEYS = {
    "rel-core-postgres-superuser": {"password"},
    "rel-core-postgres-meho": {"password", "url"},
    "rel-core-postgres-meho-app": {"password", "url"},
    "rel-core-postgres-keycloak": {"password"},
    "rel-core-keycloak-bootstrap": {"client_id", "client_secret"},
    "rel-core-keycloak-admin": {"client_secret"},
    "rel-core-ui-auth": {"session_encryption_key", "client_secret"},
    "rel-core-check-runner": {"client_secret"},
    "rel-core-approval-handoff": {"approval_handoff_encryption_key"},
    "rel-core-params-hash": {"params_hash_key"},
    "rel-core-broadcast-auth": {"requirepass"},
    "rel-core-tls": {"tls.crt", "tls.key", "ca.crt"},
}


class FakeStore:
    """In-memory :class:`~meho_backplane.core.secrets.SecretStore`."""

    def __init__(
        self,
        existing: Mapping[str, Mapping[str, str]] | None = None,
        read_errors: Mapping[str, str] | None = None,
        create_conflicts: frozenset[str] = frozenset(),
        config_maps: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self.secrets: dict[str, dict[str, str]] = {k: dict(v) for k, v in (existing or {}).items()}
        # The chart makes the CA ConfigMap, empty, before the Job runs.
        self.config_maps: dict[str, dict[str, str]] = {
            k: dict(v)
            for k, v in ({"rel-core-ca": {}} if config_maps is None else config_maps).items()
        }
        self.value_reads: list[tuple[str, tuple[str, ...]]] = []
        self.types: dict[str, str] = {}
        self.created: list[str] = []
        self.reads: list[str] = []
        self._read_errors = dict(read_errors or {})
        self._create_conflicts = create_conflicts

    async def read_keys(self, name: str) -> frozenset[str] | None:
        self.reads.append(name)
        if name in self._read_errors:
            raise CoreSecretsError(f'cannot read Secret "{name}": {self._read_errors[name]}')
        secret = self.secrets.get(name)
        return None if secret is None else frozenset(secret)

    async def create(self, name: str, data: Mapping[str, str], secret_type: str) -> bool:
        if name in self._create_conflicts:
            return False
        self.secrets[name] = dict(data)
        self.types[name] = secret_type
        self.created.append(name)
        return True

    async def read_values(self, name: str, keys: tuple[str, ...]) -> dict[str, bytes] | None:
        self.value_reads.append((name, keys))
        secret = self.secrets.get(name)
        if secret is None:
            return None
        return {key: secret[key].encode() for key in keys if key in secret}

    async def write_config_map(self, name: str, data: Mapping[str, str]) -> None:
        if name not in self.config_maps:
            raise CoreSecretsError(f'ConfigMap "{name}" does not exist')
        self.config_maps[name].update(data)

    async def delete_config_map(self, name: str) -> bool:
        return self.config_maps.pop(name, None) is not None


def _plan(**overrides: Any) -> Plan:
    return Plan.model_validate({**_FULL_PLAN, **overrides})


def _all_values(store: FakeStore) -> list[str]:
    return [value for name in store.created for value in store.secrets[name].values()]


async def test_fresh_install_makes_every_secret_with_its_keys(
    capfd: pytest.CaptureFixture[str],
) -> None:
    store = FakeStore()
    await reconcile(_plan(), store)

    assert store.created == [entry["name"] for entry in _FULL_PLAN["make"]]
    for name, keys in _EXPECTED_KEYS.items():
        assert set(store.secrets[name]) == keys, name
    assert store.types["rel-core-tls"] == "kubernetes.io/tls"
    assert {store.types[name] for name in store.created if name != "rel-core-tls"} == {"Opaque"}
    out = capfd.readouterr().out
    for name in store.created:
        assert f"secret {name}: created" in out


def _private_key_pem() -> str:
    """A fresh private key in PEM, made at run time."""
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")


def _key_body_lines(pem: str) -> list[str]:
    return [line for line in pem.splitlines() if line and not line.startswith("-----")]


async def test_fresh_install_puts_the_ca_of_the_made_certificate_into_the_config_map(
    capfd: pytest.CaptureFixture[str],
) -> None:
    store = FakeStore()
    await reconcile(_plan(), store)

    tls = store.secrets["rel-core-tls"]
    assert store.config_maps["rel-core-ca"] == {"ca.crt": tls["ca.crt"]}
    leaf = x509.load_pem_x509_certificate(tls["tls.crt"].encode())
    leaf.verify_directly_issued_by(
        x509.load_pem_x509_certificate(store.config_maps["rel-core-ca"]["ca.crt"].encode())
    )
    _strict_check_host(
        tls["tls.crt"], store.config_maps["rel-core-ca"]["ca.crt"], "meho.example.org"
    )
    assert "configmap rel-core-ca: written" in capfd.readouterr().out


async def test_upgrade_of_an_older_install_writes_the_ca_of_the_kept_secret(
    capfd: pytest.CaptureFixture[str],
) -> None:
    store = FakeStore()
    await reconcile(_plan(), store)
    older = {name: dict(data) for name, data in store.secrets.items()}
    store = FakeStore(existing=older)

    await reconcile(_plan(), store)

    assert store.created == []
    assert store.secrets == older
    assert store.config_maps == {"rel-core-ca": {"ca.crt": older["rel-core-tls"]["ca.crt"]}}
    assert "configmap rel-core-ca: written" in capfd.readouterr().out


async def test_old_config_map_with_another_ca_is_overwritten_with_the_right_one() -> None:
    other_ca = self_signed_tls("other.example.org")["ca.crt"]
    store = FakeStore(config_maps={"rel-core-ca": {"ca.crt": other_ca}})
    await reconcile(_plan(), store)

    assert store.config_maps["rel-core-ca"] == {"ca.crt": store.secrets["rel-core-tls"]["ca.crt"]}


async def test_kept_secret_whose_ca_did_not_sign_its_certificate_fails_the_job(
    capfd: pytest.CaptureFixture[str],
) -> None:
    tls = self_signed_tls("meho.example.org")
    other_ca = self_signed_tls("other.example.org")["ca.crt"]
    store = FakeStore(existing={"rel-core-tls": {**tls, "ca.crt": other_ca}})

    with pytest.raises(CoreSecretsError) as caught:
        await reconcile(_plan(), store)

    message = str(caught.value)
    assert message.startswith('Secret "rel-core-tls" key "ca.crt" holds no chain from its')
    assert "-----" not in message
    assert store.created == []
    assert store.config_maps == {"rel-core-ca": {}}
    assert "-----" not in capfd.readouterr().out


def _ca_chain() -> tuple[str, str, str]:
    """A root CA, an intermediate CA and a server certificate, made at run time."""
    from cryptography.hazmat.primitives import hashes

    now = datetime.now(UTC)

    def issue(
        name: str, key: ec.EllipticCurvePrivateKey, signer: ec.EllipticCurvePrivateKey, issuer: str
    ) -> x509.Certificate:
        ca = name != "meho.example.org"
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=not ca,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=ca,
                    crl_sign=ca,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()),
                critical=False,
            )
        )
        if not ca:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False
            ).add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
        return builder.sign(signer, hashes.SHA256())

    root_key, mid_key, leaf_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(3))
    root = issue("Test Root", root_key, root_key, "Test Root")
    mid = issue("Test Intermediate", mid_key, root_key, "Test Root")
    leaf = issue("meho.example.org", leaf_key, mid_key, "Test Intermediate")

    def pem(cert: x509.Certificate) -> str:
        return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    return pem(leaf), pem(mid), pem(root)


def _strict_check(leaf_pem: str, published: str) -> None:
    _strict_check_host(leaf_pem, published, "meho.example.org")


def _strict_check_host(leaf_pem: str, published: str, host: str) -> None:
    """Check the server certificate against the published file, as a TLS client does."""
    from cryptography.x509.verification import PolicyBuilder, Store

    published_certs = x509.load_pem_x509_certificates(published.encode())
    roots = [cert for cert in published_certs if cert.issuer == cert.subject]
    others = [cert for cert in published_certs if cert.issuer != cert.subject]
    verifier = PolicyBuilder().store(Store(roots)).build_server_verifier(x509.DNSName(host))
    verifier.verify(x509.load_pem_x509_certificate(leaf_pem.encode()), others)


async def test_customer_chain_in_tls_crt_publishes_the_chain_up_to_the_root() -> None:
    """A customer's tls.crt holds the server certificate and its intermediate."""
    leaf, mid, root = _ca_chain()
    tls = {"tls.crt": leaf + mid, "tls.key": "k", "ca.crt": root}
    store = FakeStore(existing={"rel-core-tls": tls})

    await reconcile(_plan(), store)

    assert store.config_maps["rel-core-ca"] == {"ca.crt": mid + root}
    _strict_check(leaf, mid + root)


async def test_root_and_intermediate_in_ca_crt_are_both_published() -> None:
    leaf, mid, root = _ca_chain()
    store = FakeStore(
        existing={"rel-core-tls": {"tls.crt": leaf, "tls.key": "k", "ca.crt": root + mid}}
    )

    await reconcile(_plan(), store)

    published = store.config_maps["rel-core-ca"]["ca.crt"]
    assert published == mid + root
    _strict_check(leaf, published)


async def test_certificate_of_ca_crt_outside_the_chain_is_not_published() -> None:
    leaf, mid, root = _ca_chain()
    _, other_mid, other_root = _ca_chain()
    ca = other_root + mid + other_mid + root
    store = FakeStore(existing={"rel-core-tls": {"tls.crt": leaf, "tls.key": "k", "ca.crt": ca}})

    await reconcile(_plan(), store)

    published = store.config_maps["rel-core-ca"]["ca.crt"]
    assert published == mid + root
    assert other_mid not in published
    assert other_root not in published


async def test_ca_crt_without_the_root_fails_the_job() -> None:
    leaf, mid, _ = _ca_chain()
    store = FakeStore(existing={"rel-core-tls": {"tls.crt": leaf, "tls.key": "k", "ca.crt": mid}})

    with pytest.raises(CoreSecretsError) as caught:
        await reconcile(_plan(), store)

    message = str(caught.value)
    assert message.startswith('Secret "rel-core-tls" key "ca.crt" holds no chain from its')
    assert "-----" not in message
    assert store.config_maps == {"rel-core-ca": {}}


async def test_intermediate_without_its_root_in_ca_crt_fails_the_job() -> None:
    leaf, mid, _ = _ca_chain()
    _, _, other_root = _ca_chain()
    store = FakeStore(
        existing={"rel-core-tls": {"tls.crt": leaf + mid, "tls.key": "k", "ca.crt": other_root}}
    )

    with pytest.raises(CoreSecretsError, match="holds no chain from its"):
        await reconcile(_plan(), store)


async def test_ca_with_a_private_key_publishes_the_certificate_only(
    capfd: pytest.CaptureFixture[str],
) -> None:
    tls = self_signed_tls("meho.example.org")
    key = _private_key_pem()
    store = FakeStore(existing={"rel-core-tls": {**tls, "ca.crt": tls["ca.crt"] + key}})

    await reconcile(_plan(), store)

    published = store.config_maps["rel-core-ca"]["ca.crt"]
    assert published == tls["ca.crt"]
    assert "PRIVATE KEY" not in published
    captured = capfd.readouterr()
    for line in _key_body_lines(key):
        assert line not in published
        assert line not in captured.out + captured.err


async def test_ca_with_a_private_key_and_no_certificate_fails_without_the_key() -> None:
    tls = self_signed_tls("meho.example.org")
    key = _private_key_pem()
    store = FakeStore(existing={"rel-core-tls": {**tls, "ca.crt": key}})

    with pytest.raises(CoreSecretsError) as caught:
        await reconcile(_plan(), store)

    message = str(caught.value)
    assert message.startswith('Secret "rel-core-tls" key "ca.crt" holds no PEM certificate')
    for line in _key_body_lines(key):
        assert line not in message
    assert store.config_maps == {"rel-core-ca": {}}


async def test_kept_tls_secret_with_an_empty_ca_fails_the_job() -> None:
    tls = self_signed_tls("meho.example.org")
    store = FakeStore(existing={"rel-core-tls": {**tls, "ca.crt": ""}})

    with pytest.raises(CoreSecretsError, match=re.escape('Secret "rel-core-tls" key "ca.crt"')):
        await reconcile(_plan(), store)
    assert store.created == []


async def test_the_job_reads_only_ca_and_certificate_of_the_tls_secret() -> None:
    store = FakeStore()
    await reconcile(_plan(), store)
    await reconcile(_plan(), store)

    assert store.value_reads == [("rel-core-tls", ("ca.crt", "tls.crt"))]


async def test_own_tls_secret_makes_no_ca_config_map() -> None:
    store = FakeStore(config_maps={})
    await reconcile(_plan(make=[e for e in _FULL_PLAN["make"] if e["kind"] != "tls"]), store)

    assert store.config_maps == {}
    assert "rel-core-tls" not in store.secrets
    assert store.value_reads == []


async def test_missing_ca_config_map_fails_the_job() -> None:
    store = FakeStore(config_maps={})

    with pytest.raises(CoreSecretsError, match='ConfigMap "rel-core-ca" does not exist'):
        await reconcile(_plan(), store)


async def test_tls_secret_made_at_the_same_time_gives_its_stored_ca() -> None:
    theirs = self_signed_tls("meho.example.org")

    class RacingStore(FakeStore):
        async def create(self, name: str, data: Mapping[str, str], secret_type: str) -> bool:
            if name == "rel-core-tls":
                self.secrets[name] = dict(theirs)
                return False
            return await super().create(name, data, secret_type)

    store = RacingStore()
    await reconcile(_plan(), store)

    assert store.config_maps["rel-core-ca"] == {"ca.crt": theirs["ca.crt"]}


async def test_plan_without_the_tls_secret_removes_the_old_ca_config_map(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """An upgrade to the operator's own TLS Secret: the CA of the old certificate goes."""
    store = FakeStore()
    await reconcile(_plan(), store)
    assert store.config_maps["rel-core-ca"]["ca.crt"]
    own_tls = [e for e in _FULL_PLAN["make"] if e["kind"] != "tls"]

    await reconcile(_plan(make=own_tls, remove_config_maps=["rel-core-ca"]), store)

    assert store.config_maps == {}
    assert "configmap rel-core-ca: removed" in capfd.readouterr().out

    await reconcile(_plan(make=own_tls, remove_config_maps=["rel-core-ca"]), store)
    assert "configmap rel-core-ca: absent" in capfd.readouterr().out


def test_only_the_tls_entry_may_name_a_ca_config_map() -> None:
    with pytest.raises(ValidationError, match="has no CA"):
        _plan(make=[{"name": "rel-core-params-hash", "kind": "params-hash", "ca_config_map": "x"}])


async def test_passwords_are_32_alphanumeric_characters() -> None:
    store = FakeStore()
    await reconcile(_plan(), store)

    passwords = [
        store.secrets["rel-core-postgres-superuser"]["password"],
        store.secrets["rel-core-postgres-meho"]["password"],
        store.secrets["rel-core-postgres-meho-app"]["password"],
        store.secrets["rel-core-postgres-keycloak"]["password"],
        store.secrets["rel-core-keycloak-bootstrap"]["client_id"],
        store.secrets["rel-core-keycloak-bootstrap"]["client_secret"],
        store.secrets["rel-core-keycloak-admin"]["client_secret"],
        store.secrets["rel-core-ui-auth"]["client_secret"],
        store.secrets["rel-core-check-runner"]["client_secret"],
        store.secrets["rel-core-broadcast-auth"]["requirepass"],
        store.secrets["rel-core-params-hash"]["params_hash_key"],
    ]
    for password in passwords:
        assert _ALNUM_32.match(password)
        assert set(password) <= set(string.ascii_letters + string.digits)
    assert len(set(passwords)) == len(passwords), "every password is made on its own"


async def test_fernet_keys_and_database_url_have_the_right_format() -> None:
    store = FakeStore()
    await reconcile(_plan(), store)

    for name, key in (
        ("rel-core-ui-auth", "session_encryption_key"),
        ("rel-core-approval-handoff", "approval_handoff_encryption_key"),
    ):
        fernet = Fernet(store.secrets[name][key].encode("ascii"))
        assert fernet.decrypt(fernet.encrypt(b"probe")) == b"probe"

    # The owner login and the login of the running backplane: two roles,
    # two passwords, one database.
    for name, user in (
        ("rel-core-postgres-meho", "meho"),
        ("rel-core-postgres-meho-app", "meho_app"),
    ):
        secret = store.secrets[name]
        url = urlsplit(secret["url"])
        assert url.scheme == "postgresql+asyncpg"
        assert (url.username, url.password) == (user, secret["password"])
        assert (url.hostname, url.port, url.path) == ("rel-postgres", 5432, "/meho")


async def test_existing_core_secret_is_kept_untouched(
    capfd: pytest.CaptureFixture[str],
) -> None:
    kept = {"approval_handoff_encryption_key": "already-there"}
    store = FakeStore(existing={"rel-core-approval-handoff": kept})
    await reconcile(_plan(), store)

    assert "rel-core-approval-handoff" not in store.created
    assert store.secrets["rel-core-approval-handoff"] == kept
    assert "secret rel-core-approval-handoff: kept" in capfd.readouterr().out


async def test_second_run_creates_nothing_and_keeps_every_value() -> None:
    store = FakeStore()
    await reconcile(_plan(), store)
    first = {name: dict(data) for name, data in store.secrets.items()}

    store.created.clear()
    await reconcile(_plan(), store)

    assert store.created == []
    assert store.secrets == first


async def test_operator_named_secret_is_used_untouched(
    capfd: pytest.CaptureFixture[str],
) -> None:
    mine = {"url": "u", "password": "p"}
    plan = _plan(
        make=[e for e in _FULL_PLAN["make"] if e["kind"] != "postgres-meho"],
        check=[
            {
                "name": "my-db",
                "values_key": "postgres.credentialsSecret",
                "keys": ["password", "url"],
            }
        ],
    )
    store = FakeStore(existing={"my-db": mine})
    await reconcile(plan, store)

    assert "my-db" not in store.created
    assert store.secrets["my-db"] == mine
    assert "rel-core-postgres-meho" not in store.secrets
    assert "secret my-db: checked (named in postgres.credentialsSecret)" in capfd.readouterr().out


async def test_operator_named_secret_missing_a_key_fails_and_creates_nothing() -> None:
    plan = _plan(
        check=[{"name": "my-ui", "values_key": "uiConsole.secretName", "keys": ["client_secret"]}]
    )
    store = FakeStore(existing={"my-ui": {"session_encryption_key": "k"}})

    with pytest.raises(CoreSecretsError) as caught:
        await reconcile(plan, store)

    message = str(caught.value)
    assert '"my-ui"' in message
    assert '"client_secret"' in message
    assert "uiConsole.secretName" in message
    assert store.created == []


async def test_operator_named_secret_that_does_not_exist_fails() -> None:
    plan = _plan(
        check=[{"name": "gone", "values_key": "approvalHandoff.secretName", "keys": ["k"]}]
    )
    store = FakeStore()

    with pytest.raises(CoreSecretsError, match=r'"gone".*does not exist'):
        await reconcile(plan, store)
    assert store.created == []


async def test_kept_core_secret_missing_a_key_fails() -> None:
    store = FakeStore(existing={"rel-core-ui-auth": {"client_secret": "x"}})

    with pytest.raises(CoreSecretsError) as caught:
        await reconcile(_plan(), store)

    assert '"rel-core-ui-auth"' in str(caught.value)
    assert '"session_encryption_key"' in str(caught.value)
    assert store.created == []


@pytest.mark.parametrize("failing", ["rel-core-postgres-superuser", "rel-core-tls", "my-db"])
async def test_read_error_stops_the_job_before_anything_is_created(failing: str) -> None:
    plan = _plan(
        check=[{"name": "my-db", "values_key": "postgres.credentialsSecret", "keys": ["url"]}]
    )
    store = FakeStore(existing={"my-db": {"url": "u"}}, read_errors={failing: "HTTP 403 Forbidden"})

    with pytest.raises(CoreSecretsError, match=f'cannot read Secret "{failing}"'):
        await reconcile(plan, store)
    assert store.created == []


async def test_create_conflict_means_kept(capfd: pytest.CaptureFixture[str]) -> None:
    store = FakeStore(create_conflicts=frozenset({"rel-core-broadcast-auth"}))
    await reconcile(_plan(), store)

    assert "rel-core-broadcast-auth" not in store.created
    assert "secret rel-core-broadcast-auth: kept" in capfd.readouterr().out


async def test_output_never_contains_a_secret_value(capfd: pytest.CaptureFixture[str]) -> None:
    store = FakeStore(existing={"my-ui": {"client_secret": "x"}})
    plan = _plan(
        check=[{"name": "my-ui", "values_key": "uiConsole.secretName", "keys": ["client_secret"]}]
    )
    await reconcile(plan, store)
    await reconcile(plan, store)

    captured = capfd.readouterr()
    output = captured.out + captured.err
    values = _all_values(store)
    assert len(values) == sum(len(keys) for keys in _EXPECTED_KEYS.values())
    for value in values:
        for line in value.splitlines():
            if line and not line.startswith("-----"):
                assert line not in output


def test_main_reports_one_line_and_no_value_on_failure(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    store = FakeStore(existing={"my-ui": {"session_encryption_key": "k"}})
    plan = _plan(
        check=[{"name": "my-ui", "values_key": "uiConsole.secretName", "keys": ["client_secret"]}]
    )

    async def fake_run(plan: Plan, namespace: str) -> None:
        assert namespace == "meho"
        await reconcile(plan, store)

    monkeypatch.setattr(core_secrets, "_run_in_cluster", fake_run)
    monkeypatch.setenv(PLAN_ENV, plan.model_dump_json())
    monkeypatch.setenv("POD_NAMESPACE", "meho")

    assert core_secrets.main() == 1
    err = capfd.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert err[0].startswith("core_secrets_failed: ")
    assert '"my-ui"' in err[0]
    assert '"client_secret"' in err[0]


def test_main_succeeds_and_prints_names_only(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    store = FakeStore()

    async def fake_run(plan: Plan, namespace: str) -> None:
        await reconcile(plan, store)

    monkeypatch.setattr(core_secrets, "_run_in_cluster", fake_run)
    monkeypatch.setenv(PLAN_ENV, json.dumps(_FULL_PLAN))
    monkeypatch.setenv("POD_NAMESPACE", "meho")

    assert core_secrets.main() == 0
    captured = capfd.readouterr()
    assert captured.err == ""
    # One line per Secret, and one for the CA ConfigMap.
    assert len(captured.out.splitlines()) == len(_FULL_PLAN["make"]) + 1


def test_main_needs_the_namespace(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(PLAN_ENV, json.dumps(_FULL_PLAN))
    monkeypatch.delenv("POD_NAMESPACE", raising=False)

    assert core_secrets.main() == 1
    assert "POD_NAMESPACE is not set" in capfd.readouterr().err


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        ("", "is not set"),
        ("not json", "is not a valid plan"),
        ('{"make": [{"name": "x", "kind": "nope"}]}', "make.0.kind"),
        ('{"make": [{"name": "x", "kind": "tls"}]}', "needs a host"),
        ('{"make": [], "extra": 1}', "extra"),
        ('{"check": [{"name": "x", "values_key": "k", "keys": []}]}', "check.0.keys"),
    ],
)
def test_load_plan_rejects_a_bad_plan(raw: str, problem: str) -> None:
    with pytest.raises(CoreSecretsError, match=re.escape(problem)):
        load_plan({PLAN_ENV: raw} if raw else {})


def test_self_signed_tls_is_a_server_certificate_for_the_host() -> None:
    now = datetime(2026, 10, 19, tzinfo=UTC)
    pem = self_signed_tls("meho.example.org", now=now)

    leaf = x509.load_pem_x509_certificate(pem["tls.crt"].encode())
    ca = x509.load_pem_x509_certificate(pem["ca.crt"].encode())
    leaf.verify_directly_issued_by(ca)
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["meho.example.org"]
    eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert leaf.not_valid_after_utc - leaf.not_valid_before_utc == timedelta(days=VALIDITY_DAYS)
    assert VALIDITY_DAYS <= 825
    assert leaf.not_valid_before_utc <= now

    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    key = load_pem_private_key(pem["tls.key"].encode(), password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    assert key.public_key().public_numbers() == leaf.public_key().public_numbers()  # type: ignore[union-attr]


def test_self_signed_tls_long_host_lives_in_the_san_only() -> None:
    host = ("a" * 60) + ".example.org"
    leaf = x509.load_pem_x509_certificate(self_signed_tls(host)["tls.crt"].encode())

    assert leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME) == []
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert san.critical
    assert san.value.get_values_for_type(x509.DNSName) == [host]


class _FakeResponse:
    """The parts of a kubernetes_asyncio response that ``ApiException`` reads."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.reason = "Reason"
        self.data = json.dumps({"kind": "Status", "message": f"status {status} message"}).encode()

    def getheaders(self) -> dict[str, str]:
        return {"X-Trace": "header-must-not-leak"}


class _FakeCoreV1:
    def __init__(self, read_status: int | None = None, create_status: int | None = None) -> None:
        self.read_status = read_status
        self.create_status = create_status
        self.bodies: list[Any] = []

    @staticmethod
    def _error(status: int) -> ApiException:
        return ApiException(http_resp=_FakeResponse(status))

    async def read_namespaced_secret(self, name: str, namespace: str, **kwargs: Any) -> Any:
        assert kwargs == {"_request_timeout": 30}
        if self.read_status is not None:
            raise self._error(self.read_status)
        return SimpleNamespace(data={"a": "YQ==", "b": "Yg=="})

    async def create_namespaced_secret(self, namespace: str, body: Any, **kwargs: Any) -> Any:
        assert kwargs == {"_request_timeout": 30}
        self.bodies.append(body)
        if self.create_status is not None:
            raise self._error(self.create_status)
        return body

    async def delete_namespaced_config_map(self, name: str, namespace: str, **kwargs: Any) -> Any:
        assert kwargs == {"_request_timeout": 30}
        self.bodies.append(("delete", name, namespace))
        if self.create_status is not None:
            raise self._error(self.create_status)
        return None

    async def patch_namespaced_config_map(
        self, name: str, namespace: str, body: Any, **kwargs: Any
    ) -> Any:
        assert kwargs == {"_request_timeout": 30}
        self.bodies.append((name, namespace, body))
        if self.create_status is not None:
            raise self._error(self.create_status)
        return body


async def test_kubernetes_store_reads_key_names_and_maps_not_found() -> None:
    assert await KubernetesSecretStore(_FakeCoreV1(), "ns").read_keys("x") == frozenset({"a", "b"})
    assert await KubernetesSecretStore(_FakeCoreV1(read_status=404), "ns").read_keys("x") is None


async def test_kubernetes_store_read_error_names_the_status_not_the_headers() -> None:
    store = KubernetesSecretStore(_FakeCoreV1(read_status=403), "ns")

    with pytest.raises(CoreSecretsError) as caught:
        await store.read_keys("x")

    message = str(caught.value)
    assert message == 'cannot read Secret "x": HTTP 403 Reason: status 403 message'
    assert "header-must-not-leak" not in message


async def test_kubernetes_store_creates_with_the_managed_by_label_only() -> None:
    api = _FakeCoreV1()
    store = KubernetesSecretStore(api, "ns")

    assert await store.create("rel-core-tls", {"tls.crt": "c"}, "kubernetes.io/tls") is True
    body = api.bodies[0]
    assert body.metadata.name == "rel-core-tls"
    assert body.metadata.labels == dict(MANAGED_BY_LABELS)
    assert body.metadata.annotations is None
    assert body.type == "kubernetes.io/tls"
    assert body.string_data == {"tls.crt": "c"}


async def test_kubernetes_store_create_conflict_and_error() -> None:
    assert (
        await KubernetesSecretStore(_FakeCoreV1(create_status=409), "ns").create(
            "x", {"k": "v"}, "Opaque"
        )
        is False
    )
    with pytest.raises(CoreSecretsError, match=r'cannot create Secret "x": HTTP 422 Reason'):
        await KubernetesSecretStore(_FakeCoreV1(create_status=422), "ns").create(
            "x", {"k": "v"}, "Opaque"
        )


def test_web_push_key_is_a_p256_private_key() -> None:
    from meho_backplane.core.secrets import MakeEntry, build_data
    from meho_backplane.web_push.keys import public_key_for

    first = build_data(MakeEntry(name="rel-core-web-push", kind="web-push"))
    second = build_data(MakeEntry(name="rel-core-web-push", kind="web-push"))
    assert set(first) == {"vapid_private_key"}
    assert first != second
    assert len(public_key_for(first["vapid_private_key"])) == 87


async def test_kubernetes_store_writes_the_config_map_and_names_a_missing_one() -> None:
    api = _FakeCoreV1()
    await KubernetesSecretStore(api, "ns").write_config_map("rel-core-ca", {"ca.crt": "p"})
    assert api.bodies == [("rel-core-ca", "ns", {"data": {"ca.crt": "p"}})]

    with pytest.raises(CoreSecretsError, match=r'ConfigMap "x" does not exist; the chart makes it'):
        await KubernetesSecretStore(_FakeCoreV1(create_status=404), "ns").write_config_map(
            "x", {"ca.crt": "p"}
        )
    with pytest.raises(CoreSecretsError, match=r'cannot write ConfigMap "x": HTTP 403 Reason'):
        await KubernetesSecretStore(_FakeCoreV1(create_status=403), "ns").write_config_map(
            "x", {"ca.crt": "p"}
        )


async def test_kubernetes_store_deletes_the_config_map_and_maps_not_found() -> None:
    api = _FakeCoreV1()
    assert await KubernetesSecretStore(api, "ns").delete_config_map("rel-core-ca") is True
    assert api.bodies == [("delete", "rel-core-ca", "ns")]
    store = KubernetesSecretStore(_FakeCoreV1(create_status=404), "ns")
    assert await store.delete_config_map("rel-core-ca") is False
    with pytest.raises(CoreSecretsError, match=r'cannot delete ConfigMap "x": HTTP 403 Reason'):
        await KubernetesSecretStore(_FakeCoreV1(create_status=403), "ns").delete_config_map("x")


async def test_tls_secret_with_a_binary_key_gives_its_ca() -> None:
    """Only ``ca.crt`` and ``tls.crt`` are decoded; other keys may hold any bytes."""
    tls = self_signed_tls("meho.example.org")
    stored = {key: base64.b64encode(value.encode()).decode() for key, value in tls.items()}
    stored["keystore.p12"] = base64.b64encode(b"\xff\xfe\x00\x80").decode()

    class _TlsCoreV1(_FakeCoreV1):
        async def read_namespaced_secret(self, name: str, namespace: str, **kwargs: Any) -> Any:
            return SimpleNamespace(data=stored)

    api = _TlsCoreV1()
    plan = Plan.model_validate({"make": [_FULL_PLAN["make"][-1]]})

    await reconcile(plan, KubernetesSecretStore(api, "ns"))

    assert api.bodies == [("rel-core-ca", "ns", {"data": {"ca.crt": tls["ca.crt"]}})]
