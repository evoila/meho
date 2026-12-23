# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The phases of :func:`meho_backplane.operations.dispatcher.dispatch`, and their helpers.

The dispatcher runs the phases in this order:

1. :mod:`.find_operation` finds the operation, its target and its catalog;
   :mod:`.call_checks` then checks the params, the audit row and the limits.
2. :mod:`.policy_step` decides if the call runs.
3. :mod:`.park_call` saves a call that waits for a person, with the card of
   :mod:`.approval_card`.
4. :mod:`.connector_step` picks the connector and looks at the target again.
5. :mod:`.run_operation` runs the operation. It uses :mod:`.run_handler`,
   :mod:`.http_errors`, :mod:`.session_retry`, :mod:`.redact_answer` and
   :mod:`.reduce_answer`.

:mod:`.audit_rows` writes the row of a call that is refused or fails, for every
phase. A module here never imports the dispatcher when it is loaded, only
inside a function.
"""
