# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Write the CA of the made TLS Secret into the public ConfigMap.

The chart runs this module as the ``ca-publish`` Helm hook Job
(``deploy/charts/meho/templates/core-ca-publish-job.yaml``) after every
install, upgrade and rollback, while the chart makes the TLS Secret
``<release>-core-tls`` itself. Rules (docs/codebase/core-secrets.md):

* The Job reads the TLS Secret once and takes only ``tls.crt`` and
  ``ca.crt``. It decodes them to bytes, never to text.
* :func:`meho_backplane.core.tls.publishable_ca` decides. A missing Secret,
  a missing key or unreadable data is a reason, not an error. When the
  Secret cannot be read, or anything else fails before the write, the CA
  could not be checked: ``ca.crt`` is emptied all the same.
* One patch of the ConfigMap with two strings: ``ca.crt`` (the CA as PEM,
  or empty) and ``status`` (one fixed sentence that names the Secret, the
  host or a date, never certificate or key text).
* It never fails: every error is one log line, and :func:`main` returns 0.
  When the write itself fails, the ConfigMap keeps its last value.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
import sys
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from kubernetes_asyncio import client, config
from kubernetes_asyncio.client.exceptions import ApiException

from meho_backplane.core.tls import publishable_ca

__all__ = [
    "CONFIG_MAP_ENV",
    "HOST_ENV",
    "NAMESPACE_ENV",
    "SECRET_ENV",
    "CaStore",
    "KubernetesCaStore",
    "ca_status",
    "main",
    "publish",
]

NAMESPACE_ENV = "POD_NAMESPACE"
SECRET_ENV = "MEHO_CORE_TLS_SECRET"
CONFIG_MAP_ENV = "MEHO_CORE_CA_CONFIG_MAP"
HOST_ENV = "MEHO_CORE_CA_HOST"
# The two keys the Job reads. Every other key of the Secret stays untouched.
_KEYS = ("tls.crt", "ca.crt")
# Seconds per Kubernetes API call, as in the `secrets` Job.
_API_TIMEOUT_S = 30


class CaStore(Protocol):
    """The two Kubernetes calls the Job needs, in one namespace."""

    async def read_secret(self, name: str) -> Mapping[str, str] | None:
        """Return the Secret's ``data`` (base64 values), or ``None`` if it does not exist."""

    async def patch_config_map(self, name: str, data: Mapping[str, str]) -> None:
        """Set these keys of the ConfigMap's ``data``."""


def _decode(data: Mapping[str, str], key: str) -> bytes | None:
    value = data.get(key)
    if value is None:
        return None
    return base64.b64decode(value, validate=True)


def ca_status(secret: str, data: Mapping[str, str] | None, host: str) -> tuple[str, str]:
    """Return the two ConfigMap values: ``ca.crt`` (PEM or empty) and ``status``."""
    if data is None:
        reason = "does not exist"
    else:
        try:
            tls_crt, ca_crt = (_decode(data, key) for key in _KEYS)
        except binascii.Error:
            reason = "has unreadable data"
        else:
            pem, reason = publishable_ca(tls_crt, ca_crt, host)
            if pem is not None:
                return pem, f"published: {reason}"
    return "", (
        f'not published: Secret "{secret}" {reason}. Hand out the CA of that certificate yourself.'
    )


def _http(exc: ApiException) -> str:
    """Status code and reason only; never the headers or the body."""
    return f"HTTP {exc.status} {exc.reason}"


def _unchecked(secret: str, exc: Exception) -> str:
    """The ``status`` when the CA could not be checked; no exception text."""
    cause = _http(exc) if isinstance(exc, ApiException) else type(exc).__name__
    return (
        f'not published: the CA of Secret "{secret}" could not be checked ({cause}). '
        "Run helm upgrade to try again."
    )


async def publish(store: CaStore, *, secret: str, config_map: str, host: str) -> str:
    """Read the Secret, write the ConfigMap once, and return the one log line."""
    try:
        ca_crt, status = ca_status(secret, await store.read_secret(secret), host)
    except Exception as exc:
        ca_crt, status = "", _unchecked(secret, exc)
    try:
        await store.patch_config_map(config_map, {"ca.crt": ca_crt, "status": status})
    except ApiException as exc:
        return f"configmap {config_map}: not written: {_http(exc)}"
    return f"configmap {config_map}: {status}"


class KubernetesCaStore:
    """:class:`CaStore` over the Kubernetes API (``CoreV1Api``)."""

    def __init__(self, api: Any, namespace: str) -> None:
        self._api = api
        self._namespace = namespace

    async def read_secret(self, name: str) -> Mapping[str, str] | None:
        try:
            secret = await self._api.read_namespaced_secret(
                name, self._namespace, _request_timeout=_API_TIMEOUT_S
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        data: Mapping[str, str] = secret.data or {}
        return data

    async def patch_config_map(self, name: str, data: Mapping[str, str]) -> None:
        await self._api.patch_namespaced_config_map(
            name, self._namespace, {"data": dict(data)}, _request_timeout=_API_TIMEOUT_S
        )


def _setting(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name)
    if not value:
        raise LookupError(f"{name} is not set; the chart sets it on the Job.")
    return value


async def _run_in_cluster(environ: Mapping[str, str]) -> str:
    namespace, secret, config_map, host = (
        _setting(environ, name) for name in (NAMESPACE_ENV, SECRET_ENV, CONFIG_MAP_ENV, HOST_ENV)
    )
    # kubernetes_asyncio ships no type hints (see the mypy override in pyproject.toml).
    load_config: Callable[[], None] = config.load_incluster_config
    load_config()
    async with client.ApiClient() as api_client:
        store = KubernetesCaStore(client.CoreV1Api(api_client), namespace)
        return await publish(store, secret=secret, config_map=config_map, host=host)


def main() -> int:
    """Publish the CA, print one line, and return 0, whatever happens."""
    try:
        line = asyncio.run(_run_in_cluster(os.environ))
    except Exception as exc:
        line = f"configmap: not written: {type(exc).__name__}: {exc}"
    print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
