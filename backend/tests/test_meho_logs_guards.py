"""Guards for the shared ``meho_logs`` helper of the "not in the logs" tests.

A "not in the logs" check must read what MEHO would really write. Two ways
it can miss a value are pinned here:

* the call runs inside structlog's ``capture_logs()``, which turns off every
  processor, so a value bound in the request's log context reaches no line;
* the test calls ``caplog.clear()``, which empties ``caplog.text``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
import structlog
from structlog.testing import capture_logs

from tests.conftest import MehoLogs, keep_log_events

_MARKER = "made-up-marker-7f3a91"


@pytest.fixture
def _marker_in_request_context() -> Iterator[None]:
    structlog.contextvars.bind_contextvars(request_note=_MARKER)
    yield
    structlog.contextvars.unbind_contextvars("request_note")


@pytest.mark.usefixtures("_marker_in_request_context")
def test_a_value_in_the_request_context_reaches_the_helper(meho_logs: MehoLogs) -> None:
    """Logged the way the redirect harness runs a call: the helper sees the context value."""
    with keep_log_events() as events:
        structlog.get_logger("meho_backplane.guard").info("guard_event")

    assert [e["event"] for e in events] == ["guard_event"]
    assert _MARKER in meho_logs.text()


@pytest.mark.usefixtures("_marker_in_request_context")
def test_capture_logs_alone_hides_a_value_in_the_request_context(
    meho_logs: MehoLogs,
) -> None:
    """Why the harness does not rest on ``capture_logs()``: the value is in no event and no line."""
    with capture_logs() as events:
        structlog.get_logger("meho_backplane.guard").info("guard_event")

    assert [e["event"] for e in events] == ["guard_event"]
    assert _MARKER not in repr(events)
    assert _MARKER not in meho_logs.text()


def test_a_standard_log_line_survives_caplog_clear(
    meho_logs: MehoLogs, caplog: pytest.LogCaptureFixture
) -> None:
    """The helper keeps its own copy of the standard ``logging`` lines."""
    caplog.set_level(logging.INFO)
    logging.getLogger("meho_backplane.guard").warning("line with %s", _MARKER)
    caplog.clear()

    assert _MARKER not in caplog.text
    assert _MARKER in meho_logs.text()
