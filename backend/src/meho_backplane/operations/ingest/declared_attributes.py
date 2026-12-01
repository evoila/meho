# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The nine attributes of an imported operation, as a person or a pack declares them.

:class:`DeclaredAttributes` is the shape a person sends to confirm a group
(``POST /api/v1/connectors/{id}/groups/{group_key}/confirm-attributes``) and
the shape of one entry of a catalog row's ``attributes_overlay``. Every one of
the nine fields is required: a missing one refuses the whole request or the
whole catalog. ``credential`` is required too, and ``null`` means "no
credential".

This module imports nothing of MEHO, so :mod:`.catalog` can use it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["ATTRIBUTE_NAMES", "AttributesOverlayEntry", "DeclaredAttributes"]

#: The nine attributes, in the order of the rule table.
ATTRIBUTE_NAMES: tuple[str, ...] = (
    "effect",
    "credential",
    "changes_rights",
    "caller_address",
    "cannot_be_undone",
    "runs_caller_code",
    "turns_off_safeguard",
    "interrupts_service",
    "deletes",
)


class DeclaredAttributes(BaseModel):
    """All nine attributes of one operation. No field has a default."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    effect: Literal["read", "change"]
    credential: Literal["read", "mint", "write", "use"] | None
    changes_rights: bool
    caller_address: bool
    cannot_be_undone: bool
    runs_caller_code: bool
    turns_off_safeguard: bool
    interrupts_service: bool
    deletes: bool


class AttributesOverlayEntry(DeclaredAttributes):
    """One entry of a catalog row's ``attributes_overlay``.

    It names one imported operation by its exact ``method`` (upper-cased) and
    its spec path template, and declares its nine attributes.
    """

    method: str = Field(min_length=1, max_length=16)
    path: str = Field(min_length=1, max_length=512)

    @field_validator("method")
    @classmethod
    def _method_upper(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("attributes_overlay method must not be blank")
        return normalized

    @field_validator("path")
    @classmethod
    def _path_is_absolute(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith("/"):
            raise ValueError(f"attributes_overlay path {normalized!r} must start with '/'")
        return normalized

    @property
    def key(self) -> tuple[str, str]:
        """The ``(METHOD, path)`` of the operation this entry names."""
        return (self.method, self.path)
