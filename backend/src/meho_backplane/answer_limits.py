# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""How much of a large answer a caller gets: the fixed size and time limits.

An install cannot change these values, so an agent sees the same part of a
large answer on every install. Read them through the module
(``answer_limits.QUERY_ROWS``), so that a test can set one in one place.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "COMPLETE_ANSWER_WIRE_BYTES",
    "COMPLETE_ANSWER_WIRE_FLOOR_BYTES",
    "QUERY_BYTES",
    "QUERY_ROWS",
    "QUERY_SECONDS",
    "QUERY_WIRE_BYTES",
    "SAMPLE_BYTES",
    "STORED_ROWS",
]

#: Most JSON bytes of the sample rows in a reduced answer. The reducer drops
#: rows until the sample fits. The full set stays behind ``result_query``.
SAMPLE_BYTES: Final[int] = 4096

#: Most rows stored behind a link to a stored result. The link keeps the
#: stored count and the true total, so a reader can tell that rows are missing.
STORED_ROWS: Final[int] = 10_000

#: Most bytes of one complete answer (``call_operation`` and the MCP reads
#: that share its limit), measured as MCP sends it: the text block and the
#: ``structuredContent`` copy. A finished call over it stays ``ok`` and says
#: in ``delivery`` what was left out.
COMPLETE_ANSWER_WIRE_BYTES: Final[int] = 262_144

#: The least :data:`COMPLETE_ANSWER_WIRE_BYTES` may ever be. The receipt of a
#: finished call (``status``, ``op_id``, ``audit_id``, ``delivery`` and the
#: next step) must always fit. 2 KiB holds it for an ASCII ``op_id`` of 256
#: characters. ``refuse_undeliverable_receipt`` in
#: ``operations/delivery_budget.py`` refuses a call with a longer receipt
#: before it runs.
COMPLETE_ANSWER_WIRE_FLOOR_BYTES: Final[int] = 2048

#: Most rows one ``result_query`` query returns. ``truncated`` says when the
#: result had more.
QUERY_ROWS: Final[int] = 500

#: Most JSON bytes in the ``rows`` of one ``result_query`` answer, checked
#: after the row limit and before the answer is encoded. Over it, the read
#: fails with ``output_too_large``.
QUERY_BYTES: Final[int] = 262_144

#: Most bytes of a whole ``result_query`` answer as MCP sends it, and of one
#: selected memory read. Higher than :data:`QUERY_BYTES`, because it counts
#: the whole encoded answer.
QUERY_WIRE_BYTES: Final[int] = 2_097_152

#: How long one ``result_query`` read may take, from the store to the
#: finished answer.
QUERY_SECONDS: Final[int] = 10
