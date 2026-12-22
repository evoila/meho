# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The connectors of MEHO itself.

An operation of one of these connectors works on MEHO: its policy, its
secret store, its tool logins, its targets, its topology, its spaces, its
audit log, its inventory, its add-ons. It counts as high risk in every call, with or
without a target (:func:`~meho_backplane.policy.level.level_in_force`).

The list is closed. A new connector of MEHO itself is added here by hand.
``tests/test_policy_meho_itself.py`` fails when a built-in connector whose
handlers live in MEHO's own connector packages is missing here.
"""

from __future__ import annotations

from typing import Final

__all__ = ["MEHO_OWN_CONNECTORS"]

#: The wire connector ids (``<impl_id>-<version>``) of MEHO's own connectors.
MEHO_OWN_CONNECTORS: Final[frozenset[str]] = frozenset(
    {
        "addon-registry-1.x",
        "audit-integrity-1.x",
        "inventory-1.x",
        "policy-registry-1.x",
        "secret-broker-1.x",
        "spaces-records-1.x",
        "targets-registry-1.x",
        "tools-admin-1.x",
        "topology-graph-1.x",
    }
)
