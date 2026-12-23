# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The optional background login of a target (#7447).

``background_secret_ref`` is the path of a second login in the secret store.
Only the hourly topology refresh (:mod:`meho_backplane.topology.scheduler`)
uses it, and it uses nothing else: ``secret_ref`` is never read without a
person's token. A call by a person or an agent, a preview, a sensor and a
satellite runner never use the background login.

The login must be read-only in the vendor system. MEHO cannot check that.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import inspect

from meho_backplane.connectors._shared.credential_backend import split_credential_ref
from meho_backplane.settings import get_settings

if TYPE_CHECKING:
    from meho_backplane.db.models import Target

__all__ = ["BackgroundLoginUnavailableError", "same_stored_secret", "with_background_login"]


class BackgroundLoginUnavailableError(Exception):
    """The hourly refresh cannot use the target's background login.

    The text names the setting or field to fix, never a path or a value.
    """


def _stored_secret(ref: str) -> tuple[str, str]:
    """Return the store and the secret that *ref* reads, to compare two refs.

    The scheme, empty path parts and a ``#field`` are cut. For Google Secret
    Manager the version is cut too: two versions are one secret.
    """
    kind, store_ref = split_credential_ref(
        ref.strip(), default_backend=get_settings().credential_backend
    )
    parts = [part for part in store_ref.partition("#")[0].strip().split("/") if part]
    return kind, "/".join(parts[:2] if kind == "gsm" else parts)


def same_stored_secret(first: str | None, second: str | None) -> bool:
    """Whether both refs are set and MEHO reads the same stored secret for them."""
    if not first or not second:
        return False
    return _stored_secret(first) == _stored_secret(second)


def with_background_login(target: Target) -> Target:
    """Return a copy of *target* whose login is its background login.

    In the copy, ``secret_ref`` is the background path and
    ``secret_field_map`` is empty, because that map belongs to the main
    secret. The copy is in no database session, so it is never stored, and
    *target* does not change.

    Raises :class:`BackgroundLoginUnavailableError` when the target has no
    background login, or when it is the same stored secret as ``secret_ref``
    (the write path refuses that; this covers a row changed outside MEHO and
    a changed default store).
    """
    if not target.background_secret_ref:
        raise BackgroundLoginUnavailableError("the target has no background_secret_ref")
    if same_stored_secret(target.background_secret_ref, target.secret_ref):
        raise BackgroundLoginUnavailableError(
            "background_secret_ref is the same stored secret as secret_ref; "
            "set background_secret_ref to a separate read-only login"
        )
    model = type(target)
    values = {attr.key: getattr(target, attr.key) for attr in inspect(model).column_attrs}
    values["secret_ref"] = target.background_secret_ref
    values["secret_field_map"] = None
    return model(**values)
