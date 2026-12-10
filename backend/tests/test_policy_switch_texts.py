# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The command line help, the web console and ``docs/codebase/mcp.md`` name no policy switch.

MEHO has no policy switch. These texts must not tell a person or an agent
to turn one on.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: The names of the old policy switches. No text below may name one.
OLD_SWITCHES = (
    "CUSTOM_POLICY",
    "POLICY_CLASSIFICATION",
    "POLICY_ENGINE_SHADOW",
    "POLICY_APPROVER_ROUTING",
)

_GO_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _read(relative: str) -> str:
    return (_REPO_ROOT / relative).read_text(encoding="utf-8")


def _go_string(relative: str, anchor: str) -> str:
    """The Go string expression that starts on the line with ``anchor``.

    The expression is a chain of ``"..." +`` lines; it ends on the first
    line that does not end with ``+``.
    """
    lines = _read(relative).splitlines()
    start = next(i for i, line in enumerate(lines) if anchor in line)
    parts: list[str] = []
    first = lines[start]
    for line in [first[first.index(anchor) :], *lines[start + 1 :]]:
        parts.extend(_GO_STRING.findall(line))
        if not line.rstrip().endswith("+"):
            break
    text = "".join(parts)
    return text.replace("\\n", " ").replace('\\"', '"')


def _flat(text: str) -> str:
    return " ".join(text.replace("`", "").split())


#: Texts that name no old policy switch.
TEXTS_WITHOUT_A_SWITCH: dict[str, str] = {
    "cli help: meho policy explain": _flat(
        _go_string("cli/internal/cmd/policy/explain.go", 'Long: "explain calls')
    ),
    "cli help: meho connector classify": _flat(
        _go_string("cli/internal/cmd/connector/classify.go", "const classifyNote =")
    ),
    "cli help: meho connector overrides": _flat(
        _go_string("cli/internal/cmd/connector/overrides.go", 'Long: "overrides calls')
    ),
    "console: classify page": _flat(
        _read("backend/src/meho_backplane/ui/templates/policy/classify.html")
    ),
    "docs/codebase/mcp.md": _flat(_read("docs/codebase/mcp.md")),
}


@pytest.mark.parametrize("name", sorted(TEXTS_WITHOUT_A_SWITCH))
def test_names_no_policy_switch(name: str) -> None:
    text = TEXTS_WITHOUT_A_SWITCH[name]
    named = [switch for switch in OLD_SWITCHES if switch in text]
    assert named == [], name


def test_the_texts_were_found() -> None:
    """Each collected text is there, so a moved text cannot pass by being empty."""
    for name, text in TEXTS_WITHOUT_A_SWITCH.items():
        assert text.strip(), name
