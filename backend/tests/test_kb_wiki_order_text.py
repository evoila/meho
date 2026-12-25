# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The order text of ``search_knowledge``.

The text says the hits come in turns, and the cut text says the hits at the
end of the list were left out.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from meho_backplane.agent.toolset_discovery import build_retrieval_meta_tools
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.mcp.tools._short_tool_texts import SEARCH_KNOWLEDGE_SHORT
from meho_backplane.mcp.tools.knowledge import _bounded_search_response
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import (
    client_with_operator,  # noqa: F401 — pytest-discovered fixture
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

_TURNS = "one hit per entry, store hits and knowledge repo hits in turns (each list best first)"
_CUT = "hits at the end of the list were left out"


def _description(client: TestClient) -> str:
    response = post_mcp(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = response.json()["result"]["tools"]
    return str(next(t for t in tools if t["name"] == "search_knowledge")["description"])


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.parametrize("old_variable", [None, "false"])
def test_the_description_names_the_turns(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    old_variable: str | None,
) -> None:
    """Also when an install still sets the removed variable to ``false``."""
    if old_variable is not None:
        monkeypatch.setenv("KB_WIKI_INTERLEAVE", old_variable)
    get_settings.cache_clear()
    text = _description(client_with_operator[0])
    assert _TURNS in text
    assert text.count("best first") == 1
    assert text.endswith(SEARCH_KNOWLEDGE_SHORT.description)


def test_the_hosted_text_agrees_with_the_cut_answer() -> None:
    (text,) = [t.description for t in build_retrieval_meta_tools() if t.name == "search_knowledge"]
    assert _TURNS in text
    assert f"`delivery` is `partial` when {_CUT}" in text


def test_the_cut_text_says_the_hits_at_the_end_were_left_out() -> None:
    hits = [{"slug": f"s{n}", "pad": "x" * 100} for n in range(4)]
    response = _bounded_search_response(hits, 200)
    assert response["delivery"] == "partial"
    assert response["remediation"].startswith(f"{response['omitted_hits']} {_CUT}")
    assert "lower-ranked" not in response["remediation"]
