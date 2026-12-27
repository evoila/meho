# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Plan a change of one part of a stored policy, with every other part kept.

The forms of the policy page send values, not a file. Each one reads the
stored policy, changes one part, and plans the import of the whole policy
(:func:`plan_document`). The import replaces the whole policy, so a stored
policy that MEHO cannot read in full must never count as empty:
:func:`reads_back` is true only when the model of the file gives back the
same meaning, with no part lost. Nothing is written here.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.policy.classification import Scope
from meho_backplane.policy.document import (
    POLICY_VERSION,
    PolicyFile,
    canonical_sha256,
    document_of,
)
from meho_backplane.policy.risk_levels import exact_texts
from meho_backplane.policy.service import (
    POLICY_CHANGED,
    PolicyPlan,
    _dump,
    _not_readable,
    build_plan,
)

__all__ = ["plan_document", "reads_back"]


def reads_back(scope: Scope, stored: Any) -> bool:
    """True when MEHO reads every part of the *stored* policy of *scope*."""
    if not isinstance(stored, dict):
        return False
    try:
        model = PolicyFile.model_validate({"policy": POLICY_VERSION, **stored})
    except ValidationError:
        return False
    return not _not_readable(scope, stored) and _same_meaning(document_of(model), stored)


def _same_meaning(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return canonical_sha256(left) == canonical_sha256(right)


async def plan_document(
    session: AsyncSession,
    *,
    scope: Scope,
    tenant_id: uuid.UUID,
    stored: dict[str, Any],
    document: dict[str, Any],
    not_readable: ValueError,
) -> tuple[bytes, PolicyPlan]:
    """*document*, a changed copy of *stored*, as a policy file, and the plan of its import.

    Raises *not_readable* when the file would not read back as *document*. A
    plan made against another stored policy than *stored* is a mistake
    (:data:`~meho_backplane.policy.service.POLICY_CHANGED`).

    The file holds no ``risk_levels`` part and no comments. The import
    changes no risk-level edit, so these stay as stored too.
    """
    content = _dump(exact_texts({"policy": POLICY_VERSION, **document})).encode("utf-8")
    plan = await build_plan(session, scope=scope, tenant_id=tenant_id, content=content)
    if plan.document is not None and not _same_meaning(plan.document, document):
        raise not_readable
    if plan.based_on != canonical_sha256(stored):
        plan.mistakes = [POLICY_CHANGED]
    return content, plan
