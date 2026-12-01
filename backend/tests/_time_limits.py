# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Time limits in tests that a busy CI runner must not fail (#6270, #7220).

There are two tools here.

A test that compares real elapsed time with a fixed limit carries the
``slow_runner_tolerant`` marker and checks the limit with
:func:`check_time_limit`. The required CI jobs set
``MEHO_SKIP_TIME_LIMITS=1``: the test still runs and its other checks
still fail the job, but the time limit does not. The non-required
"Python timing tests" CI job runs the marked tests without it, so a
slowdown shows there without blocking a merge.

:func:`wallclock_limit` is for a test that checks its time limit in every
job. It gives the limit times the factor in ``MEHO_TIME_LIMIT_FACTOR``
(1 when the variable is not set). The pull request run and the merge queue
run set the factor to 3, so a busy runner does not turn a required check
red. The nightly run and a run started by hand set it to 1 and so check
the real limits. A test that waits for a condition with a timeout takes
the timeout from it too.
The nightly coverage job sets the factor to 3 at every run: coverage makes
the code slower, and the unit shards of the same night check the real
limits without coverage. :func:`check_time_limit` takes the factor too, so
the coverage job does not fail a marked test on time either; the timing job
sets no factor and checks the real limit.

:func:`coverage_time_limit` is for a test whose limit must stay the real one
in every job that checks time. It gives the limit times the factor in
``MEHO_COVERAGE_TIME_FACTOR`` (1 when the variable is not set). Only the
coverage job sets that variable (to 3), so on a pull request, in the merge
queue and in the nightly unit shards the limit is the real one.
``test_time_limits.py`` fails on a new raw comparison of a measured time
with a number.

:func:`fastest_times` is for a test that times code that runs for well
under a second. A busy runner can pause such a test in the middle of one
run, and that one time is then far too long. The helper times the code up
to three times and keeps the fastest time, which is the time the code needs.
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Sequence


def check_time_limit(value: float, limit: float, message: str) -> None:
    """Fail when ``value`` is not below ``limit`` times the factor, unless time limits are off."""
    if os.environ.get("MEHO_SKIP_TIME_LIMITS") == "1":
        return
    assert value < wallclock_limit(limit), message


def wallclock_limit(seconds: float) -> float:
    """Return ``seconds`` times the factor in ``MEHO_TIME_LIMIT_FACTOR`` (default 1)."""
    return seconds * _factor("MEHO_TIME_LIMIT_FACTOR")


def coverage_time_limit(seconds: float) -> float:
    """Return ``seconds`` times the factor in ``MEHO_COVERAGE_TIME_FACTOR`` (default 1)."""
    return seconds * _factor("MEHO_COVERAGE_TIME_FACTOR")


def fastest_times(
    runs: Sequence[Callable[[], object]],
    good_enough: Callable[[list[float]], bool],
    tries: int = 3,
) -> list[float]:
    """Time each of ``runs`` and return the fastest time of each, over up to ``tries`` rounds.

    After each round ``good_enough`` gets the fastest times so far. The rounds
    stop as soon as it returns true, so quick code is timed only once. Slow code
    is timed ``tries`` times, and the test's own check then fails on the times.
    """
    fastest = [math.inf] * len(runs)
    for _ in range(tries):
        for index, run in enumerate(runs):
            started = time.perf_counter()
            run()
            fastest[index] = min(fastest[index], time.perf_counter() - started)
        if good_enough(fastest):
            break
    return fastest


def _factor(variable: str) -> float:
    raw = os.environ.get(variable, "").strip()
    factor = float(raw) if raw else 1.0
    if factor < 1:
        raise ValueError(f"{variable} must be 1 or more, got {raw!r}")
    return factor
