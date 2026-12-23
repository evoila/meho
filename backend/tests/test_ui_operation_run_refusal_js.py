# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Run dialog shows the sentence of a refused Reader (``operation-run-lock.js``).

A 403 is JSON, which htmx does not swap, so without the script the dialog
stays as it was. The real answer of ``POST /ui/operations/call`` goes to
the real script, with the fake DOM of ``test_ui_operation_run_lock_js.py``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from meho_backplane.operations.role_floors import READER_CHANGE_SENTENCE
from tests.test_reader_change_refused_console import (
    _CAUTION_WRITE,
    _bff_env,  # noqa: F401 -- autouse fixture
    _call_form,
    _csrf_headers,
    _patch_call_operation,
    _seed_stand_ins,
    _wait_for_the_answer,  # noqa: F401 -- autouse fixture
    reader,  # noqa: F401 -- fixture used by name
)
from tests.test_ui_operation_run_lock_js import _drive, requires_node


def _shown(sentence: str) -> dict[str, Any]:
    return {
        "isError": False,
        "swapped": False,
        "shown": [
            {
                "tag": "div",
                "attributes": {"role": "alert", "data-run-refused": ""},
                "className": "alert alert-error text-sm",
                "textContent": sentence,
            }
        ],
    }


@requires_node
@pytest.mark.usefixtures("_wait_for_the_answer")
def test_a_refused_reader_reads_the_sentence_in_the_dialog(
    monkeypatch: pytest.MonkeyPatch,
    reader: tuple[TestClient, str],  # noqa: F811 -- the fixture
) -> None:
    """The real 403 of ``POST /ui/operations/call`` for a Reader shows as plain text."""
    client, csrf = reader
    received = _patch_call_operation(monkeypatch, {"status": "ok", "result": {}, "extras": {}})
    _seed_stand_ins()
    refused = client.post(
        "/ui/operations/call", headers=_csrf_headers(csrf), data=_call_form(_CAUTION_WRITE)
    )
    assert refused.status_code == 403, refused.text
    assert received == []

    markup = "<img src=x onerror=alert(1)>"
    answers = [
        refused.text,
        '{"detail": "operator_required"}',
        json.dumps({"detail": "insufficient_role", "message": markup}),
        # No sentence for these: htmx and the other scripts handle them.
        '{"detail": "csrf_token_invalid"}',
        '{"detail": "insufficient_role", "message": ""}',
        '{"detail": "insufficient_role", "message": {"a": 1}}',
        "null",
        "[]",
        "",
        "<p>Forbidden</p>",
    ]
    steps = _drive({"running": "", "formError": "", "finished": "", "refusals": answers})

    assert steps["refusals"][:3] == [
        _shown(READER_CHANGE_SENTENCE),
        _shown(
            "You have the Reader role. A Reader cannot run operations here. "
            "Ask an admin for a role that may run this operation."
        ),
        _shown(markup),
    ]
    untouched = {"isError": True, "swapped": False, "shown": []}
    assert steps["refusals"][3:] == [untouched] * 7
