# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``winsrv.system.license``.

The answers have the shape that the script prints in PowerShell 7. The rule under test: an answer
that is not clear is an error, never "not activated".
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import jsonschema
import pytest

from meho_backplane.connectors._shared.pwsh import PwshRunError
from meho_backplane.connectors.winsrv import WinsrvConnector
from meho_backplane.connectors.winsrv.ops_license import LICENSE_OPS, LICENSE_SCRIPT

_TARGET = SimpleNamespace(name="winsrv-license-test", host="win.test.invalid", port=22)
_NOW = "2026-11-08T10:00:00.1234567Z"
_EVAL = {
    "Name": "Windows(R), ServerStandardEval edition",
    "Description": "Windows(R) Operating System, TIMEBASED_EVAL channel",
    "Channel": "Retail:TB:Eval",
    "LicenseStatus": 1,
    "MinutesLeft": 144000,
    "EvaluationEndDate": "2027-05-07T08:00:00.0000000Z",
}
_RETAIL = {
    "Name": "Windows(R), ServerStandard edition",
    "Description": "Windows(R) Operating System, RETAIL channel",
    "Channel": "Retail",
    "LicenseStatus": 1,
    "MinutesLeft": 0,
    "EvaluationEndDate": "1601-01-01T00:00:00.0000000Z",
}


def _answer(*products: Any, now: Any = _NOW) -> dict[str, Any]:
    return {"Now": now, "Products": list(products)}


async def _read(payload: Any, *, exit_status: int = 0) -> dict[str, Any]:
    connector = WinsrvConnector()
    process = SimpleNamespace(stdout=json.dumps(payload), stderr="", exit_status=exit_status)
    with patch.object(connector, "_run_command", AsyncMock(return_value=process)):
        result: dict[str, Any] = await connector.winsrv_license(_TARGET, {})
    jsonschema.validate(result, LICENSE_OPS[0].response_schema)
    return result


async def test_an_activated_host_has_no_end_date() -> None:
    assert await _read(_answer(_RETAIL)) == {
        "product": "Windows(R), ServerStandard edition",
        "channel": "Retail",
        "evaluation": False,
        "status": "Licensed",
        "activated": True,
        "minutes_left": None,
        "days_left": None,
        "ends_at": None,
        "evaluation_end_date": None,
        "read_at": "2026-11-08T10:00:00+00:00",
    }


async def test_a_running_evaluation_says_when_it_ends() -> None:
    result = await _read(_answer(_EVAL))
    assert (result["evaluation"], result["activated"], result["days_left"]) == (True, True, 100)
    assert result["ends_at"] == "2027-02-16T10:00:00+00:00"
    assert result["evaluation_end_date"] == "2027-05-07T08:00:00+00:00"


async def test_an_evaluation_that_nobody_activated_shows_the_grace_time() -> None:
    result = await _read(_answer({**_EVAL, "LicenseStatus": 2, "MinutesLeft": 14000}))
    assert (result["status"], result["activated"], result["days_left"]) == ("OOBGrace", False, 9)


async def test_an_expired_evaluation_is_not_activated_and_has_no_time_left() -> None:
    result = await _read(_answer({**_EVAL, "LicenseStatus": 5, "MinutesLeft": 0}))
    assert (result["status"], result["activated"]) == ("Notification", False)
    assert (result["minutes_left"], result["days_left"], result["ends_at"]) == (None, None, None)


async def test_less_than_one_day_is_zero_days_and_not_unlimited() -> None:
    result = await _read(_answer({**_EVAL, "MinutesLeft": 30}))
    assert (result["minutes_left"], result["days_left"]) == (30, 0)
    assert result["ends_at"] == "2026-11-08T10:30:00+00:00"


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (_answer(), "0 Windows products"),
        (_answer(_EVAL, _RETAIL), "2 Windows products"),
        (_answer("text"), "list of products"),
        ({"Now": _NOW}, "list of products"),
        (None, "list of products"),
        ([], "list of products"),
        (_answer({**_EVAL, "LicenseStatus": None}), "licence status"),
        (_answer({**_EVAL, "LicenseStatus": True}), "licence status"),
        (_answer({**_EVAL, "LicenseStatus": 7}), "unknown licence status 7"),
        (_answer({**_EVAL, "MinutesLeft": None}), "time left"),
        (_answer({**_EVAL, "MinutesLeft": -1}), "time left"),
        (_answer({**_EVAL, "EvaluationEndDate": "soon"}), "evaluation end date"),
        (_answer(_EVAL, now=None), "clock time"),
        (_answer(_EVAL, now="2026-11-08T10:00:00"), "clock time"),
    ],
)
async def test_an_answer_that_is_not_clear_is_an_error(payload: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        await _read(payload)


async def test_a_failed_script_is_an_error() -> None:
    with pytest.raises(PwshRunError):
        await _read(_answer(_RETAIL), exit_status=1)


async def test_no_part_of_the_product_key_is_read_or_returned() -> None:
    selected = LICENSE_SCRIPT.split("ForEach-Object", 1)[1]
    assert "ProductKeyID" not in LICENSE_SCRIPT
    assert "PartialProductKey" not in selected
    result = await _read(_answer({**_RETAIL, "PartialProductKey": "MADE1", "ProductKeyID": "x-2"}))
    assert "MADE1" not in json.dumps(result)
    assert "x-2" not in json.dumps(result)


async def test_the_script_is_sent_as_it_is() -> None:
    connector = WinsrvConnector()
    process = SimpleNamespace(stdout=json.dumps(_answer(_RETAIL)), stderr="", exit_status=0)
    with patch.object(connector, "_run_command", AsyncMock(return_value=process)) as run:
        await connector.winsrv_license(_TARGET, {})
    assert run.await_args is not None
    sent = base64.b64decode(run.await_args.args[1].rsplit(" ", 1)[1]).decode("utf-16-le")
    assert sent.endswith(LICENSE_SCRIPT)
