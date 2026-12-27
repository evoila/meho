# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Change only the ``limits`` part of the install's stored policy.

The policy page sends two levels, not a file. :func:`plan_limits` reads the
stored policy of the install, sets the two outer limits in it, writes it as
a policy file and plans the import of that file
(:func:`~meho_backplane.policy.service.build_plan`). Every other part stays
as stored. Nothing is written here: the file goes through ``policy.apply``.

The import replaces the whole policy. So a stored policy that MEHO cannot
read in full is refused with :class:`InstallPolicyNotReadableError`, never
counted as empty: :func:`readable_install_document` accepts it only when the
model of the file gives back the same meaning, with no part lost.

The file holds no ``risk_levels`` part and no comments. The import changes
no risk-level edit, so these stay as stored too.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, Final

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.policy.document import (
    POLICY_VERSION,
    PolicyFile,
    canonical_sha256,
    document_of,
)
from meho_backplane.policy.limits import LIMIT_KEYS, agent_limit
from meho_backplane.policy.risk_levels import exact_texts
from meho_backplane.policy.service import (
    POLICY_CHANGED,
    PolicyPlan,
    _dump,
    _not_readable,
    _stored_document,
    build_plan,
)

__all__ = [
    "INSTALL_POLICY_NOT_READABLE",
    "InstallPolicyNotReadableError",
    "document_with_limits",
    "plan_limits",
    "readable_install_document",
]

INSTALL_POLICY_NOT_READABLE: Final[str] = (
    "MEHO cannot read the whole stored policy of the install, so the limits cannot change "
    "here: MEHO would lose the parts it cannot read. Nothing changed. Import a readable "
    "policy file for the install first (`meho policy import FILE --scope install`)."
)


class InstallPolicyNotReadableError(ValueError):
    """The install's stored policy cannot be read in full; the text holds no stored value."""

    def __init__(self) -> None:
        super().__init__(INSTALL_POLICY_NOT_READABLE)


def readable_install_document(stored: Any) -> dict[str, Any]:
    """*stored* when MEHO reads every part of it, else :class:`InstallPolicyNotReadableError`."""
    if not isinstance(stored, dict) or not stored:
        raise InstallPolicyNotReadableError
    try:
        model = PolicyFile.model_validate({"policy": POLICY_VERSION, **stored})
    except ValidationError:
        raise InstallPolicyNotReadableError from None
    if _not_readable("install", stored) or not _same_meaning(document_of(model), stored):
        raise InstallPolicyNotReadableError
    return stored


def _same_meaning(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return canonical_sha256(left) == canonical_sha256(right)


def document_with_limits(document: dict[str, Any], levels: Mapping[str, str]) -> dict[str, Any]:
    """A copy of *document* with the outer limit of each kind of agent in *levels*.

    A limit that already has the level stays as written, so the same levels
    are "No change.". A changed one takes the key of today in place of an
    old key.
    """
    limits = dict(document.get("limits") or {})
    for caller, level in levels.items():
        if agent_limit(document, caller) == level:
            continue
        for key in LIMIT_KEYS[caller]:
            limits.pop(key, None)
        limits[caller] = level
    return {**document, "limits": limits} if limits else dict(document)


async def plan_limits(
    session: AsyncSession, tenant_id: uuid.UUID, levels: Mapping[str, str]
) -> tuple[bytes, PolicyPlan]:
    """The install's policy file with the limits *levels*, and the plan of its import.

    *tenant_id* is the tenant of the person who asks, as ``policy.apply``
    plans with it too. It does not narrow the change: the scope is the install.

    Raises :class:`InstallPolicyNotReadableError` when the stored policy
    cannot be read in full, or when the file would not read back as the same
    policy. A plan made against another stored policy than the file is a
    mistake (:data:`~meho_backplane.policy.service.POLICY_CHANGED`).
    """
    stored = readable_install_document(await _stored_document(session, "install", None))
    document = document_with_limits(stored, levels)
    content = _dump(exact_texts({"policy": POLICY_VERSION, **document})).encode("utf-8")
    plan = await build_plan(session, scope="install", tenant_id=tenant_id, content=content)
    if plan.document is not None and not _same_meaning(plan.document, document):
        raise InstallPolicyNotReadableError
    if plan.based_on != canonical_sha256(stored):
        plan.mistakes = [POLICY_CHANGED]
    return content, plan
