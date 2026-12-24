# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Call hints on each ``search_operations`` hit (#4331).

Each ranked hit carries two small facts:

* ``required_params`` -- the names in the top-level ``required`` list of
  the operation's stored ``parameter_schema``, in that order. Names only,
  no schemas: the full schema stays in exact-op mode.
* ``target_required`` -- whether a call needs a ``target``. It uses the
  dispatcher's own rule
  (:func:`~meho_backplane.operations._dispatch.find_operation.descriptor_requires_target`),
  so a hit never says "no target" for an operation that then asks for one.
"""

from __future__ import annotations

from typing import Any, Final

__all__ = [
    "CALL_HINT_FIELDS",
    "required_param_names",
]

#: The two call-hint fields on each ranked hit.
CALL_HINT_FIELDS: Final[frozenset[str]] = frozenset({"required_params", "target_required"})


def required_param_names(parameter_schema: Any) -> list[str]:
    """Return the top-level ``required`` names of *parameter_schema*, in order.

    The dispatcher checks ``params`` against this same stored schema, so
    these are the names a call must carry. A schema that is not an object,
    or has no ``required`` list, gives ``[]``. Entries that are not strings
    are skipped, and a name listed twice appears once.
    """
    if not isinstance(parameter_schema, dict):
        return []
    required = parameter_schema.get("required")
    if not isinstance(required, list):
        return []
    return list(dict.fromkeys(name for name in required if isinstance(name, str)))
