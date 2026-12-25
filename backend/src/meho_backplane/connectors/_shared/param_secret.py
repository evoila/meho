# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read the secret that an operation input names.

An operation never takes a password or a key as an input. It takes a
reference to a stored secret, and the handler reads the secret when the call
runs. :func:`split_secret_ref` takes the one-text form ``<path>#<field>``
apart, and :func:`read_param_secret` reads the fields.

The read is :func:`~meho_backplane.connectors._shared.vault_creds.load_param_secret_data`:
it runs under the caller's identity, and it refuses a reference the caller
may not name. No error here holds a secret value or the text of the input.

The connector kit exports both functions (``meho_connector_kit``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors._shared.credential_backend import CredentialsReadError
from meho_backplane.connectors._shared.vault_creds import (
    DEFAULT_KV_MOUNT,
    BasicCredentialsTargetLike,
    OperatorTokenRequiredError,
    SecretRefReadError,
    VaultCredentialsReadError,
    load_param_secret_data,
    secret_ref_prefix,
    strip_credential_value,
)
from meho_backplane.connectors.base import ConnectorInvalidParamsError

__all__ = ["SecretRefFieldError", "read_param_secret", "split_secret_ref"]


class SecretRefFieldError(SecretRefReadError):
    """The secret that an input names has no usable text under a field.

    It is a :class:`SecretRefReadError`, so the caller gets
    ``vault_credentials_read_error``. The message names the input and the
    field, never a value.
    """

    def __init__(self, *, param: str, secret_ref: str, field: str) -> None:
        self.param = param
        self.ref_prefix = secret_ref_prefix(secret_ref)
        self.cause_class = type(self).__name__
        VaultCredentialsReadError.__init__(
            self, f"the secret named by {param} has no text under the field {field!r}"
        )


@dataclass(frozen=True, slots=True)
class _RefTarget:
    """Points the shared read at the reference of the call, not at the target's own login."""

    name: str
    host: str
    secret_ref: str


def split_secret_ref(value: object, *, param: str) -> tuple[str, str]:
    """Split ``<path>#<field>`` into ``(path, field)``.

    Any other shape raises :class:`ConnectorInvalidParamsError`, which names
    *param* and never repeats *value*: a caller may have sent the secret
    itself by mistake.
    """
    if isinstance(value, str):
        path, mark, field = value.strip().partition("#")
        clean = all(sign.isprintable() and not sign.isspace() for sign in path + field)
        if mark and path and field and "#" not in field and clean:
            return path, field
    raise ConnectorInvalidParamsError(
        f"{param} must name a stored secret and one of its fields as '<path>#<field>', "
        "with no spaces",
        param=param,
    )


async def read_param_secret(
    target: BasicCredentialsTargetLike,
    operator: Operator,
    secret_ref: str,
    *,
    param: str,
    fields: Sequence[str],
    optional: Sequence[str] = (),
    mount: str | None = None,
) -> dict[str, str]:
    """Read *fields* of the secret at the path *secret_ref*, in one read.

    *param* is the name of the input that gave the reference; errors name it.
    *mount* is the KV mount in Vault; ``None`` or an empty text means the
    default mount. The answer has every field of *fields*, and each field of
    *optional* that is set. Space and new lines around a value are removed.

    The target's own login is never read, also when *secret_ref* is empty.

    Raises:
        ConnectorInvalidParamsError: *secret_ref* is empty or not text, or
            *mount* is not text.
        OperatorTokenRequiredError: the call has no person's token to read with.
        SecretRefReadError: the caller may not name the secret, the store
            refused or failed, the secret is deleted or has a wrong shape, or
            a field holds no text (a number, a list and an empty text do not
            count as text).
    """
    one_text = (str, bytes, bytearray)
    if isinstance(fields, one_text) or isinstance(optional, one_text):
        raise TypeError("fields and optional take a tuple of field names, not one text")
    if not fields:
        raise ValueError("name at least one field to read")
    if not isinstance(secret_ref, str) or not secret_ref.strip():
        raise ConnectorInvalidParamsError(
            f"{param} is empty: name the path of the stored secret", param=param
        )
    if mount is not None and not isinstance(mount, str):
        raise ConnectorInvalidParamsError(f"the mount of {param} must be text", param=param)
    ref = secret_ref.strip()
    try:
        data = await load_param_secret_data(
            _RefTarget(name=str(target.name), host=str(target.host), secret_ref=ref),
            operator,
            param=param,
            mount=(mount or "").strip() or DEFAULT_KV_MOUNT,
        )
    except (SecretRefReadError, OperatorTokenRequiredError):
        raise
    except CredentialsReadError as exc:
        # A deleted secret, a path in the store's API form or a bad Google
        # payload. The store's text blames the target and can hold the path.
        raise SecretRefReadError(param=param, secret_ref=ref, cause=exc) from exc
    found: dict[str, str] = {}
    for field in (*fields, *optional):
        raw = data.get(field)
        text = strip_credential_value(raw) if isinstance(raw, str) else ""
        if text:
            found[field] = text
        elif field in fields or not (raw is None or isinstance(raw, str)):
            raise SecretRefFieldError(param=param, secret_ref=ref, field=field)
    return found
