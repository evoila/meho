# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``ca-publish`` Job writes the CA of the made TLS Secret into a ConfigMap.

The chart makes the ConfigMap ``<release>-core-ca`` with no data. After each
install, upgrade and rollback the Job writes two keys: ``ca.crt`` holds the
one self-signed CA that the library's server check accepts for the server
certificate, or is empty, and ``status`` says why. The Job never fails the
release. The chart side is in ``test_chart_core_secrets.py``.

Each test name says the case it pins.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from kubernetes_asyncio.client.exceptions import ApiException

from meho_backplane.core import ca_publish
from meho_backplane.core.ca_publish import KubernetesCaStore, ca_status, publish
from meho_backplane.core.tls import publishable_ca, self_signed_tls

_HOST = "meho.test"
_SECRET = "rel-core-tls"
_CA_MAP = "rel-core-ca"
_HAND_OUT = "Hand out the CA of that certificate yourself."
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _not_published(reason: str) -> str:
    return f'not published: Secret "{_SECRET}" {reason}. {_HAND_OUT}'


# --- Certificates, made at run time -------------------------------------------


def _usage(*, cert_sign: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not cert_sign,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=cert_sign,
        crl_sign=cert_sign,
        encipher_only=False,
        decipher_only=False,
    )


def _cert(
    subject: str,
    key: ec.EllipticCurvePrivateKey,
    issuer: str,
    issuer_key: ec.EllipticCurvePrivateKey,
    *,
    ca: bool,
    cert_sign: bool | None = None,
    host: str | None = None,
) -> x509.Certificate:
    start = datetime.now(UTC) - timedelta(minutes=5)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(_usage(cert_sign=ca if cert_sign is None else cert_sign), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
    )
    if host is not None:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False
        )
    return builder.sign(issuer_key, hashes.SHA256())


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _pem(*certs: x509.Certificate) -> bytes:
    return b"".join(cert.public_bytes(serialization.Encoding.PEM) for cert in certs)


def _pair_signed_by(ca_key: ec.EllipticCurvePrivateKey, ca_name: str) -> bytes:
    return _pem(_cert(_HOST, _key(), ca_name, ca_key, ca=False, host=_HOST))


def _chain() -> dict[str, x509.Certificate]:
    """A customer's shape: a root CA, an intermediate CA and a server certificate."""
    root_key, mid_key = _key(), _key()
    return {
        "root": _cert("Root", root_key, "Root", root_key, ca=True),
        "mid": _cert("Mid", mid_key, "Root", root_key, ca=True),
        "leaf": _cert(_HOST, _key(), "Mid", mid_key, ca=False, host=_HOST),
    }


def _made(host: str = _HOST) -> dict[str, bytes]:
    return {key: value.encode("ascii") for key, value in self_signed_tls(host).items()}


def _secret(values: Mapping[str, bytes]) -> dict[str, str]:
    """A Secret's ``data`` as the Kubernetes API gives it: base64 text."""
    return {key: base64.b64encode(value).decode("ascii") for key, value in values.items()}


# --- The rule: publishable_ca --------------------------------------------------


def test_the_made_ca_in_both_keys_is_not_published() -> None:
    ca = _made()["ca.crt"]

    pem, _ = publishable_ca(ca, ca, _HOST)

    assert pem is None


def test_a_ca_that_may_not_sign_certificates_is_not_published() -> None:
    ca_key = _key()
    ca = _cert("No Sign CA", ca_key, "No Sign CA", ca_key, ca=True, cert_sign=False)

    pem, _ = publishable_ca(_pair_signed_by(ca_key, "No Sign CA"), _pem(ca), _HOST)

    assert pem is None


def test_an_issuer_with_ca_false_is_not_published() -> None:
    issuer_key = _key()
    issuer = _cert("Not A CA", issuer_key, "Not A CA", issuer_key, ca=False, cert_sign=True)

    pem, _ = publishable_ca(_pair_signed_by(issuer_key, "Not A CA"), _pem(issuer), _HOST)

    assert pem is None


@pytest.mark.parametrize(
    ("tls_crt", "ca_crt"),
    [
        pytest.param(("leaf", "mid", "root"), ("mid", "root"), id="root-and-intermediate"),
        pytest.param(("leaf", "mid"), ("root",), id="intermediate-signed-only-root-given"),
        pytest.param(("leaf",), ("root",), id="only-root-and-no-intermediate-anywhere"),
        pytest.param(("leaf", "mid"), ("mid",), id="intermediate-alone"),
    ],
)
def test_a_chain_or_a_second_issuer_is_never_published(
    tls_crt: tuple[str, ...], ca_crt: tuple[str, ...]
) -> None:
    """No chain building, no second issuer."""
    chain = _chain()

    pem, _ = publishable_ca(
        _pem(*(chain[name] for name in tls_crt)), _pem(*(chain[name] for name in ca_crt)), _HOST
    )

    assert pem is None


@pytest.mark.parametrize(
    "host",
    [
        pytest.param(_HOST, id="short-host"),
        pytest.param("meho-" + "x" * 40 + ".team-" + "y" * 30 + ".example.com", id="host-over-64"),
    ],
)
def test_round_trip_the_maker_and_the_rule_cannot_drift(host: str) -> None:
    made = _made(host)

    pem, reason = publishable_ca(made["tls.crt"], made["ca.crt"], host)

    assert pem == made["ca.crt"].decode("ascii")
    assert reason.startswith(f"the CA of the certificate for {host}, valid until 20")


def test_a_private_key_appended_to_ca_crt_never_reaches_the_output() -> None:
    """The CA is parsed and written again, so nothing else from ca.crt gets out."""
    made = _made()

    pem, _ = publishable_ca(made["tls.crt"], made["ca.crt"] + made["tls.key"], _HOST)

    assert pem == made["ca.crt"].decode("ascii")
    assert "PRIVATE KEY" not in pem


@pytest.mark.parametrize("ca", [True, False], ids=["ca-true", "ca-false"])
@pytest.mark.parametrize("may_sign", [True, False], ids=["may-sign", "may-not-sign"])
def test_one_self_signed_server_certificate_in_both_keys_is_not_published(
    ca: bool, may_sign: bool
) -> None:
    """The server certificate itself is never handed out as the CA.

    With cryptography 50.0.2 the library's server check accepts the case
    ``CA:FALSE``, no certificate signing, with an Authority Key Identifier;
    the rule refuses it by itself.
    """
    key = _key()
    server = _cert(_HOST, key, _HOST, key, ca=ca, cert_sign=may_sign, host=_HOST)

    pem, _ = publishable_ca(_pem(server), _pem(server), _HOST)

    assert pem is None


def test_a_root_that_signed_the_server_certificate_directly_is_published() -> None:
    """A customer's chain in tls.crt: only a root that signed the server certificate counts."""
    root_key, mid_key, leaf_key = _key(), _key(), _key()
    root = _cert("Root", root_key, "Root", root_key, ca=True)
    leaf = _cert(_HOST, leaf_key, "Root", root_key, ca=False, host=_HOST)
    mid = _cert("Mid", mid_key, "Root", root_key, ca=True)
    leaf_of_mid = _cert(_HOST, leaf_key, "Mid", mid_key, ca=False, host=_HOST)

    direct, _ = publishable_ca(_pem(leaf, root), _pem(root), _HOST)
    through_mid, _ = publishable_ca(_pem(leaf_of_mid, mid, root), _pem(root), _HOST)

    assert direct == _pem(root).decode("ascii")
    assert through_mid is None


def test_another_ca_another_host_and_an_old_certificate_are_not_published() -> None:
    made = _made()
    other = _made()
    ca_key = _key()
    ca = _cert("Old CA", ca_key, "Old CA", ca_key, ca=True)
    start = datetime.now(UTC) - timedelta(days=60)
    old_leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _HOST)]))
        .issuer_name(ca.subject)
        .public_key(_key().public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(_HOST)]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    assert publishable_ca(made["tls.crt"], other["ca.crt"], _HOST)[0] is None
    assert publishable_ca(made["tls.crt"], made["ca.crt"], "other.test")[0] is None
    assert publishable_ca(_pem(old_leaf), _pem(ca), _HOST)[0] is None


# --- The two values: ca_status --------------------------------------------------


def test_a_valid_pair_with_a_random_bytes_keystore_is_published() -> None:
    """Only tls.crt and ca.crt are decoded; a binary key is never read as text."""
    made = _made()
    data = _secret({**made, "keystore.p12": os.urandom(256)})

    ca_crt, status = ca_status(_SECRET, data, _HOST)

    assert ca_crt == made["ca.crt"].decode("ascii")
    assert status.startswith(f"published: the CA of the certificate for {_HOST}, valid until ")


def test_a_der_ca_crt_is_not_published() -> None:
    made = _made()
    der = x509.load_pem_x509_certificate(made["ca.crt"]).public_bytes(serialization.Encoding.DER)

    ca_crt, status = ca_status(_SECRET, _secret({**made, "ca.crt": der}), _HOST)

    assert ca_crt == ""
    assert status == _not_published('has no "ca.crt" with exactly one PEM certificate')


def test_a_secret_without_ca_crt_gives_an_empty_file_and_names_the_key() -> None:
    made = _made()
    del made["ca.crt"]

    assert ca_status(_SECRET, _secret(made), _HOST) == ("", _not_published('has no "ca.crt"'))


def _reason_cases() -> dict[str, tuple[Mapping[str, str] | None, str]]:
    made = _made()
    other = _made()
    chain = _chain()
    key = _key()
    server_itself = _cert(_HOST, key, _HOST, key, ca=False, cert_sign=False, host=_HOST)
    return {
        "no-secret": (None, "does not exist"),
        "no-tls-crt": (_secret({"ca.crt": made["ca.crt"]}), 'has no "tls.crt"'),
        "no-ca-crt": (_secret({"tls.crt": made["tls.crt"]}), 'has no "ca.crt"'),
        "not-one-pem-certificate": (
            _secret({"tls.crt": made["tls.crt"], "ca.crt": _pem(chain["mid"], chain["root"])}),
            'has no "ca.crt" with exactly one PEM certificate',
        ),
        "not-self-signed": (
            _secret({"tls.crt": made["tls.crt"], "ca.crt": _pem(chain["mid"])}),
            'has a "ca.crt" that is not self-signed',
        ),
        "tls-crt-not-pem": (
            _secret({"tls.crt": b"\x30\x82", "ca.crt": made["ca.crt"]}),
            'has no PEM certificate in "tls.crt"',
        ),
        "check-failed": (
            _secret({"tls.crt": made["tls.crt"], "ca.crt": other["ca.crt"]}),
            f'has a certificate that its "ca.crt" does not verify for {_HOST} '
            "(another CA, another host, or out of date)",
        ),
        "unreadable-data": ({"tls.crt": "not base64!", "ca.crt": "x"}, "has unreadable data"),
        "server-certificate-itself": (
            _secret({"tls.crt": _pem(server_itself), "ca.crt": _pem(server_itself)}),
            'has the server certificate itself in "ca.crt"',
        ),
    }


@pytest.mark.parametrize("case", list(_reason_cases()))
def test_reason_each_reason_gives_its_fixed_sentence_and_no_pem_text(case: str) -> None:
    data, reason = _reason_cases()[case]

    ca_crt, status = ca_status(_SECRET, data, _HOST)

    assert ca_crt == ""
    assert status == _not_published(reason)
    assert "-----" not in status
    assert "\n" not in status


# --- One write: publish -------------------------------------------------------


class FakeStore:
    """The Job's two Kubernetes calls, in memory, with optional errors."""

    def __init__(
        self,
        secret: Mapping[str, str] | None,
        *,
        read_error: Exception | None = None,
        patch_error: Exception | None = None,
    ) -> None:
        self.secret = secret
        self.read_error = read_error
        self.patch_error = patch_error
        self.reads: list[str] = []
        self.patches: list[tuple[str, dict[str, str]]] = []

    async def read_secret(self, name: str) -> Mapping[str, str] | None:
        self.reads.append(name)
        if self.read_error is not None:
            raise self.read_error
        return self.secret

    async def patch_config_map(self, name: str, data: Mapping[str, str]) -> None:
        self.patches.append((name, dict(data)))
        if self.patch_error is not None:
            raise self.patch_error


async def _publish(store: FakeStore) -> str:
    return await publish(store, secret=_SECRET, config_map=_CA_MAP, host=_HOST)


async def test_one_read_and_one_patch_of_two_strings() -> None:
    made = _made()
    store = FakeStore(_secret(made))

    line = await _publish(store)

    assert store.reads == [_SECRET]
    ((name, data),) = store.patches
    assert name == _CA_MAP
    assert set(data) == {"ca.crt", "status"}
    assert all(isinstance(value, str) for value in data.values())
    assert data["ca.crt"] == made["ca.crt"].decode("ascii")
    assert line == f"configmap {_CA_MAP}: {data['status']}"


async def test_a_value_an_earlier_run_wrote_is_emptied_with_an_empty_string() -> None:
    """No ``null`` is sent: the key stays, with an empty value and the reason."""
    store = FakeStore(_secret({"tls.crt": _made()["tls.crt"], "ca.crt": _made()["ca.crt"]}))

    await _publish(store)

    ((_, data),) = store.patches
    assert data["ca.crt"] == ""
    assert data["status"].startswith("not published: ")


@pytest.mark.parametrize(
    ("store", "line"),
    [
        pytest.param(
            FakeStore(None, patch_error=ApiException(status=404, reason="Not Found")),
            f"configmap {_CA_MAP}: not written: HTTP 404 Not Found",
            id="patch-404",
        ),
        pytest.param(
            FakeStore(None, patch_error=ApiException(status=500, reason="Internal Server Error")),
            f"configmap {_CA_MAP}: not written: HTTP 500 Internal Server Error",
            id="patch-500",
        ),
    ],
)
async def test_an_api_error_on_the_write_is_one_log_line(store: FakeStore, line: str) -> None:
    assert await _publish(store) == line


def _unchecked(cause: str) -> str:
    return (
        f'not published: the CA of Secret "{_SECRET}" could not be checked ({cause}). '
        "Run helm upgrade to try again."
    )


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        pytest.param(ApiException(500, "Internal Server Error"), "HTTP 500 Internal Server Error"),
        pytest.param(ApiException(403, "Forbidden"), "HTTP 403 Forbidden"),
        pytest.param(RuntimeError("text that is never shown"), "RuntimeError"),
    ],
)
async def test_a_failed_read_empties_a_filled_config_map_with_the_reason(
    error: Exception, cause: str
) -> None:
    """A CA that cannot be checked is not left published: one patch empties it."""
    store = FakeStore(None, read_error=error)

    line = await _publish(store)

    assert store.patches == [(_CA_MAP, {"ca.crt": "", "status": _unchecked(cause)})]
    assert line == f"configmap {_CA_MAP}: {_unchecked(cause)}"
    assert "never shown" not in line


# --- It never blocks: main ------------------------------------------------------


def _set_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        ca_publish.NAMESPACE_ENV: "ns",
        ca_publish.SECRET_ENV: _SECRET,
        ca_publish.CONFIG_MAP_ENV: _CA_MAP,
        ca_publish.HOST_ENV: _HOST,
    }.items():
        monkeypatch.setenv(name, value)


def _run_main(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], store: FakeStore
) -> list[str]:
    """Run main() in a fake cluster; return its output lines."""
    _set_env(monkeypatch)
    monkeypatch.setattr(ca_publish.config, "load_incluster_config", lambda: None)
    monkeypatch.setattr(ca_publish, "KubernetesCaStore", lambda api, namespace: store)

    assert ca_publish.main() == 0

    out = capfd.readouterr()
    assert out.err == ""
    return out.out.splitlines()


def test_main_returns_0_for_a_keystore_and_for_a_der_ca(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    made = _made()
    der = x509.load_pem_x509_certificate(made["ca.crt"]).public_bytes(serialization.Encoding.DER)
    keystore = FakeStore(_secret({**made, "keystore.p12": os.urandom(256)}))
    der_ca = FakeStore(_secret({**made, "ca.crt": der}))

    (published,) = _run_main(monkeypatch, capfd, keystore)
    (empty,) = _run_main(monkeypatch, capfd, der_ca)

    assert published.startswith(f"configmap {_CA_MAP}: published: ")
    assert empty == f"configmap {_CA_MAP}: " + _not_published(
        'has no "ca.crt" with exactly one PEM certificate'
    )


@pytest.mark.parametrize(
    "store",
    [
        pytest.param(FakeStore(None, read_error=ApiException(403, "Forbidden")), id="read-403"),
        pytest.param(FakeStore(None, read_error=ApiException(500, "Error")), id="read-500"),
        pytest.param(FakeStore(None, read_error=RuntimeError("boom")), id="read-RuntimeError"),
        pytest.param(FakeStore(None, patch_error=ApiException(403, "Forbidden")), id="patch-403"),
        pytest.param(FakeStore(None, patch_error=ApiException(500, "Error")), id="patch-500"),
        pytest.param(FakeStore(None, patch_error=RuntimeError("boom")), id="patch-RuntimeError"),
    ],
)
def test_never_block_a_failing_store_gives_exit_0_and_one_line(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], store: FakeStore
) -> None:
    (line,) = _run_main(monkeypatch, capfd, store)

    assert line.startswith("configmap")
    assert "not written" in line or "could not be checked" in line


def test_never_block_a_missing_setting_gives_exit_0_and_one_line(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    _set_env(monkeypatch)
    monkeypatch.delenv(ca_publish.HOST_ENV)

    assert ca_publish.main() == 0

    assert capfd.readouterr().out == (
        f"configmap: not written: LookupError: {ca_publish.HOST_ENV} is not set; "
        "the chart sets it on the Job.\n"
    )


# --- The Kubernetes store -------------------------------------------------------


class _Secret:
    def __init__(self, data: dict[str, str] | None) -> None:
        self.data = data


class _Api:
    def __init__(
        self,
        *,
        secret: _Secret | None = None,
        read_error: Exception | None = None,
        patch_error: Exception | None = None,
    ) -> None:
        self.secret = secret
        self.read_error = read_error
        self.patch_error = patch_error
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def read_namespaced_secret(self, *args: Any, **kwargs: Any) -> _Secret:
        self.calls.append(("read", args, kwargs))
        if self.read_error is not None:
            raise self.read_error
        assert self.secret is not None
        return self.secret

    async def patch_namespaced_config_map(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(("patch", args, kwargs))
        if self.patch_error is not None:
            raise self.patch_error


async def test_kubernetes_store_reads_once_and_patches_two_strings() -> None:
    api = _Api(secret=_Secret({"tls.crt": "dGxz"}))
    store = KubernetesCaStore(api, "ns")

    assert await store.read_secret(_SECRET) == {"tls.crt": "dGxz"}
    await store.patch_config_map(_CA_MAP, {"ca.crt": "", "status": "s"})

    assert api.calls == [
        ("read", (_SECRET, "ns"), {"_request_timeout": 30}),
        (
            "patch",
            (_CA_MAP, "ns", {"data": {"ca.crt": "", "status": "s"}}),
            {"_request_timeout": 30},
        ),
    ]


async def test_kubernetes_store_maps_a_missing_secret_and_raises_other_errors() -> None:
    assert (
        await KubernetesCaStore(_Api(read_error=ApiException(404, "Not Found")), "ns").read_secret(
            _SECRET
        )
        is None
    )
    assert await KubernetesCaStore(_Api(secret=_Secret(None)), "ns").read_secret(_SECRET) == {}
    with pytest.raises(ApiException):
        await KubernetesCaStore(_Api(read_error=ApiException(403, "Forbidden")), "ns").read_secret(
            "x"
        )
    with pytest.raises(ApiException):
        await KubernetesCaStore(
            _Api(secret=_Secret({}), patch_error=ApiException(500, "Error")), "ns"
        ).patch_config_map(_CA_MAP, {})


# --- The docs -----------------------------------------------------------------

# Every page and note that tells a person how to get the CA of the install.
_CA_PAGES = (
    "deploy/charts/meho/templates/NOTES.txt",
    "docs-site/install/index.md",
    "docs-site/install/form-3-your-kubernetes.md",
    "docs-site/install/try-on-laptop.md",
    "docs-site/install/tls-ingress.md",
    "docs-site/clients/mcp-remote-shim.md",
    "docs/deploying.md",
)
# Pages that install a chart before 0.50.0, which has no CA ConfigMap: the text
# that pins the chart version on the page. Such a page keeps the Secret read
# for that version and names 0.50.0 for the ConfigMap. When the pin moves, the
# page counts as one of _CA_PAGES.
_PINNED_PAGES = {
    "docs-site/install/form-3-openshift.md": "VER=0.45.0",
    "docs-site/install/form-3-vks.md": "MEHO v0.45.0 (chart 0.45.0)",
}


def _reads_the_ca_from_a_secret(text: str) -> bool:
    return any("get secret" in line and "ca\\.crt" in line for line in text.splitlines())


# Pages that show the ConfigMap first and keep the Secret read only for a
# release before 0.50.0: the sentence that names the release of the ConfigMap.
_OLDER_RELEASE_PAGES = {
    "docs-site/install/try-on-laptop.md": "The ConfigMap `meho-core-ca` comes with MEHO 0.50.0.",
}


@pytest.mark.parametrize("page", [p for p in _CA_PAGES if p not in _OLDER_RELEASE_PAGES])
def test_no_page_reads_the_ca_from_a_secret(page: str) -> None:
    assert not _reads_the_ca_from_a_secret((_REPO_ROOT / page).read_text(encoding="utf-8"))


@pytest.mark.parametrize(("page", "sentence"), list(_OLDER_RELEASE_PAGES.items()))
def test_a_page_that_reads_the_secret_for_an_older_release_shows_the_config_map_first(
    page: str, sentence: str
) -> None:
    text = (_REPO_ROOT / page).read_text(encoding="utf-8")
    flat = " ".join(text.split())

    assert sentence in flat
    assert flat.index("get configmap meho-core-ca") < flat.index(sentence)
    secret_reads = [
        line for line in text.splitlines() if "get secret" in line and "ca\\.crt" in line
    ]
    assert len(secret_reads) == 1
    assert flat.index(sentence) < flat.index(secret_reads[0].strip())


@pytest.mark.parametrize(("page", "pin"), list(_PINNED_PAGES.items()))
def test_a_page_that_pins_a_chart_before_0_50_0_names_the_config_map_from_0_50_0(
    page: str, pin: str
) -> None:
    text = (_REPO_ROOT / page).read_text(encoding="utf-8")
    if pin not in text:
        assert not _reads_the_ca_from_a_secret(text)
        return

    flat = " ".join(text.split())
    assert "From chart 0.50.0 on, the CA is also in the ConfigMap" in flat
    assert "get configmap" in flat


def test_the_shim_page_says_to_trust_the_ca_on_the_laptop_with_the_browser() -> None:
    """The browser that signs in runs on the laptop, so it needs the CA too."""
    text = " ".join((_REPO_ROOT / "docs-site/clients/mcp-remote-shim.md").read_text().split())

    assert "Add the same CA file to the trust store of the laptop whose browser signs in." in text
