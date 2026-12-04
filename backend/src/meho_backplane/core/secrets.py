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
  rights on Secrets. A CA certificate is public. An existing ConfigMap is
  kept. On an upgrade of an older install the CA comes from the kept Secret.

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

from cryptography.fernet import Fernet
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

    async def read_data(self, name: str) -> dict[str, str] | None:
        """Return the Secret's decoded values, or ``None`` if it does not exist."""
        ...

    async def read_config_map(self, name: str) -> dict[str, str] | None:
        """Return the ConfigMap's data, or ``None`` if it does not exist."""
        ...

    async def create_config_map(self, name: str, data: Mapping[str, str]) -> bool:
        """Create the ConfigMap: ``True`` if created, ``False`` if it already existed."""
        ...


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


@dataclass
class _CaMap:
    """The CA ConfigMap of one made TLS Secret, and what to do with it."""

    entry: MakeEntry
    name: str
    exists: bool
    ca: str | None = None
    # The kept ConfigMap holds another CA than the kept Secret, for example
    # after the Secret got the customer's certificate.
    stale: bool = False


async def _read_ca_maps(plan: Plan, store: SecretStore, missing: list[MakeEntry]) -> list[_CaMap]:
    """Read every CA ConfigMap, and the CA of each kept TLS Secret that needs one."""
    maps: list[_CaMap] = []
    for entry in plan.make:
        if not entry.ca_config_map:
            continue
        stored = await store.read_config_map(entry.ca_config_map)
        if stored is not None and entry in missing:
            raise CoreSecretsError(
                f'ConfigMap "{entry.ca_config_map}" exists, but Secret "{entry.name}" '
                "does not, so the ConfigMap would keep an old CA; delete the ConfigMap "
                "and run the upgrade again."
            )
        ca_map = _CaMap(entry, entry.ca_config_map, stored is not None)
        if entry not in missing:
            ca_map.ca = ((await store.read_data(entry.name)) or {}).get("ca.crt")
            ca_map.stale = stored is not None and stored.get("ca.crt") != ca_map.ca
        maps.append(ca_map)
    return maps


async def _write_ca_maps(
    maps: list[_CaMap], made: Mapping[str, Mapping[str, str]], store: SecretStore
) -> None:
    for ca_map in maps:
        if ca_map.stale:
            _say(
                ca_map.name,
                f'kept, but it holds another CA than Secret "{ca_map.entry.name}"; '
                "delete the ConfigMap so the next upgrade makes it again",
                "configmap",
            )
            continue
        if ca_map.exists:
            _say(ca_map.name, "kept", "configmap")
            continue
        ca = ca_map.ca or made.get(ca_map.entry.name, {}).get("ca.crt")
        if ca is None:
            # The Secret was made by someone else at the same time (409).
            ca = ((await store.read_data(ca_map.entry.name)) or {}).get("ca.crt")
        if not ca:
            _say(ca_map.name, f'not made, Secret "{ca_map.entry.name}" holds no CA', "configmap")
            continue
        created = await store.create_config_map(ca_map.name, {"ca.crt": ca})
        _say(ca_map.name, "created" if created else "kept", "configmap")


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
    ca_maps = await _read_ca_maps(plan, store, missing)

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
    await _write_ca_maps(ca_maps, made, store)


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

    async def read_config_map(self, name: str) -> dict[str, str] | None:
        try:
            config_map = await self._api.read_namespaced_config_map(
                name, self._namespace, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise CoreSecretsError(f'cannot read ConfigMap "{name}": {_describe(exc)}') from None
        return dict(config_map.data or {})

    async def create_config_map(self, name: str, data: Mapping[str, str]) -> bool:
        body = client.V1ConfigMap(
            api_version="v1",
            kind="ConfigMap",
            metadata=client.V1ObjectMeta(name=name, labels=dict(MANAGED_BY_LABELS)),
            data=dict(data),
        )
        try:
            await self._api.create_namespaced_config_map(
                self._namespace, body, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            if exc.status == 409:
                return False
            raise CoreSecretsError(f'cannot create ConfigMap "{name}": {_describe(exc)}') from None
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
