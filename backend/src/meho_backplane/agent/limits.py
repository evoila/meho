# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The fixed limits of MEHO's own agent runs.

An install cannot change these values. Read them through the module
(``limits.INVOKE_MAX_DEPTH``), so that a test can set one in one place.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "APPROVAL_WAIT_TIMEOUT_SECONDS",
    "BUDGET_DEGRADE_THRESHOLD",
    "INVOKE_MAX_DEPTH",
    "MAX_OUTPUT_TOKENS",
    "RUN_LEASE_SECONDS",
    "SYNC_TIMEOUT_SECONDS",
]

#: How long an agent run waits for the decision on an operation that needs
#: an approval. 30 minutes gives a person time to look, and a forgotten
#: request does not hold the run for ever.
APPROVAL_WAIT_TIMEOUT_SECONDS: Final[float] = 1800.0

#: The share of a budget window's limit at which a run gets the next cheaper
#: tier (INVESTIGATE, then SUMMARIZE, then TRIAGE). At the full limit the run
#: is refused.
BUDGET_DEGRADE_THRESHOLD: Final[float] = 0.8

#: How deep one agent may start another agent. A call below this level is
#: refused before the child run starts, so it costs nothing. The shared turn
#: count of a run is a separate limit: a chain ends at the first one it hits.
INVOKE_MAX_DEPTH: Final[int] = 4

#: Most output tokens an agent asks an Anthropic model for in one answer
#: (``max_tokens``). The builders always send it: without it, pydantic-ai asks
#: for the model's maximum and sends the request as a stream. The other
#: backends keep their model's own default.
MAX_OUTPUT_TOKENS: Final[int] = 4096

#: How long a worker holds an agent run without renewing its claim (the
#: lease). It renews at half this time. After it, the run counts as stuck and
#: :mod:`meho_backplane.agent.reaper` takes it back.
RUN_LEASE_SECONDS: Final[int] = 60

#: How long a call waits for a short agent run. A run that takes longer goes
#: on in the background, and the caller gets its handle.
SYNC_TIMEOUT_SECONDS: Final[float] = 30.0
