# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``scripts/compare_setup_files.py``: each difference is named, and nothing is guessed.

The whole way from one install to the other is in
``test_operations_ingest_setup_file.py``.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from scripts.compare_setup_files import main

_MADE_UP_SECRET = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def _operation(method: str, path: str) -> dict[str, Any]:
    return {
        "method": method,
        "path": path,
        "parameter_schema_sha256": "0" * 64,
        "group": "items",
        "is_enabled": True,
        "custom_description": "Lists the items.",
        "llm_instructions": {"when_to_call": "To find an item."},
        "category": None,
        "labels": {},
        "risk_level": None,
        "always_needs_approval": False,
        "deletes_at_import": False,
        "attributes": {
            "effect": "read",
            "credential": None,
            "changes_rights": False,
            "caller_address": False,
            "cannot_be_undone": False,
            "runs_caller_code": False,
            "turns_off_safeguard": False,
            "interrupts_service": False,
            "deletes": False,
        },
    }


def _file() -> dict[str, Any]:
    return {
        "format": "meho-connector-setup",
        "format_version": 1,
        "connector": {
            "connector_id": "example-rest-1.0",
            "product": "example",
            "version": "1.0",
            "auth_scheme": "basic",
        },
        "api_files": [{"sha256": "a" * 64}, {"sha256": "b" * 64}],
        "groups": [
            {
                "key": "items",
                "name": "Items",
                "when_to_use": "Use for the items.",
                "category": "inventory",
                "labels": {"team": "storage", "area": "one"},
                "confirmed": {"at": "2026-11-29T10:00:00+00:00", "by": "person"},
            }
        ],
        "operations": [_operation("GET", "/items"), _operation("GET", "/items/{id}")],
        "notes": [],
        "left_out": [],
    }


Compare = Callable[[Any, Any], tuple[int, list[str], str]]


@pytest.fixture
def compare(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> Compare:
    """Run the script on two files: the exit code, the lines of stdout, and stderr."""

    def run(first: Any, second: Any) -> tuple[int, list[str], str]:
        paths = []
        for name, content in (("first.json", first), ("second.json", second)):
            path = tmp_path / name
            data = content if isinstance(content, bytes) else json.dumps(content).encode()
            path.write_bytes(data)
            paths.append(str(path))
        try:
            code = main(paths)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
        out, err = capfd.readouterr()
        return code, out.splitlines(), err

    return run


def test_the_order_of_a_list_and_the_time_of_a_confirmation_are_no_difference(
    compare: Compare,
) -> None:
    other = _file()
    other["operations"].reverse()
    other["api_files"].reverse()
    other["groups"][0]["labels"] = {"area": "one", "team": "storage"}
    other["groups"][0]["confirmed"]["at"] = "2026-12-24T08:00:00+00:00"

    assert compare(_file(), other) == (0, ["Both files hold the same setup."], "")


def _set(*path: str | int, to: Any) -> Callable[[dict[str, Any]], None]:
    def change(content: dict[str, Any]) -> None:
        place: Any = content
        for step in path[:-1]:
            place = place[step]
        place[path[-1]] = to

    return change


def _without_agent_text(content: dict[str, Any]) -> None:
    del content["operations"][0]["llm_instructions"]


@pytest.mark.parametrize(
    ("change", "line"),
    [
        (
            _set("connector", "auth_scheme", to=None),
            'connector, auth_scheme: first "basic", second null',
        ),
        (
            _set("api_files", to=[{"sha256": "a" * 64}]),
            f'API files, sha256: first ["{"a" * 64}", "{"b" * 64}"], second ["{"a" * 64}"]',
        ),
        (
            _set("groups", 0, "confirmed", to=None),
            'group items, confirmed by: first "person", second null',
        ),
        (
            _set("groups", 0, "confirmed", "by", to="connector_package"),
            'group items, confirmed by: first "person", second "connector_package"',
        ),
        (
            _set("groups", 0, "labels", to={}),
            'group items, labels: first {"area": "one", "team": "storage"}, second {}',
        ),
        (
            _set("operations", 0, "is_enabled", to=False),
            "operation GET /items, is_enabled: first true, second false",
        ),
        (
            _set("operations", 0, "always_needs_approval", to=True),
            "operation GET /items, always_needs_approval: first false, second true",
        ),
        (
            _set("operations", 0, "risk_level", to="dangerous"),
            'operation GET /items, risk_level: first null, second "dangerous"',
        ),
        # An answer nobody gave is not the answer "no".
        (
            _set("operations", 0, "attributes", "deletes", to=None),
            "operation GET /items, deletes: first false, second null",
        ),
        (
            _without_agent_text,
            "operation GET /items, llm_instructions: "
            'first {"when_to_call": "To find an item."}, second not in the file',
        ),
        (
            _set(
                "notes",
                to=[
                    {"method": "GET", "path": "/items", "note": "approval_turned_off_at_source"},
                ],
            ),
            "operation GET /items, approval_turned_off_at_source: "
            "first not in the file, second true",
        ),
        # A text of the file cannot send a control character to the terminal.
        (
            _set("operations", 0, "custom_description", to="\x1b[2Jok"),
            "operation GET /items, custom_description: "
            'first "Lists the items.", second "\\u001b[2Jok"',
        ),
    ],
)
def test_one_changed_field_gives_one_line(
    compare: Compare, change: Callable[[dict[str, Any]], None], line: str
) -> None:
    other = _file()
    change(other)

    assert compare(_file(), other) == (1, [line, "Differences: 1"], "")


def test_a_group_and_an_operation_in_one_file_only_are_named(compare: Compare) -> None:
    more = _file()
    more["groups"].append({**copy.deepcopy(more["groups"][0]), "key": "extra"})
    more["operations"].append(_operation("POST", "/items/\x1b"))

    names = ["group extra", "operation POST /items/\\u001b"]
    assert compare(more, _file())[:2] == (
        1,
        [*(f"{name}: only in the first file" for name in names), "Differences: 2"],
    )
    assert compare(_file(), more)[:2] == (
        1,
        [*(f"{name}: only in the second file" for name in names), "Differences: 2"],
    )


def test_files_that_leave_a_part_out_are_never_called_the_same(compare: Compare) -> None:
    short = _file()
    short["left_out"] = ["llm_instructions: needs the Admin role"]
    for operation in short["operations"]:
        del operation["llm_instructions"]

    code, lines, _ = compare(short, short)

    assert code == 1
    assert lines == [
        "cannot compare everything: the first file leaves out "
        '"llm_instructions: needs the Admin role"',
        "cannot compare everything: the second file leaves out "
        '"llm_instructions: needs the Admin role"',
        "Differences: 2",
    ]


def _newer() -> dict[str, Any]:
    return {**_file(), "format_version": 2}


def _twice() -> dict[str, Any]:
    content = _file()
    content["operations"].append(_operation("GET", "/items"))
    return content


def _with_secret() -> dict[str, Any]:
    content = _file()
    content["operations"][0]["custom_description"] = _MADE_UP_SECRET
    return content


@pytest.mark.parametrize(
    "bad",
    [b"", b"[]", b"null", b"{", b"\xff\xfe", b"<html>sign in</html>", _newer(), _twice()],
)
def test_a_file_that_cannot_be_read_is_never_compared(compare: Compare, bad: Any) -> None:
    code, lines, error = compare(_file(), bad)

    assert (code, lines) == (2, [])
    assert error.startswith("The second file cannot be compared: ")
    assert "imported" not in error
    assert compare(bad, _file())[0] == 2


def test_a_file_that_is_not_there_is_a_read_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        main([str(tmp_path / "none.json"), str(tmp_path / "none.json")])
    assert stopped.value.code == 2


def test_a_credential_in_a_file_is_never_printed(compare: Compare) -> None:
    code, lines, error = compare(_file(), _with_secret())

    assert (code, lines) == (2, [])
    assert "credential" in error
    assert _MADE_UP_SECRET not in error
