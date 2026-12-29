# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One folder of the tenant's Vault secrets, for the "Add target" wizard.

The person opens folders and picks a secret, so nobody copies a path. The names
come from ``vault.kv.list``, run in process like on the Vault page: with the same
policy, audit row and tenant folder rule. That operation returns names, never a
value.

A folder that cannot be read is an error with a reason, never an empty folder.
A long list is read from its stored result up to :data:`MAX_NAMES`; when there
are more, ``complete`` is ``False`` and the page says so.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.vault.tenant_paths import TENANT_SECRET_PREFIX
from meho_backplane.operations.result_query import read_result_window
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.connectors.credential_plan import _HANDLE_READ_ERRORS, _handle_id
from meho_backplane.ui.routes.vault.routes import (
    _DEFAULT_MOUNT,
    _OP_LIST,
    _default_path,
    _dispatch,
    _vault_connector_id,
)

__all__ = ["MAX_NAMES", "SecretFolder", "folder_of", "read_secret_folder", "secret_ref_of"]

#: The most names one folder shows.
MAX_NAMES: Final[int] = 1000
_PAGE_ROWS: Final[int] = 250


@dataclass(frozen=True)
class SecretFolder:
    """The names directly in one folder, or why they cannot be read."""

    #: The folder the list starts in: the tenant's own.
    root: str
    path: str
    folders: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    complete: bool = True
    #: A short code, or the failed answer for the shared Vault error text.
    error: str | None = None
    envelope: dict[str, Any] | None = None
    mount: str = _DEFAULT_MOUNT

    @property
    def readable(self) -> bool:
        return self.error is None and self.envelope is None

    @property
    def trail(self) -> list[tuple[str, str]]:
        """``(name, path)`` of each folder from the start folder down to this one."""
        if self.path != self.root and not self.path.startswith(f"{self.root}/"):
            return []
        steps: list[tuple[str, str]] = []
        path = self.root
        for name in filter(None, self.path[len(self.root) :].split("/")):
            path = f"{path}/{name}"
            steps.append((name, path))
        return steps


def secret_ref_of(path: str) -> str:
    """The ``secret_ref`` of a target for the Vault secret at *path*.

    A bare path goes to the store this install uses by default, so an install
    with another default needs the word ``vault:`` in front.
    """
    return path if get_settings().credential_backend == "vault" else f"vault:{path}"


def folder_of(secret_ref: str) -> str:
    """The folder that holds *secret_ref*; empty when it is in none."""
    return secret_ref.removeprefix("vault:").strip("/").rpartition("/")[0]


async def _names(operator: Operator, envelope: dict[str, Any]) -> tuple[list[str], bool] | None:
    """All names of an ``ok`` answer and whether that is all; ``None`` when unreadable."""
    handle_id = _handle_id(envelope)
    if handle_id is None:
        result = envelope.get("result")
        keys = result.get("keys") if isinstance(result, Mapping) else None
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            return None
        return keys[:MAX_NAMES], len(keys) <= MAX_NAMES
    names: list[str] = []
    while len(names) < MAX_NAMES:
        try:
            page = await read_result_window(operator, handle_id, len(names), _PAGE_ROWS)
        except _HANDLE_READ_ERRORS:
            return None
        rows = page["rows"]
        found = [
            row["value"]
            for row in rows
            if isinstance(row, Mapping) and isinstance(row.get("value"), str)
        ]
        if len(found) != len(rows):
            return None
        names += found
        if len(names) >= page["total_rows"]:
            return names, True
        if not rows:
            # The stored result holds fewer names than Vault listed.
            break
    return names, False


async def read_secret_folder(operator: Operator, folder: str) -> SecretFolder:
    """List *folder*, or the tenant's own folder when *folder* is empty."""
    root = _default_path(operator) or f"{TENANT_SECRET_PREFIX}/{operator.tenant_id}"
    path = folder.strip().strip("/") or root
    connector_id = await _vault_connector_id(operator)
    if connector_id is None:
        return SecretFolder(root, path, error="no_vault_connector")
    envelope = await _dispatch(operator, connector_id, _OP_LIST, "", _DEFAULT_MOUNT, path)
    if envelope.get("status") != "ok":
        return SecretFolder(root, path, envelope=envelope)
    found = await _names(operator, envelope)
    if found is None:
        return SecretFolder(root, path, error="names_unreadable")
    names, complete = found
    return SecretFolder(
        root,
        path,
        folders=tuple(sorted(n.rstrip("/") for n in names if n.endswith("/"))),
        secrets=tuple(sorted(n for n in names if not n.endswith("/"))),
        complete=complete,
    )
