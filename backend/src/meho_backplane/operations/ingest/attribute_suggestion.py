# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A suggestion of the nine attributes of an imported operation.

:func:`suggest_attributes` is pure. It reads the HTTP verb, the import's own
decision that the operation deletes, and the marks of the floors (the
credential class and the caller-address mark, which come from the connector's
code and its spec corrections). :func:`suggestion_for` reads these from a
stored row. MEHO calls them only to show a
suggestion to a person, and when a person confirms a group "as suggested".
The suggestion is never stored on its own and never decides anything.
"""

from __future__ import annotations

from dataclasses import dataclass

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.delete_names import destructive_action_name_in_path
from meho_backplane.operations.attribute_rules import Credential, OperationFacts, facts_of

__all__ = ["FloorMarks", "floor_marks_of", "suggest_attributes", "suggestion_for"]

_READ_VERBS = frozenset({"GET", "HEAD"})


@dataclass(frozen=True)
class FloorMarks:
    """The two attributes the floors of an imported operation set.

    ``credential`` is ``None`` for no credential, as in :class:`DeclaredAttributes`.
    """

    credential: Credential | None
    caller_address: bool


def floor_marks_of(descriptor: EndpointDescriptor) -> FloorMarks:
    """Return the credential class and the caller-address mark stored on *descriptor*."""
    facts = facts_of(descriptor)
    credential = None if facts.credential == "none" else facts.credential
    return FloorMarks(credential=credential, caller_address=bool(facts.caller_address))


def suggest_attributes(
    method: str, floors: FloorMarks, *, path: str, deletes_at_import: bool | None
) -> OperationFacts:
    """Suggest the nine attributes of an operation.

    The verb ``DELETE`` gives "deletes". So does *deletes_at_import*, the
    import's own decision (a delete name in the ``operationId`` or the path).
    ``None`` means a row imported before MEHO stored that decision: then a
    delete name in *path* gives "deletes". An operation that deletes is a
    ``change`` that cannot be undone. Otherwise ``GET`` and ``HEAD`` give
    ``read`` and every other verb gives ``change``. Every other yes-or-no
    attribute is ``False``.
    """
    verb = method.upper()
    if deletes_at_import is None:
        deletes_at_import = destructive_action_name_in_path(path) is not None
    deletes = verb == "DELETE" or deletes_at_import
    return OperationFacts(
        effect="read" if verb in _READ_VERBS and not deletes else "change",
        credential=floors.credential or "none",
        changes_rights=False,
        caller_address=floors.caller_address,
        cannot_be_undone=deletes,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        deletes=deletes,
    )


def suggestion_for(row: EndpointDescriptor) -> OperationFacts:
    """Suggest the nine attributes of the stored imported operation *row*."""
    return suggest_attributes(
        row.method or "",
        floor_marks_of(row),
        path=row.path or "",
        deletes_at_import=row.deletes_at_import,
    )
