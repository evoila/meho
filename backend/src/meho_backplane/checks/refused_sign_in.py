# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The state a check stores when the target refused the sign-in.

A refused sign-in is a result whose ``error_code`` is
``connector_auth_failed`` (:data:`~meho_backplane.checks.auth_park.AUTH_FAILED_ERROR_CODE`):
the connector signed in to the target, and the target said no. MEHO stores
such a result as ``unknown``, unless the check's ``refused_sign_in_state``
setting names ``degraded`` or ``critical``. Then the chosen state is stored
instead. The result details keep the reason as before.

Only this one case uses the setting. A connector error, a timeout, a raised
error and every refusal by MEHO itself stay ``unknown``.

Only the state changes. The severity of the check still limits what the
state adds to a Dashboard (:mod:`meho_backplane.checks.rollup`), and the
re-check window, the hold time, mails and the investigator read the stored
state as they always did. The count of refused sign-ins reads the reason,
not the state, so it does not change either.
"""

from __future__ import annotations

from meho_backplane.checks.assertions import AssertionOutcome
from meho_backplane.db.models import SensorRefusedSignInState

__all__ = ["apply_refused_sign_in_state"]


def apply_refused_sign_in_state(
    outcome: AssertionOutcome, refused_sign_in_state: str
) -> AssertionOutcome:
    """Return *outcome* (a refused sign-in's ``unknown``) with the chosen state.

    The caller passes only the outcome of a refused sign-in. With the
    setting ``unknown``, or an outcome that is not ``unknown``, *outcome*
    comes back as it is.
    """
    if (
        refused_sign_in_state == SensorRefusedSignInState.UNKNOWN.value
        or outcome.state != "unknown"
    ):
        return outcome
    return outcome.model_copy(
        update={"state": SensorRefusedSignInState(refused_sign_in_state).value}
    )
