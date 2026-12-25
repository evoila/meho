# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Passwords kept at a site: the ``local:<name>`` secret reference.

The passwords for a site's systems are files in a folder at that site. A
satellite runner reads the file ``<name>`` from the folder that
``MEHO_RUNNER_LOCAL_SECRETS_DIR`` names. The customer fills the folder; MEHO
never writes it. The central MEHO knows only the reference, never the value,
and refuses to read a ``local:`` reference itself.

One file holds one secret: a JSON object with the fields the connector needs,
for example ``{"username": "...", "password": "..."}``.

Every failure raises. No error text holds a value from a file: MEHO writes each
text itself, and an error of the JSON reader is never chained.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Final

from meho_backplane.connectors._shared.credential_backend import (
    LOCAL_CREDENTIAL_SCHEME,
    CredentialsReadError,
    is_local_secret_name,
    register_credential_backend,
)
from meho_backplane.own_message import ConnectorOwnMessage

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator

__all__ = [
    "LOCAL_SECRETS_DIR_ENV",
    "LOCAL_SECRET_MISSING_CODE",
    "LOCAL_SECRET_MISSING_TEXT",
    "LocalCredentialBackend",
    "LocalSecretError",
    "LocalSecretKeptAtSiteError",
    "LocalSecretMissingError",
    "LocalSecretsNotSetUpError",
]

#: The folder with the site's passwords. Not set: this runner reads none.
LOCAL_SECRETS_DIR_ENV: Final = "MEHO_RUNNER_LOCAL_SECRETS_DIR"

#: The ``error_code`` of a runner result whose password file is not there, and
#: the reason MEHO shows on the check.
LOCAL_SECRET_MISSING_CODE: Final = "local_secret_missing"
LOCAL_SECRET_MISSING_TEXT: Final = "password missing at the site"

#: Largest password file MEHO reads: 1 MiB, the limit of a Kubernetes Secret.
_MAX_FILE_BYTES: Final = 1024 * 1024

#: Rights a password file must not give: write for its group, any for others.
_REFUSED_MODE: Final = 0o027


class LocalSecretError(ConnectorOwnMessage, CredentialsReadError):
    """A password kept at a site could not be read. The text holds no value."""


class LocalSecretKeptAtSiteError(LocalSecretError):
    """The central MEHO was asked to read a password that is kept at a site."""


class LocalSecretsNotSetUpError(LocalSecretError):
    """This runner has no folder of passwords set."""


class LocalSecretMissingError(LocalSecretError):
    """The site's folder has no file with the name of the reference."""


def _read_file(folder: Path, name: str) -> bytes:
    """Return the bytes of the password file *name* in *folder*.

    A link is followed only inside *folder*: Kubernetes mounts each key of a
    Secret as a link to a file in a hidden folder next to it.
    """
    path = (folder / name).resolve()
    if not path.is_relative_to(folder.resolve()):
        raise LocalSecretError(
            f"the password file {name!r} is a link to a place outside the folder"
        )
    try:
        # O_NONBLOCK: opening a pipe must not wait for a writer. O_NOFOLLOW: the
        # links are resolved above; a link put there since then is refused.
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise LocalSecretMissingError(LOCAL_SECRET_MISSING_TEXT) from None
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise LocalSecretError(f"the password file {name!r} is not a plain file")
        if info.st_mode & _REFUSED_MODE:
            raise LocalSecretError(
                f"the password file {name!r} has mode {stat.S_IMODE(info.st_mode):04o}: other "
                "users can use it or its group can change it. Set its mode to 0600, or to 0440 in "
                "a Kubernetes Secret mount"
            )
        content = handle.read(_MAX_FILE_BYTES + 1)
    if len(content) > _MAX_FILE_BYTES:
        raise LocalSecretError(f"the password file {name!r} is larger than 1 MiB")
    return content


def _parse_fields(content: bytes, name: str) -> dict[str, object]:
    """Return the fields of a password file, or raise without any of its content."""
    try:
        fields = json.loads(content)
    except (ValueError, RecursionError):
        # The error of the JSON reader holds the whole file. Raise below, outside
        # this block, so it is not kept as the context of MEHO's error.
        fields = None
    if not isinstance(fields, dict) or not fields:
        raise LocalSecretError(
            f"the password file {name!r} is not a JSON object with fields, "
            'for example {"username": "", "password": ""} with each value filled in'
        )
    if any(
        value is None or (isinstance(value, str) and not value.strip()) for value in fields.values()
    ):
        raise LocalSecretError(f"the password file {name!r} has a field with no value")
    return fields


def _load(folder: Path, name: str) -> dict[str, object]:
    try:
        content = _read_file(folder, name)
    except (OSError, RuntimeError) as exc:
        # Only the class: the text of an OSError holds the path.
        raise LocalSecretError(
            f"the password file {name!r} could not be read ({type(exc).__name__})"
        ) from None
    return _parse_fields(content, name)


class LocalCredentialBackend:
    """Read ``local:<name>`` from the site's folder, on a runner only."""

    async def load_secret_data(
        self,
        secret_ref: str,
        operator: Operator,
        *,
        target_name: str,
        mount: str = "",
    ) -> dict[str, object]:
        """Return the fields of the password file *secret_ref*."""
        del target_name, mount
        if operator.in_code_kind != "runner":
            raise LocalSecretKeptAtSiteError(
                "this password is kept at a site; only a runner reads it"
            )
        if not is_local_secret_name(secret_ref):
            raise LocalSecretError(
                "the name after 'local:' must be a plain file name: letters, digits, '.', '_' "
                "and '-', with no '/', no '..' and no '.' or '-' at the start"
            )
        folder = os.environ.get(LOCAL_SECRETS_DIR_ENV, "").strip()
        if not folder:
            raise LocalSecretsNotSetUpError(
                f"{LOCAL_SECRETS_DIR_ENV} is not set, so this runner reads no password "
                "kept at its site"
            )
        return await asyncio.to_thread(_load, Path(folder), secret_ref)


register_credential_backend(LOCAL_CREDENTIAL_SCHEME, LocalCredentialBackend())
