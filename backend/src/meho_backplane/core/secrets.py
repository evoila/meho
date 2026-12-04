# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Make every Secret the built-in core needs, if it is missing.

The chart runs this module as the ``secrets`` Helm hook Job
(``deploy/charts/meho/templates/core-secrets-job.yaml``) before every install
and upgrade. The chart renders a plan into ``MEHO_CORE_SECRETS_PLAN``:

* ``make``: the ``<release>-core-…`` Secrets this Job makes when they are
  missing, each with a ``kind`` that fixes its keys and their format;
* ``check``: Secrets the operator named in values instead, with the keys
  MEHO reads from them.

Rules (docs/codebase/core-secrets.md):

* An existing Secret wins. Each Secret is read once. "Not found" leads to one
  create. "Already exists" (HTTP 409) on that create means kept.
* Every read happens before the first create. Any read error other than
  "not found" stops the Job, so nothing is created.
* A Secret the install uses must hold every key MEHO reads from it. A missing
  key stops the Job with one sentence that names the Secret and the key.
* The output names Secrets and ``created``, ``kept`` or ``checked``. It never
  holds a value.
* For the made TLS Secret, the CA certificate also goes into a ConfigMap
  (``ca_config_map`` of the ``tls`` entry), so a person can read it without
  rights on Secrets. The chart makes the ConfigMap empty before this Job. On
  every run the Job writes into it the chain of CA certificates from
  ``tls.crt`` up to a self-signed root of ``ca.crt``, each written again from
  the parsed certificate, so no other PEM block ever reaches it. No such
  chain stops the Job.
* When the plan does not make the TLS Secret, the Job deletes the CA
  ConfigMap an earlier run filled (``remove_config_maps``), so no old CA stays.

Exit code ``0`` on success, ``1`` on any failure, with the reason on stderr as
``core_secrets_failed: <sentence>``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import string
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, assert_never
from urllib.parse import quote

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from kubernetes_asyncio import client, config
from kubernetes_asyncio.client.exceptions import ApiException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from meho_backplane.core.tls import self_signed_tls
from meho_backplane.web_push.keys import new_private_key

__all__ = [
    "MANAGED_BY_LABELS",
    "NAMESPACE_ENV",
    "PLAN_ENV",
    "CoreSecretsError",
    "KubernetesSecretStore",
    "Plan",
    "SecretStore",
    "build_data",
    "issuing_ca",
    "load_plan",
    "main",
    "new_password",
    "reconcile",
]

PLAN_ENV = "MEHO_CORE_SECRETS_PLAN"
NAMESPACE_ENV = "POD_NAMESPACE"
# The only label on a made Secret. No chart labels, so Argo CD label tracking
# can never adopt, diff or prune it.
MANAGED_BY_LABELS: Mapping[str, str] = {"meho.evoila.com/managed-by": "core-bootstrap"}

# One alphabet for every password: no `$` for Keycloak to expand, nothing to
# escape in JSON or in a database URL.
_ALPHABET = string.ascii_letters + string.digits
_PASSWORD_LENGTH = 32
# Seconds per Kubernetes API call. A hung call fails the attempt, and the
# Job's backoffLimit decides whether it runs again.
_API_TIMEOUT_S = 30

Kind = Literal[
    "postgres-superuser",
    "postgres-meho",
    "postgres-meho-app",
    "postgres-keycloak",
    "keycloak-bootstrap",
    "keycloak-admin",
    "ui-auth",
    "check-runner",
    "approval-handoff",
    "params-hash",
    "web-push",
    "broadcast-auth",
    "tls",
]


@dataclass(frozen=True)
class _KindSpec:
    keys: tuple[str, ...]
    secret_type: str = "Opaque"
    needs_host: bool = False


_KINDS: Mapping[str, _KindSpec] = {
    "postgres-superuser": _KindSpec(("password",)),
    "postgres-meho": _KindSpec(("password", "url"), needs_host=True),
    "postgres-meho-app": _KindSpec(("password", "url"), needs_host=True),
    "postgres-keycloak": _KindSpec(("password",)),
    "keycloak-bootstrap": _KindSpec(("client_id", "client_secret")),
    "keycloak-admin": _KindSpec(("client_secret",)),
    "ui-auth": _KindSpec(("session_encryption_key", "client_secret")),
    "check-runner": _KindSpec(("client_secret",)),
    "approval-handoff": _KindSpec(("approval_handoff_encryption_key",)),
    "params-hash": _KindSpec(("params_hash_key",)),
    "web-push": _KindSpec(("vapid_private_key",)),
    "broadcast-auth": _KindSpec(("requirepass",)),
    "tls": _KindSpec(("tls.crt", "tls.key", "ca.crt"), "kubernetes.io/tls", needs_host=True),
}


class CoreSecretsError(Exception):
    """A failure the Job reports as one plain sentence before it exits 1."""


class MakeEntry(BaseModel):
    """A ``<release>-core-…`` Secret the Job makes when it is missing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    kind: Kind
    # The database host for ``postgres-meho`` and ``postgres-meho-app``, the
    # Ingress host for ``tls``.
    host: str | None = None
    # ``tls`` only: the ConfigMap that gets the CA certificate (``ca.crt``).
    ca_config_map: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _host_when_needed(self) -> MakeEntry:
        if _KINDS[self.kind].needs_host and not self.host:
            raise ValueError(f"kind {self.kind} needs a host")
        if self.ca_config_map and self.kind != "tls":
            raise ValueError(f"kind {self.kind} has no CA")
        return self


class CheckEntry(BaseModel):
    """A Secret the operator named in values; the Job only checks its keys."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    values_key: str = Field(min_length=1)
    keys: tuple[str, ...] = Field(min_length=1)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    make: tuple[MakeEntry, ...] = ()
    check: tuple[CheckEntry, ...] = ()
    # The CA ConfigMap when the plan does not make the TLS Secret: an earlier
    # run may have filled it with the CA of a certificate no longer in use.
    remove_config_maps: tuple[str, ...] = ()


class SecretStore(Protocol):
    """The Secret and ConfigMap calls the Job needs, in one namespace."""

    async def read_keys(self, name: str) -> frozenset[str] | None:
        """Return the Secret's key names, or ``None`` if it does not exist.

        Any other failure raises :class:`CoreSecretsError`.
        """
        ...

    async def create(self, name: str, data: Mapping[str, str], secret_type: str) -> bool:
        """Create the Secret: ``True`` if created, ``False`` if it already existed.

        Any other failure raises :class:`CoreSecretsError`.
        """
        ...

    async def read_values(self, name: str, keys: tuple[str, ...]) -> dict[str, bytes] | None:
        """Return the decoded bytes of these keys only, or ``None`` if the Secret does not exist.

        A key the Secret does not hold is left out. Any other failure raises
        :class:`CoreSecretsError`.
        """

    async def write_config_map(self, name: str, data: Mapping[str, str]) -> None:
        """Set these keys of the existing ConfigMap.

        Any failure, also "not found", raises :class:`CoreSecretsError`.
        """

    async def delete_config_map(self, name: str) -> bool:
        """Delete the ConfigMap: ``True`` if deleted, ``False`` if it did not exist.

        Any other failure raises :class:`CoreSecretsError`.
        """


def new_password() -> str:
    """Return a fresh 32-character password from the one alphabet."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(_PASSWORD_LENGTH))


def _new_fernet_key() -> str:
    return Fernet.generate_key().decode("ascii")


# Kinds with one key, and the function that makes its value.
_ONE_KEY_MAKERS: Mapping[str, Callable[[], str]] = {
    "approval-handoff": _new_fernet_key,
    "params-hash": new_password,
    "web-push": new_private_key,
}


def build_data(entry: MakeEntry) -> dict[str, str]:
    """Return fresh values for every key of ``entry.kind``."""
    host = entry.host or ""
    match entry.kind:
        case "postgres-superuser" | "postgres-keycloak":
            return {"password": new_password()}
        case "postgres-meho" | "postgres-meho-app":
            # `meho` owns the schema and runs the migrations; `meho_app` is
            # the login of the running backplane (db/runtime_role.py).
            user = "meho" if entry.kind == "postgres-meho" else "meho_app"
            password = new_password()
            url = f"postgresql+asyncpg://{user}:{quote(password, safe='')}@{host}:5432/meho"
            return {"password": password, "url": url}
        case "keycloak-bootstrap":
            return {"client_id": new_password(), "client_secret": new_password()}
        case "keycloak-admin" | "check-runner":
            return {"client_secret": new_password()}
        case "ui-auth":
            return {"session_encryption_key": _new_fernet_key(), "client_secret": new_password()}
        case "approval-handoff" | "params-hash" | "web-push":
            (key,) = _KINDS[entry.kind].keys
            return {key: _ONE_KEY_MAKERS[entry.kind]()}
        case "broadcast-auth":
            return {"requirepass": new_password()}
        case "tls":
            return self_signed_tls(host)
        case _:
            assert_never(entry.kind)


def _require_keys(name: str, present: frozenset[str], required: tuple[str, ...], fix: str) -> None:
    for key in required:
        if key not in present:
            raise CoreSecretsError(f'Secret "{name}" has no key "{key}"; {fix}.')


def _say(name: str, result: str, what: str = "secret") -> None:
    print(f"{what} {name}: {result}", flush=True)


# The only keys of a TLS Secret the Job reads; ``tls.key`` is never read.
_CA_KEYS = ("ca.crt", "tls.crt")
_CA_FIX = (
    "put the CA certificates up to the root CA into ca.crt, "
    "or delete the Secret so the install makes a new one"
)


def _certificates(secret: str, key: str, pem: bytes | None) -> list[x509.Certificate]:
    """Parse the PEM certificates of one key. Other PEM blocks are skipped."""
    try:
        certificates = x509.load_pem_x509_certificates(pem or b"")
    except ValueError:
        certificates = []
    if not certificates:
        # The parser's own message is not passed on: it may quote the input.
        raise CoreSecretsError(
            f'Secret "{secret}" key "{key}" holds no PEM certificate; {_CA_FIX}.'
        )
    return certificates


def _issued(cert: x509.Certificate, issuer: x509.Certificate) -> bool:
    try:
        cert.verify_directly_issued_by(issuer)
    except (ValueError, TypeError, InvalidSignature):
        return False
    return True


def _self_signed(cert: x509.Certificate) -> bool:
    return cert.issuer == cert.subject and _issued(cert, cert)


def issuing_ca(secret: str, values: Mapping[str, bytes]) -> str:
    """Return the CA chain of ``tls.crt`` up to a self-signed root, as fresh PEM.

    The chain starts at the server certificate (the first one of
    ``tls.crt``). Each next link is the certificate that signed the last one,
    taken from the rest of ``tls.crt`` (a customer's intermediate CAs) or
    from ``ca.crt``. The check is always the signature, never the name. The
    chain ends at a self-signed root, which must be in ``ca.crt``. Every
    certificate of the chain above the server certificate comes out, nearest
    first, so a client that needs the root (Node.js does) can check the
    server. A certificate of ``ca.crt`` outside the chain does not. The PEM
    is written again from the parsed certificates, so a private key or any
    other block in ``ca.crt`` never comes out.
    """
    sent = _certificates(secret, "tls.crt", values.get("tls.crt"))
    cas = _certificates(secret, "ca.crt", values.get("ca.crt"))
    candidates = sent[1:] + cas
    chain = [sent[0]]
    while not _self_signed(chain[-1]):
        issuer = next((ca for ca in candidates if ca not in chain and _issued(chain[-1], ca)), None)
        if issuer is None:
            break
        chain.append(issuer)
    if len(chain) < 2 or not _self_signed(chain[-1]) or chain[-1] not in cas:
        raise CoreSecretsError(
            f'Secret "{secret}" key "ca.crt" holds no chain from its "tls.crt" '
            f"to a self-signed root CA; {_CA_FIX}."
        )
    return "".join(
        cert.public_bytes(serialization.Encoding.PEM).decode("ascii") for cert in chain[1:]
    )


async def _stored_ca(store: SecretStore, secret: str) -> str:
    values = await store.read_values(secret, _CA_KEYS)
    if values is None:
        raise CoreSecretsError(
            f'Secret "{secret}" does not exist; run the install or upgrade again.'
        )
    return issuing_ca(secret, values)


async def _write_cas(
    plan: Plan,
    store: SecretStore,
    made: Mapping[str, Mapping[str, str]],
    kept_cas: Mapping[str, str],
) -> None:
    """Write the CA of each TLS Secret into its ConfigMap, replacing what was there."""
    for entry in plan.make:
        if not entry.ca_config_map:
            continue
        if entry.name in made:
            ca = issuing_ca(entry.name, {key: made[entry.name][key].encode() for key in _CA_KEYS})
        elif entry.name in kept_cas:
            ca = kept_cas[entry.name]
        else:
            # The Secret was made by someone else at the same time (409).
            ca = await _stored_ca(store, entry.name)
        await store.write_config_map(entry.ca_config_map, {"ca.crt": ca})
        _say(entry.ca_config_map, "written", "configmap")


async def _remove_config_maps(plan: Plan, store: SecretStore) -> None:
    """Delete the CA ConfigMap of a TLS Secret the plan no longer makes."""
    for name in plan.remove_config_maps:
        removed = await store.delete_config_map(name)
        _say(name, "removed" if removed else "absent", "configmap")


async def reconcile(plan: Plan, store: SecretStore) -> None:
    """Check the named Secrets, then make the missing core Secrets."""
    missing: list[MakeEntry] = []
    for check in plan.check:
        present = await store.read_keys(check.name)
        clear = f"clear {check.values_key} so the install makes its own Secret"
        if present is None:
            raise CoreSecretsError(
                f'Secret "{check.name}" (named in {check.values_key}) does not exist; '
                f"create it, or {clear}."
            )
        _require_keys(check.name, present, check.keys, f"add the key, or {clear}")
    for entry in plan.make:
        present = await store.read_keys(entry.name)
        if present is None:
            missing.append(entry)
            continue
        _require_keys(
            entry.name,
            present,
            _KINDS[entry.kind].keys,
            "add the key, or delete the Secret so the install makes a new one",
        )
    kept_cas = {
        entry.name: await _stored_ca(store, entry.name)
        for entry in plan.make
        if entry.ca_config_map and entry not in missing
    }

    for check in plan.check:
        _say(check.name, f"checked (named in {check.values_key})")
    for entry in plan.make:
        if entry not in missing:
            _say(entry.name, "kept")
    made: dict[str, dict[str, str]] = {}
    for entry in missing:
        data = build_data(entry)
        created = await store.create(entry.name, data, _KINDS[entry.kind].secret_type)
        if created:
            made[entry.name] = data
        _say(entry.name, "created" if created else "kept")
    await _write_cas(plan, store, made, kept_cas)
    await _remove_config_maps(plan, store)


def _describe(exc: ApiException) -> str:
    """Status line plus the API's own message; never headers or the raw body."""
    message = ""
    try:
        body = json.loads(exc.body) if exc.body else None
    except (TypeError, ValueError):
        body = None
    if isinstance(body, dict):
        message = str(body.get("message") or "")
    status = f"HTTP {exc.status} {exc.reason}"
    return f"{status}: {message}" if message else status


class KubernetesSecretStore:
    """:class:`SecretStore` over the Kubernetes API (``CoreV1Api``)."""

    def __init__(self, api: Any, namespace: str) -> None:
        self._api = api
        self._namespace = namespace

    async def _read(self, name: str) -> Mapping[str, str] | None:
        try:
            secret = await self._api.read_namespaced_secret(
                name, self._namespace, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise CoreSecretsError(f'cannot read Secret "{name}": {_describe(exc)}') from None
        data: Mapping[str, str] = secret.data or {}
        return data

    async def read_keys(self, name: str) -> frozenset[str] | None:
        data = await self._read(name)
        return None if data is None else frozenset(data)

    async def read_data(self, name: str) -> dict[str, str] | None:
        """Return the Secret's decoded values, or ``None`` if it does not exist.

        The realm stage of the ``bootstrap`` Job reads the values it stored
        on an earlier run (docs/codebase/core-bootstrap.md).
        """
        data = await self._read(name)
        if data is None:
            return None
        return {key: base64.b64decode(value).decode("utf-8") for key, value in data.items()}

    async def create(self, name: str, data: Mapping[str, str], secret_type: str) -> bool:
        body = client.V1Secret(
            api_version="v1",
            kind="Secret",
            metadata=client.V1ObjectMeta(name=name, labels=dict(MANAGED_BY_LABELS)),
            type=secret_type,
            string_data=dict(data),
        )
        try:
            await self._api.create_namespaced_secret(
                self._namespace, body, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            if exc.status == 409:
                return False
            raise CoreSecretsError(f'cannot create Secret "{name}": {_describe(exc)}') from None
        return True

    async def read_values(self, name: str, keys: tuple[str, ...]) -> dict[str, bytes] | None:
        data = await self._read(name)
        if data is None:
            return None
        return {key: base64.b64decode(data[key]) for key in keys if key in data}

    async def write_config_map(self, name: str, data: Mapping[str, str]) -> None:
        try:
            await self._api.patch_namespaced_config_map(
                name, self._namespace, {"data": dict(data)}, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            if exc.status == 404:
                raise CoreSecretsError(
                    f'ConfigMap "{name}" does not exist; the chart makes it before this Job, '
                    "so run the install or upgrade again with this chart."
                ) from None
            raise CoreSecretsError(f'cannot write ConfigMap "{name}": {_describe(exc)}') from None

    async def delete_config_map(self, name: str) -> bool:
        try:
            await self._api.delete_namespaced_config_map(
                name, self._namespace, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise CoreSecretsError(f'cannot delete ConfigMap "{name}": {_describe(exc)}') from None
        return True

    async def put(self, name: str, data: Mapping[str, str]) -> None:
        """Create the Secret, or replace the values of these keys if it exists.

        The ``vault-init`` Job (#4044) stores what OpenBao gives it once.
        """
        if await self.create(name, data, "Opaque"):
            return
        try:
            await self._api.patch_namespaced_secret(
                name, self._namespace, {"stringData": dict(data)}, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            raise CoreSecretsError(f'cannot update Secret "{name}": {_describe(exc)}') from None

    async def delete(self, name: str) -> None:
        """Delete the Secret. One that does not exist is fine."""
        try:
            await self._api.delete_namespaced_secret(
                name, self._namespace, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            if exc.status == 404:
                return
            raise CoreSecretsError(f'cannot delete Secret "{name}": {_describe(exc)}') from None


def load_plan(environ: Mapping[str, str]) -> Plan:
    raw = environ.get(PLAN_ENV)
    if not raw:
        raise CoreSecretsError(f"{PLAN_ENV} is not set; the chart sets it on the Job.")
    try:
        return Plan.model_validate_json(raw)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise CoreSecretsError(f"{PLAN_ENV} is not a valid plan: {problems}") from None


async def _run_in_cluster(plan: Plan, namespace: str) -> None:
    # kubernetes_asyncio ships no type hints (see the mypy override in pyproject.toml).
    config.load_incluster_config()  # type: ignore[no-untyped-call]
    async with client.ApiClient() as api_client:
        await reconcile(plan, KubernetesSecretStore(client.CoreV1Api(api_client), namespace))


def main() -> int:
    try:
        plan = load_plan(os.environ)
        namespace = os.environ.get(NAMESPACE_ENV)
        if not namespace:
            raise CoreSecretsError(f"{NAMESPACE_ENV} is not set; the chart sets it on the Job.")
        asyncio.run(_run_in_cluster(plan, namespace))
    except CoreSecretsError as exc:
        print(f"core_secrets_failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"core_secrets_failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
