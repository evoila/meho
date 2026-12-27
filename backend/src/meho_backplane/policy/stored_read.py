# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tell whether MEHO reads every part of a stored policy.

Most readers of a stored policy use a default for a part they cannot read.
A plan or a form must not do that: it would show the default as the rule of
now. :func:`reads_back` is the one check for both.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from meho_backplane.policy.agent_rules import rules_are_readable
from meho_backplane.policy.approvals_part import not_readable_in
from meho_backplane.policy.classification import Scope
from meho_backplane.policy.document import (
    POLICY_VERSION,
    PolicyFile,
    canonical_sha256,
    document_of,
)

__all__ = ["approvals_not_readable", "reads_back", "same_meaning"]


def reads_back(scope: Scope, stored: Any) -> bool:
    """True when MEHO reads every part of the *stored* policy of *scope*.

    The model of the file keeps a wrong agent rule as written, so the rules
    are checked on their own. The install's policy never holds ``agents``.
    """
    if not isinstance(stored, dict):
        return False
    if scope == "install" and (not stored or "agents" in stored):
        return False
    try:
        model = PolicyFile.model_validate({"policy": POLICY_VERSION, **stored})
    except ValidationError:
        return False
    return (
        rules_are_readable(stored)
        and not approvals_not_readable(scope, stored)
        and same_meaning(document_of(model), stored)
    )


def approvals_not_readable(scope: Scope, stored: Any) -> bool:
    """True when the stored approvals part of *scope* cannot be read."""
    pair = (stored, None) if scope == "install" else (None, stored)
    return bool(not_readable_in(*pair))


def same_meaning(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """True when both policies have the same canonical form."""
    return canonical_sha256(left) == canonical_sha256(right)
