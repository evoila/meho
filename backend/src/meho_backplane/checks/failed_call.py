# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The state a check stores when its call fails.

A failed call: the target refused the sign-in, the connector answered with
an error, the call ran out of time, or the call raised an error. MEHO
stores such a result as ``unknown``, unless the check's
``failed_call_state`` setting names ``degraded`` or ``critical``. Then the
chosen state is stored instead. The result details keep the reason as
before. The setting applies only when the call reached the connector
(:mod:`meho_backplane.operations.connector_ran`). Every end before the
connector runs is MEHO's own decision (its rate limit, a policy denial, a
wait for approval, parameters that do not fit the operation, an unknown
operation or target) and stays ``unknown``.

Only the state changes. The severity of the check still limits what the
state adds to a Dashboard (:mod:`meho_backplane.checks.rollup`), and the
re-check window, the hold time, mails and the investigator read the stored
state as they always did. The count of refused sign-ins reads the reason,
not the state, so it does not change either.
"""

from __future__ import annotations

from meho_backplane.checks.assertions import AssertionOutcome
from meho_backplane.db.models import SensorFailedCallState

__all__ = ["apply_failed_call_state"]


def apply_failed_call_state(outcome: AssertionOutcome, failed_call_state: str) -> AssertionOutcome:
    """Return *outcome* (a failed call's ``unknown``) with the chosen state.

    The caller passes only the outcome of a failed call. With the setting
    ``unknown``, or an outcome that is not ``unknown``, *outcome* comes back
    as it is.
    """
    if failed_call_state == SensorFailedCallState.UNKNOWN.value or outcome.state != "unknown":
        return outcome
    return outcome.model_copy(update={"state": SensorFailedCallState(failed_call_state).value})
