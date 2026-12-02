# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What the credential card of a target shows, and how its form is read.

The card on the target page lets a person store the credential of one target
in the fields its connector declares (``credential_ways``). This module holds
the parts that do not render anything:

* :func:`plan_credential_card`: which of the card states applies (a form, "no
  credential needed", "command line for now", Google Secret Manager, ...) and
  the Vault mount and path the credential is stored at. The path is the
  target's own ``secret_ref``. The person never types it.
* :func:`read_stored_status`: whether a credential is stored there, with its
  version and time. It runs ``vault.kv.versions``, which returns no value.
  A long version history comes back shortened, with a link to the stored
  result; the details of the current version are then read from there.
* :func:`read_credential_form`: turns the submitted form into the fields of
  the chosen way. It never puts a submitted value into an error text.

The value is typed in the web console and goes only to ``vault.kv.put``. This
module never logs a value and never returns one in an error.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from meho_backplane.api.v1.connectors_target_form import _classes_for
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors._shared.credential_backend import split_credential_ref
from meho_backplane.connectors._shared.gsm_creds import GcpSecretManagerReadError, _parse_gsm_ref
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.target_form import CredentialWay
from meho_backplane.connectors.vault.ops_kv_folder import _deleted_at
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations.result_query import (
    QueryContractError,
    ResultHandleNotFoundError,
    ResultQueryOutputTooLargeError,
    ResultQuerySpec,
    ResultQueryTimeoutError,
    ResultReadRejectedError,
    run_result_query,
)
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.vault.routes import _DEFAULT_MOUNT, _OP_VERSIONS, _dispatch

__all__ = [
    "CredentialForm",
    "CredentialPlan",
    "StoredStatus",
    "plan_credential_card",
    "read_credential_form",
    "read_stored_status",
]

#: The longest value of one field. A kubeconfig or a private key is a few
#: kilobytes; this leaves room and still stops a huge paste at the form.
MAX_VALUE_LENGTH: Final[int] = 262_144

#: Form field names are ``field__<way key>__<field name>``, so two ways can
#: have a field with the same name.
FIELD_PREFIX: Final[str] = "field__"


@dataclass(frozen=True)
class CredentialPlan:
    """Which card state applies.

    ``state`` is one of ``form`` (a form is shown), ``no_credential`` (the
    connector needs none), ``cli`` (the connector has not declared its
    fields), ``gsm`` (Google Secret Manager), ``other_store`` (a store the
    console cannot write to) or ``no_path`` (the target has no secret path).
    """

    state: str
    ways: tuple[CredentialWay, ...] = ()
    #: The store of the credential: ``vault``, ``gsm``, another store kind,
    #: or empty when the target has no secret path. Also set in state ``cli``.
    store: str = ""
    #: Vault mount and path of the credential (store ``vault`` only).
    mount: str = ""
    path: str = ""
    #: The name of the secret to create by hand (store ``gsm``) or the store kind.
    store_name: str = ""
    #: The Google Cloud project of that secret (store ``gsm``), when the
    #: reference names one the loader can read.
    project: str = ""
    #: The Google Secret Manager reference is one the loader refuses (store
    #: ``gsm``). ``store_name`` then holds the whole reference.
    gsm_ref_invalid: bool = False


@dataclass(frozen=True)
class StoredStatus:
    """Whether a credential is stored. It never holds a value."""

    #: ``stored``, ``none`` or ``error``.
    state: str
    version: int | None = None
    changed_at: str | None = None
    #: The answer of a failed read, for the shared error text.
    envelope: dict[str, Any] | None = None
    error: str | None = None


@dataclass(frozen=True)
class CredentialForm:
    """The submitted form, read. ``errors`` never holds a submitted value."""

    way: CredentialWay | None
    data: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


def _declared_ways(
    classes: Sequence[type[Connector]], preferred_impl_id: str | None
) -> tuple[CredentialWay, ...] | None:
    """The ways of the one class that applies, or ``None`` when none declares them.

    Several classes of a product can serve one target. When the target names
    a preferred implementation (``<impl_id>`` or ``<impl_id>-<version>``, as
    the resolver reads it), only that class counts, also when it declares
    nothing: the card never takes the fields of a sibling. Without a
    preference, classes that declare different ways count as not declared: a
    wrong form is worse than no form.
    """
    if preferred_impl_id:
        chosen = [
            c
            for c in classes
            if c.impl_id == preferred_impl_id
            or (c.impl_id and c.version and f"{c.impl_id}-{c.version}" == preferred_impl_id)
        ]
        if chosen:
            classes = chosen
            if any(c.credential_ways is None for c in chosen):
                return None
    declared = [c for c in classes if c.credential_ways is not None]
    if not declared:
        return None
    first = declared[0].credential_ways
    if all(c.credential_ways == first for c in declared):
        return first
    return None


def _store_of(target: TargetORM) -> CredentialPlan:
    """The store and path of *target*'s credential, as a plan without a state."""
    secret_ref = (target.secret_ref or "").strip()
    if not secret_ref:
        return CredentialPlan(state="")
    kind, store_ref = split_credential_ref(
        secret_ref, default_backend=get_settings().credential_backend
    )
    if kind == "gsm":
        # The loader's own parser, so a version or a field part never shows
        # as part of the secret name.
        try:
            project, secret, _version, _field = _parse_gsm_ref(store_ref, target_name=target.name)
        except GcpSecretManagerReadError:
            return CredentialPlan(state="", store="gsm", store_name=store_ref, gsm_ref_invalid=True)
        return CredentialPlan(state="", store="gsm", store_name=secret, project=project)
    if kind != "vault":
        return CredentialPlan(state="", store=kind, store_name=kind)
    return CredentialPlan(
        state="", store="vault", mount=_DEFAULT_MOUNT, path=store_ref.strip().strip("/")
    )


async def plan_credential_card(operator: Operator, target: TargetORM) -> CredentialPlan:
    """Decide the state of the credential card for *target*.

    The store and the path come first, so a connector that declares no
    fields (state ``cli``) still shows where its credential is.
    """
    classes = await _classes_for(operator, target.product.strip().lower())
    ways = _declared_ways(classes, target.preferred_impl_id)
    if ways is not None and not ways:
        return CredentialPlan(state="no_credential")
    store = _store_of(target)
    if ways is None:
        return replace(store, state="cli")
    if not store.store:
        return CredentialPlan(state="no_path", ways=ways)
    if store.store == "gsm":
        return replace(store, state="gsm", ways=ways)
    if store.store != "vault":
        return replace(store, state="other_store", ways=ways)
    return replace(store, state="form", ways=ways)


def _stored_from_versions(result: Mapping[str, Any]) -> StoredStatus:
    """Read ``current_version`` and its time out of a ``vault.kv.versions`` result."""
    current = result.get("current_version")
    versions = result.get("versions")
    if not isinstance(current, int) or isinstance(current, bool) or not isinstance(versions, dict):
        return StoredStatus(state="none")
    meta = versions.get(str(current))
    if not isinstance(meta, dict):
        return StoredStatus(state="none")
    # A deletion that Vault has only scheduled leaves the version in use.
    if _deleted_at(meta, datetime.now(UTC)):
        return StoredStatus(state="none")
    created = meta.get("created_time")
    return StoredStatus(
        state="stored",
        version=current,
        changed_at=created if isinstance(created, str) else None,
    )


_HANDLE_READ_ERRORS: Final = (
    QueryContractError,
    ResultHandleNotFoundError,
    ResultQueryOutputTooLargeError,
    ResultQueryTimeoutError,
    ResultReadRejectedError,
)


def _handle_id(envelope: Mapping[str, Any]) -> UUID | None:
    handle = envelope.get("handle")
    raw = handle.get("handle_id") if isinstance(handle, Mapping) else None
    try:
        return UUID(str(raw)) if raw else None
    except ValueError:
        return None


def _whole_number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def _read_path(operator: Operator, handle_id: UUID, path: str) -> Any:
    answer = await run_result_query(operator, handle_id, ResultQuerySpec(path=path))
    return answer.get("value")


async def _stored_from_handle(
    operator: Operator, handle_id: UUID, summary: Mapping[str, Any]
) -> StoredStatus:
    """Read the current version's details from the stored ``vault.kv.versions`` result.

    Any read that fails gives "error": the card then cannot tell, and never
    says that no credential is stored.
    """
    try:
        current = _whole_number(summary.get("current_version"))
        if current is None:
            current = _whole_number(await _read_path(operator, handle_id, "/current_version"))
        if current is None:
            return StoredStatus(state="error", error="versions_unreadable")
        meta = await _read_path(operator, handle_id, f"/versions/{current}")
    except _HANDLE_READ_ERRORS:
        return StoredStatus(state="error", error="versions_unreadable")
    return _stored_from_versions({"current_version": current, "versions": {str(current): meta}})


async def read_stored_status(
    operator: Operator, connector_id: str | None, mount: str, path: str
) -> StoredStatus:
    """Run ``vault.kv.versions`` and say whether a credential is stored.

    A path with no secret is "none". Any other failure is "error": the card
    then says it cannot tell, never "not stored".
    """
    if connector_id is None:
        return StoredStatus(state="error", error="no_vault_connector")
    envelope = await _dispatch(operator, connector_id, _OP_VERSIONS, "", mount, path)
    if envelope.get("status") == "ok":
        result = envelope.get("result") or {}
        handle_id = _handle_id(envelope)
        if handle_id is not None and not isinstance(result.get("versions"), dict):
            return await _stored_from_handle(operator, handle_id, result)
        return _stored_from_versions(result)
    extras = envelope.get("extras") or {}
    if extras.get("exception_class") == "InvalidPath":
        return StoredStatus(state="none")
    return StoredStatus(state="error", envelope=envelope)


def read_credential_form(
    form: Mapping[str, Any], ways: tuple[CredentialWay, ...]
) -> CredentialForm:
    """Read the submitted form for the chosen way.

    Only the fields of the chosen way are read. An empty required field, a
    value that is not text (a file upload) and a value over the length limit
    give a short error that names the field, never the value.
    """
    way_key = form.get("way")
    way = next((w for w in ways if w.key == way_key), None)
    if way is None:
        return CredentialForm(way=None, errors={"way": "Choose how MEHO signs in to this system."})
    data: dict[str, str] = {}
    errors: dict[str, str] = {}
    for item in way.fields:
        raw = form.get(f"{FIELD_PREFIX}{way.key}__{item.name}")
        if raw is not None and not isinstance(raw, str):
            errors[item.name] = "Send this field as text."
        elif raw is None or raw == "":
            if item.required:
                errors[item.name] = "This field is required."
        elif len(raw) > MAX_VALUE_LENGTH:
            errors[item.name] = f"This field is longer than {MAX_VALUE_LENGTH} characters."
        else:
            data[item.name] = raw
    if not data and not errors:
        errors["_form"] = "Fill in at least one field."
    return CredentialForm(way=way, data=data, errors=errors)
