# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Pause a Sensor whose target keeps refusing the login.

When the credential of a target is no longer valid, every evaluation starts
a new login that fails. So the runner counts the evaluations in a row that
ended with a refused login (``connector_auth_failed``). At the limit
(:data:`AUTH_FAILURE_LIMIT`) it pauses the Sensor with
``status_reason='auth_failed:ConnectorAuthError'`` and stops calling the
target.

Only an evaluation whose call to the target succeeded sets the count back
to 0. Another failure (a timeout, an error of the target) leaves it as it
is: it says nothing about the login. An operator resumes the Sensor
with ``meho sensor resume`` once the credential is fixed. A resume sets the
count back to 0 as well.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import Sensor, SensorStatus

__all__ = [
    "AUTH_FAILED_ERROR_CODE",
    "AUTH_FAILURE_LIMIT",
    "AUTH_PARK_REASON",
    "RESUMED_AFTER_REFUSED_SIGN_IN_KEY",
    "count_auth_outcome",
]

#: How many refused logins in a row pause a Sensor. Fixed, so a login that is
#: no longer valid is not tried on every tick.
AUTH_FAILURE_LIMIT: Final[int] = 3

#: The error code the dispatcher gives to a refused login.
AUTH_FAILED_ERROR_CODE = "connector_auth_failed"

#: ``status_reason`` of a Sensor the runner paused after refused logins.
AUTH_PARK_REASON = "auth_failed:ConnectorAuthError"

#: Evidence marker kept while a Sensor resumed from :data:`AUTH_PARK_REASON`
#: has not yet recorded a good read, so a ``for:`` hold does not turn a
#: ``no_answer_state='critical'`` Dashboard green before a real recovery.
RESUMED_AFTER_REFUSED_SIGN_IN_KEY = "resumed_after_refused_sign_in"


async def count_auth_outcome(
    session: AsyncSession,
    sensor_id: uuid.UUID,
    *,
    auth_failed: bool,
    dispatch_ok: bool,
) -> bool:
    """Count one evaluation result. Return ``True`` when this one paused the Sensor.

    *auth_failed* adds one to the count. *dispatch_ok* (the call to the
    target succeeded) sets it back to 0. Any other result leaves it alone.

    Runs in the caller's open transaction, so the count and the result
    commit together. A Sensor that is gone, or is not active, is left alone.
    """
    row = await session.get(Sensor, sensor_id)
    if row is None or row.status != SensorStatus.ACTIVE.value:
        return False
    if not auth_failed:
        if dispatch_ok and row.auth_failure_count:
            row.auth_failure_count = 0
        return False
    row.auth_failure_count += 1
    if row.auth_failure_count < AUTH_FAILURE_LIMIT:
        return False
    row.status = SensorStatus.PAUSED.value
    row.status_reason = AUTH_PARK_REASON
    return True
