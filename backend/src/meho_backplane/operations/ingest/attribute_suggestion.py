# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A suggestion of the nine attributes of an imported operation.

:func:`suggest_attributes` is pure. It reads the HTTP verb, the path, the
import's delete decision and the marks of the floors (the credential class
and the caller-address mark, which come from the connector's code and its
spec corrections). MEHO calls it only to show a
suggestion to a person, and when a person confirms a group "as suggested".
The suggestion is never stored on its own and never decides anything.
"""

from __future__ import annotations

from dataclasses import dataclass

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.delete_names import destructive_action_name_in_path
from meho_backplane.operations.attribute_rules import Credential, OperationFacts, facts_of

__all__ = ["FloorMarks", "floor_marks_of", "suggest_attributes"]

_READ_VERBS = frozenset({"GET", "HEAD"})


@dataclass(frozen=True)
class FloorMarks:
    """The two attributes the floors of an imported operation set."""

    credential: Credential | None
    caller_address: bool


def floor_marks_of(descriptor: EndpointDescriptor) -> FloorMarks:
    """Return the credential class and the caller-address mark stored on *descriptor*."""
    facts = facts_of(descriptor)
    return FloorMarks(credential=facts.credential, caller_address=bool(facts.caller_address))


def suggest_attributes(
    method: str, floors: FloorMarks, *, path: str, import_deletes: bool = False
) -> OperationFacts:
    """Suggest the nine attributes of an operation from its HTTP *method*, *path* and *floors*.

    ``GET`` and ``HEAD`` give ``read``. ``DELETE`` gives ``change`` that
    deletes and cannot be undone. Every other verb gives ``change``. The
    import's own delete decision (*import_deletes*, stored on the row; it
    also reads the ``operationId``) and a path whose name says that it
    deletes (the import's rule in
    :func:`~meho_backplane.delete_names.destructive_action_name_in_path`, for
    example ``POST /VirtualMachine/{moId}/Destroy_Task``) also give
    "deletes". An operation that deletes always gives ``change``, also for
    ``GET``: ``read`` means that a call changes nothing. Every other
    yes-or-no attribute is ``False``.
    """
    verb = method.upper()
    is_delete = verb == "DELETE"
    deletes = is_delete or import_deletes or destructive_action_name_in_path(path) is not None
    return OperationFacts(
        effect="read" if verb in _READ_VERBS and not deletes else "change",
        credential=floors.credential,
        changes_rights=False,
        caller_address=floors.caller_address,
        cannot_be_undone=is_delete,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        deletes=deletes,
    )
