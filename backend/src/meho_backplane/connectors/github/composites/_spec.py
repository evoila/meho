# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The row of one gh-rest composite, shared by the registrar and the feature modules."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal, NamedTuple

from meho_backplane.operations._validate import ParamsCheck
from meho_backplane.operations.attribute_rules import Credential

__all__ = ["CompositeSpec"]


class CompositeSpec(NamedTuple):
    """Per-composite registration arguments.

    Field-table form rather than per-composite kwargs blocks: keeps the
    op_id / handler / schemas / group / tags / policy posture adjacent
    so a future maintainer reading the registrar sees the whole row at
    a glance. Common fields (``product`` / ``version`` / ``impl_id``)
    live on the call site in :mod:`._register`.
    """

    op_id: str
    handler: Callable[..., Awaitable[dict[str, Any]]]
    summary: str
    description: str
    parameter_schema: dict[str, Any]
    response_schema: dict[str, Any]
    group_key: str
    tags: list[str]
    safety_level: Literal["safe", "caution", "dangerous", "destructive"]
    requires_approval: bool
    llm_instructions: dict[str, Any] | None = None
    hard_to_undo: Literal["deletes", "stops", "overwrites"] | None = None
    changes_rights: bool | None = None
    effect: Literal["read", "change"] | None = None
    deletes: bool | None = None
    cannot_be_undone: bool | None = None
    runs_caller_code: bool | None = None
    turns_off_safeguard: bool | None = None
    interrupts_service: bool | None = None
    credential: Credential | None = None
    caller_address: bool | None = None
    #: The params check of the op; ``None`` means the shared owner/repo name check.
    params_check: ParamsCheck | None = None
