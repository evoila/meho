# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every text about ``reveal_secret`` says the one rule and promises no value.

The rule is one sentence with one home in the code:
:data:`~meho_backplane.operations.reveal_console_only.REVEAL_RULE_TEXT`.
These tests fail when:

* the sentence is written a second time in the source, in place of the
  constant;
* a text in the source, outside the pages of the web console, says that a
  secret value is returned, shown, seen, read or fetched;
* a tool text that names ``reveal_secret`` does not say the rule, under any
  mix of the switches that change a tool text;
* the call flow guide, the answer to a call with ``async``, the texts of an
  approved request or the REST route text do not say the rule, or name a
  way to a value outside the web console.

The texts of the console pages (``ui/``) may say that a value is shown: a
person who is signed in there sees it. The text an agent gets for a refused
call is the one of release v0.49.0, word for word, so it is listed in
:data:`_RELEASED_AGENT_TEXTS`.
"""

from __future__ import annotations

import ast
import functools
import itertools
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest

from meho_backplane.api.v1.operations import router as operations_router
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.mcp.call_flow_guide import call_flow_guide
from meho_backplane.mcp.handlers import handle_tools_list
from meho_backplane.mcp.registry import MCP_ADMIN_SCOPE
from meho_backplane.operations import approved_reveal
from meho_backplane.operations._secret_values import REVEAL_NOT_IN_BACKGROUND
from meho_backplane.operations.reveal_console_only import (
    AGENT_REVEAL_REFUSED_TEXT,
    REVEAL_CONSOLE_ONLY_TEXT,
    REVEAL_FLAG_SHORT_TEXT,
    REVEAL_FLAG_TEXT,
    REVEAL_RULE_TEXT,
    reveal_refusal_text,
)
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

_SOURCE: Final[Path] = Path(__file__).resolve().parents[2] / "src" / "meho_backplane"

#: The home of the sentence.
_HOME: Final[str] = "operations/reveal_console_only.py"

#: The pages of the web console. Their texts may say that a value is shown.
_CONSOLE_PAGES: Final[str] = "ui/"

#: The words that only the rule sentence holds.
_RULE_WORDS: Final[str] = "secret values only in the web console"

#: A text is read when it talks about the flag, a secret value, or the
#: person who asked for one.
_ABOUT: Final[re.Pattern[str]] = re.compile(r"reveal_secret|secret values?\b|who asked", re.I)

#: A sentence is read when it names the flag or a value.
_NAMES_A_VALUE: Final[re.Pattern[str]] = re.compile(
    r"reveal_secret|\b(?:the|secret|hidden) values?\b", re.I
)

#: The words that give a value to the caller.
_GIVES: Final[re.Pattern[str]] = re.compile(
    r"\b(?:returns?|returned|shows?|shown|sees?|seen|gets?|reads?|fetch(?:es|ed)?|"
    r"reveals?|revealed)\b|a person pass(?:es|ed)? reveal_secret",
    re.I,
)

#: A sentence with one of these says "no", or names the web console as the place.
_SAYS_NO_OR_CONSOLE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:never|not|no|cannot|refused|refuses|without)\b|web console", re.I
)

_SENTENCE_END: Final[re.Pattern[str]] = re.compile(r"(?<=[.!?;])\s+")

#: The refusal texts an agent gets, kept word for word from release v0.49.0.
_RELEASED_AGENT_TEXTS: Final[frozenset[str]] = frozenset(
    {
        AGENT_REVEAL_REFUSED_TEXT,
        "Only a person can get a secret value.",
    }
)

#: Sentences that the word check takes for a promise, and why they are none.
_NOT_A_PROMISE: Final[dict[str, str]] = {
    # It lists the Secret operations of Kubernetes. None of them answers
    # with a value: the copy goes into the credential store.
    "connectors/kubernetes/connector.py": "returns only a reference",
    # The refusal of a Sensor with the flag: the Sensor gets the values hidden.
    "checks/schemas.py": "with secret values hidden",
}

#: The switches that change a tool text about the flag.
_TEXT_SWITCHES: Final[tuple[str, ...]] = (
    "MCP_SHORT_TOOL_TEXTS",
    "MCP_REVEAL_FETCH",
    "MCP_OWN_REQUEST_STATUS",
    "MCP_RUN_APPROVED_REQUEST",
)


def _sentences(text: str) -> list[str]:
    return _SENTENCE_END.split(" ".join(text.split()))


def promises_a_value(text: str) -> list[str]:
    """The sentences of *text* that say a value is given outside the web console."""
    if not _ABOUT.search(text) or text in _RELEASED_AGENT_TEXTS:
        return []
    return [
        sentence
        for sentence in _sentences(text)
        if _NAMES_A_VALUE.search(sentence)
        and _GIVES.search(sentence)
        and not _SAYS_NO_OR_CONSOLE.search(sentence)
    ]


def _docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


@functools.cache
def _source_texts() -> tuple[tuple[str, int, str], ...]:
    """Every text in the source that is not a docstring: file, line, text."""
    texts: list[tuple[str, int, str]] = []
    for path in sorted(_SOURCE.rglob("*.py")):
        name = path.relative_to(_SOURCE).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstrings(tree)
        texts += [
            (name, node.lineno, node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ]
    return tuple(texts)


def _strings(node: Any) -> list[str]:
    """Every text inside *node*, a tool as it is sent."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [text for value in node.values() for text in _strings(value)]
    if isinstance(node, list):
        return [text for value in node for text in _strings(value)]
    return []


def _elevated_admin() -> Operator:
    """A tenant admin who asked for the operator tools: every tool lists."""
    return Operator(
        sub="op-reveal-texts",
        raw_jwt="fixture-jwt-not-real",
        tenant_id=OPERATOR_TENANT_ID,
        tenant_role=TenantRole.TENANT_ADMIN,
        capabilities=frozenset({"meho-docs"}),
        scopes=frozenset({MCP_ADMIN_SCOPE}),
    )


# ---------------------------------------------------------------------------
# The word check itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "`reveal_secret: true` returns the values to a person (audited).",
        "Secret values are hidden; `reveal_secret: true` shows them to a person (audited).",
        "The values show only when a person passed reveal_secret: true.",
        "Only a person can pass reveal_secret: true to see the values.",
        "Every value is hidden unless a person passes reveal_secret: true.",
        "A `reveal_secret: true` call differs. Call again to get the value.",
        "It runs once, when the person who asked gets the value.",
        "The person who asked gets the value in the MEHO console or command line.",
    ],
)
def test_the_word_check_finds_a_promise(text: str) -> None:
    assert promises_a_value(text), text


@pytest.mark.parametrize(
    "text",
    [
        REVEAL_RULE_TEXT,
        REVEAL_FLAG_TEXT,
        REVEAL_FLAG_SHORT_TEXT,
        REVEAL_CONSOLE_ONLY_TEXT,
        REVEAL_NOT_IN_BACKGROUND,
        AGENT_REVEAL_REFUSED_TEXT,
        "Never returns a value, and refuses reveal_secret.",
        "`reveal_secret: true` means the requester asked for the hidden values of the answer.",
    ],
)
def test_the_word_check_passes_a_text_that_promises_nothing(text: str) -> None:
    assert promises_a_value(text) == []


# ---------------------------------------------------------------------------
# One home
# ---------------------------------------------------------------------------


def test_the_sentence_is_written_once_in_the_source() -> None:
    written = sorted({name for name, _, text in _source_texts() if _RULE_WORDS in text})
    assert written == [_HOME]


def test_every_form_is_built_from_the_sentence() -> None:
    assert _RULE_WORDS in REVEAL_RULE_TEXT
    assert f"{REVEAL_RULE_TEXT} Nothing ran. Open the console:" == REVEAL_CONSOLE_ONLY_TEXT
    assert REVEAL_FLAG_TEXT.endswith(REVEAL_RULE_TEXT)
    assert reveal_refusal_text().startswith(REVEAL_RULE_TEXT)
    # The shorter form says the same rule in fewer words.
    assert len(REVEAL_FLAG_SHORT_TEXT) < len(REVEAL_FLAG_TEXT)
    assert "is refused" in REVEAL_FLAG_SHORT_TEXT
    assert "only in the web console" in REVEAL_FLAG_SHORT_TEXT


def test_the_tool_forms_are_true_for_an_operation_that_changes_something() -> None:
    """They say "refused" and "does not run", and nothing about reading."""
    for text in (REVEAL_FLAG_TEXT, REVEAL_FLAG_SHORT_TEXT, REVEAL_RULE_TEXT):
        words = set(re.findall(r"[a-z_]+", text.lower()))
        assert words.isdisjoint({"read", "reads", "reading"}), text
    assert "is refused and does not run" in REVEAL_FLAG_TEXT


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------


def test_no_source_text_promises_a_value_outside_the_console() -> None:
    found = [
        f"{name}:{line}: {sentence}"
        for name, line, text in _source_texts()
        if not name.startswith(_CONSOLE_PAGES)
        for sentence in promises_a_value(text)
        if _NOT_A_PROMISE.get(name, "\0") not in sentence
    ]
    assert found == []


def test_the_list_of_exceptions_has_no_old_entry() -> None:
    """Each entry of the exception lists still matches a text in the source."""
    texts = _source_texts()
    for name, words in _NOT_A_PROMISE.items():
        assert any(
            file == name and words in sentence
            for file, _, text in texts
            for sentence in _sentences(text)
            if _NAMES_A_VALUE.search(sentence) and _GIVES.search(sentence)
        ), name
    source = {text for _, _, text in texts}
    assert source >= _RELEASED_AGENT_TEXTS


# ---------------------------------------------------------------------------
# The tool texts, under every mix of the switches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "switches",
    list(itertools.product([False, True], repeat=len(_TEXT_SWITCHES))),
    ids=lambda switches: "".join("1" if on else "0" for on in switches),
)
async def test_every_tool_text_about_the_flag_says_the_rule(
    monkeypatch: pytest.MonkeyPatch, switches: tuple[bool, ...]
) -> None:
    for name, on in zip(_TEXT_SWITCHES, switches, strict=True):
        monkeypatch.setenv(name, "true" if on else "false")
    get_settings.cache_clear()

    listed = await handle_tools_list(_elevated_admin(), None)

    tools = {tool["name"]: _strings(tool) for tool in listed["tools"]}
    assert "call_operation" in tools
    about_the_flag = {
        name: [text for text in texts if "reveal_secret" in text] for name, texts in tools.items()
    }
    assert about_the_flag["call_operation"], "call_operation says nothing about the flag"
    for name, texts in about_the_flag.items():
        for text in texts:
            assert promises_a_value(text) == [], name
            assert "web console" in text, f"{name}: {text}"
    rule = REVEAL_FLAG_SHORT_TEXT if switches[0] else REVEAL_FLAG_TEXT
    assert any(rule in text for text in about_the_flag["call_operation"])
    # No other tool text promises a value either.
    for name, texts in tools.items():
        for text in texts:
            assert promises_a_value(text) == [], name


# ---------------------------------------------------------------------------
# The guide, the answers and the REST route
# ---------------------------------------------------------------------------


def test_the_call_flow_guide_says_the_rule() -> None:
    guide = call_flow_guide({"call_operation"})

    assert REVEAL_FLAG_TEXT in guide
    assert promises_a_value(guide) == []


def test_the_answer_to_a_background_call_says_the_rule() -> None:
    assert REVEAL_RULE_TEXT in REVEAL_NOT_IN_BACKGROUND
    assert "without `reveal_secret`" in REVEAL_NOT_IN_BACKGROUND
    assert "runs at once" not in REVEAL_NOT_IN_BACKGROUND


def test_the_texts_of_an_approved_request_name_only_the_value_page() -> None:
    request = SimpleNamespace(id=uuid.uuid4())
    page = f"`/ui/secret-values/{request.id}`"

    for text in (
        approved_reveal._reveal_next_step(request, 15),  # type: ignore[arg-type]
        approved_reveal._is_a_reveal_text(request),  # type: ignore[arg-type]
    ):
        assert page in text
        assert "web console" in text
        assert promises_a_value(text) == []
        for other_way in ("/reveal", "secret read", "call_operation", "MCP"):
            assert other_way not in text


def test_the_rest_route_text_says_the_rule() -> None:
    (route,) = [
        route
        for route in operations_router.routes
        if getattr(route, "path", "").endswith("/operations/call")
    ]
    text = " ".join(str(getattr(route, "description", "")).split())

    assert REVEAL_RULE_TEXT in text
    assert "is refused and does not run" in text
    assert "runs at once" not in text
    assert promises_a_value(text) == []
