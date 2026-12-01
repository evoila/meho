# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""MEHO's own named actions: changes MEHO makes that are not registered operations.

An entry of ``approvals.operations`` in a policy file
(:mod:`meho_backplane.policy.approvals_part`) names a registered op id or
one of these names. The list is closed: any other name is refused.

The four knowledge writes use the ids of their audit rows
(``_KB_OP_IDS`` in :mod:`meho_backplane.api.v1.kb`).
"""

from __future__ import annotations

from typing import Final

__all__ = ["NAMED_ACTIONS"]

#: Every named action, in the order the docs list them.
NAMED_ACTIONS: Final[tuple[str, ...]] = ("kb.create", "kb.delete", "kb.ingest", "kb.import")
