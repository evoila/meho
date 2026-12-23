# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The page "What you give at install" names only real install variables.

The page is ``docs-site/install/what-you-give.md``. This test checks that:

* the product code reads every variable the page names, from the environment.
  A name that is only in a comment, a message or the list of removed
  variables does not count;
* every variable MEHO cannot start without is on the page;
* no test hook is on the page;
* every chart value the page names is in the chart;
* the default days in the table of keep times are the defaults of the code.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from meho_backplane.settings import Settings

_REPO = Path(__file__).resolve().parents[3]
_SRC = _REPO / "backend/src"
_SETTINGS = _SRC / "meho_backplane/_settings"
_PAGE = _REPO / "docs-site/install/what-you-give.md"
_VALUES = _REPO / "deploy/charts/meho/values.yaml"

_VARIABLE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_CHART_KEY = re.compile(r"`([a-z][A-Za-z]*(?:\.[a-z][A-Za-z]*)+)(?::[^`]*)?`")
_KEEP_TIME_ROW = re.compile(
    r"^\| `([A-Z_]+_DAYS(?:_DEFAULT)?)` \|[^|]*\| (`\d+`|empty[^|]*) \|", re.MULTILINE
)

#: The functions that read one variable, by the name of the variable.
_READERS = frozenset(
    {"environ.get", "os.environ.get", "os.getenv", "_int", "_require_env", "_optional_env"}
)

#: ``main.py`` refuses to start without it, but reads it with a default.
_CHECKED_AT_START = "BACKPLANE_URL"

_TEST_HOOKS = (
    "MEHO_ENABLE_RBAC_TEST_ROUTE",
    "MEHO_TEST_STUB_DESCRIPTOR_EMBEDDING",
    "MEHO_TEST_AMORTIZE_TYPED_OP_REGISTRARS",
    "MEHO_TEST_FAIL_START_AFTER_REGISTRATION",
    "MEHO_SQLITE_FOREIGN_KEYS",
    "MEHO_WARM_CACHE_DIR",
    "MEHO_REDACTION_SPACY_MODEL",
)


def _text(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _required_reads(source: str) -> Iterator[str]:
    """The names in ``os.environ["NAME"]``: such a read fails without the variable."""
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and ast.unparse(node.value) == "os.environ"
            and (name := _text(node.slice))
        ):
            yield name


def _reads(source: str) -> Iterator[str]:
    """Every variable *source* reads from the environment."""
    yield from _required_reads(source)
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and node.args
            and ast.unparse(node.func) in _READERS
            and (name := _text(node.args[0]))
        ):
            yield name


@pytest.fixture(scope="module")
def read_variables() -> set[str]:
    return {
        name
        for path in _SRC.rglob("*.py")
        if "environ" in (source := path.read_text(encoding="utf-8")) or "getenv" in source
        for name in _reads(source)
    }


@pytest.fixture(scope="module")
def required_variables() -> set[str]:
    names = {
        name
        for path in _SETTINGS.glob("*.py")
        for name in _required_reads(path.read_text(encoding="utf-8"))
    }
    return names | {_CHECKED_AT_START}


@pytest.fixture(scope="module")
def page() -> str:
    return _PAGE.read_text(encoding="utf-8")


def _not_read(page: str, read_variables: set[str]) -> list[str]:
    return sorted(set(_VARIABLE.findall(page)) - read_variables)


def _missing(page: str, required: set[str]) -> list[str]:
    return sorted(required - set(_VARIABLE.findall(page)))


def _hooks_on(page: str) -> list[str]:
    return [hook for hook in _TEST_HOOKS if hook in page]


def _in_chart(key: str, values: Any) -> bool:
    for part in key.split("."):
        if not isinstance(values, dict) or part not in values:
            return False
        values = values[part]
    return True


def _chart_keys_not_in_chart(page: str) -> list[str]:
    values = yaml.safe_load(_VALUES.read_text(encoding="utf-8"))
    return sorted(key for key in set(_CHART_KEY.findall(page)) if not _in_chart(key, values))


def _wrong_keep_times(page: str) -> list[str]:
    wrong = []
    for name, cell in _KEEP_TIME_ROW.findall(page):
        default = Settings.model_fields[name.lower()].default
        said = cell.startswith("empty") if default is None else cell == f"`{default}`"
        if not said:
            wrong.append(f"{name}: the default is {default!r}, the page says {cell}")
    return wrong


def test_meho_reads_every_variable_on_the_page(page: str, read_variables: set[str]) -> None:
    assert _VARIABLE.findall(page), "the page names no variable"
    assert _not_read(page, read_variables) == []


@pytest.mark.parametrize("name", ["MEHO_NOT_READ_ANYWHERE", "MCP_RESOURCE_URI"])
def test_a_variable_nothing_reads_is_found(page: str, read_variables: set[str], name: str) -> None:
    """A made-up name, and a name that is only in the list of removed variables."""
    assert _not_read(f"{page}\n`{name}`\n", read_variables) == [name]


def test_every_required_variable_is_on_the_page(page: str, required_variables: set[str]) -> None:
    assert {"DATABASE_URL", "KEYCLOAK_ISSUER_URL", "KEYCLOAK_AUDIENCE"} < required_variables
    assert _missing(page, required_variables) == []


def test_a_missing_required_variable_is_found(page: str, required_variables: set[str]) -> None:
    without = page.replace("`DATABASE_URL`", "")
    assert _missing(without, required_variables) == ["DATABASE_URL"]
    assert _missing("", required_variables) == sorted(required_variables)


def test_no_test_hook_is_on_the_page(page: str) -> None:
    assert _hooks_on(page) == []
    assert _hooks_on(f"{page}\n`{_TEST_HOOKS[0]}`\n") == [_TEST_HOOKS[0]]


def test_every_chart_value_on_the_page_is_in_the_chart(page: str) -> None:
    assert _CHART_KEY.findall(page), "the page names no chart value"
    assert _chart_keys_not_in_chart(page) == []
    assert _chart_keys_not_in_chart(f"{page}\n`agent.notThere: true`\n") == ["agent.notThere"]


def test_the_keep_times_are_the_defaults_of_the_code(page: str) -> None:
    assert len(_KEEP_TIME_ROW.findall(page)) == 8
    assert _wrong_keep_times(page) == []
    wrong = "| `RAW_PAYLOAD_RETENTION_DAYS` | Answers. | `5` | For ever |"
    assert _wrong_keep_times(wrong) == [
        "RAW_PAYLOAD_RETENTION_DAYS: the default is 90, the page says `5`"
    ]
