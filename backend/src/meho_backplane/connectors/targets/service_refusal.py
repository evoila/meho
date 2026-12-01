# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The text of a target service refusal in ``targets.register``, ``.update`` and ``.remove``.

The target service (``api/v1/targets.py``) refuses a write with a
:class:`fastapi.HTTPException`. Its REST answer may quote what the caller
sent. The typed operations turn it into one line, and that line reaches
the stored result and the audit row of an approved run. So the line keeps
only text that is known to hold no sent value:

* a structured ``detail`` keeps the keys of :data:`_DETAIL_KEYS_WITHOUT_INPUT`,
  and its ``message`` only for a kind in :data:`_KINDS_WITH_FIXED_MESSAGE`;
* a string ``detail`` stays only when it is in :data:`_FIXED_STRING_DETAILS`.
  A refused Keycloak realm gets the realm check's text without the value,
  and a refused Vault login mount keeps its fixed reason.
  Any other string gets a fixed text for its status.
"""

from __future__ import annotations

from typing import Final

from fastapi import HTTPException

from meho_backplane.api.v1.targets import TLS_PIN_EXCLUSION_DETAIL
from meho_backplane.input_refusal import FixedMessageError
from meho_backplane.targets.required_extras import KeycloakRealmError
from meho_backplane.targets.vault_login_extras import VAULT_LOGIN_ROLE_REQUIRES_PLATFORM_ADMIN

__all__ = ["service_refusal_text"]

#: Keys of a structured service ``detail`` that hold no sent value. Any other
#: key (``product``, ``secret_ref``, ``message``, ...) can quote the input.
_DETAIL_KEYS_WITHOUT_INPUT: Final[tuple[str, ...]] = (
    "kind",
    "error",
    "field",
    "setting",
    "valid_products",
    "valid_impl_ids",
    "tenant_prefix",
    "expected_secret_ref",
    "graph_node_refs",
)

#: Kinds of a structured ``detail`` whose ``message`` is fixed text and numbers.
_KINDS_WITH_FIXED_MESSAGE: Final[frozenset[str]] = frozenset(
    {"extras_too_large", "invalid_null", "secret_field_map_too_large"}
)

#: A fixed next step for a kind whose own ``message`` is not kept.
_KIND_NEXT_STEP: Final[dict[str, str]] = {
    "target_has_references": "send force=true to remove the target anyway",
}

#: String details of the target service that are fixed text.
_FIXED_STRING_DETAILS: Final[frozenset[str]] = frozenset(
    {TLS_PIN_EXCLUSION_DETAIL, VAULT_LOGIN_ROLE_REQUIRES_PLATFORM_ADMIN}
)

#: The text for any other string detail, by status.
_STATUS_TEXT: Final[dict[int, str]] = {
    409: "name: a target with this name already exists in your tenant (conflict)",
}
_OTHER_STATUS_TEXT: Final[str] = "the target service refused the call"


def service_refusal_text(exc: HTTPException) -> str:
    """One line for a target service refusal, with no value that the caller sent."""
    detail = exc.detail
    status = exc.status_code
    if isinstance(detail, dict):
        kind = detail.get("kind")
        parts = [f"{key}={detail[key]!r}" for key in _DETAIL_KEYS_WITHOUT_INPUT if key in detail]
        if kind in _KINDS_WITH_FIXED_MESSAGE and isinstance(detail.get("message"), str):
            parts.append(detail["message"])
        if isinstance(kind, str) and kind in _KIND_NEXT_STEP:
            parts.append(_KIND_NEXT_STEP[kind])
        return f"{status}: {', '.join(parts) or 'invalid target parameters'}"
    if isinstance(detail, str) and detail in _FIXED_STRING_DETAILS:
        return detail
    if isinstance(exc.__cause__, KeycloakRealmError):
        return f"{status}: {exc.__cause__.fixed_text}"
    if isinstance(exc.__cause__, FixedMessageError):
        return f"{status}: {exc.__cause__}"
    return f"{status}: {_STATUS_TEXT.get(status, _OTHER_STATUS_TEXT)}"
