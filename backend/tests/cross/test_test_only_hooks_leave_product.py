# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The test-only route and the two test speed-ups are not install settings (#8056).

The tests turn the speed-ups on with ``monkeypatch`` on a module hook, and
mount the role-test routes on their own app. No variable an installer can
set reaches any of them.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from meho_backplane.operations import embed, typed_register
from meho_backplane.settings import Settings, get_settings
from tests.mcp_test_fixtures import required_settings_env  # noqa: F401 — used by name

_SRC = Path(__file__).resolve().parents[2] / "src" / "meho_backplane"

_GONE_VARIABLES = (
    "MEHO_ENABLE_RBAC_TEST_ROUTE",
    "MEHO_TEST_STUB_DESCRIPTOR_EMBEDDING",
    "MEHO_TEST_AMORTIZE_TYPED_OP_REGISTRARS",
)


def test_no_product_file_names_a_gone_variable() -> None:
    hits = [
        f"{path.relative_to(_SRC)}: {name}"
        for path in _SRC.rglob("*.py")
        for name in _GONE_VARIABLES
        if name in path.read_text(encoding="utf-8")
    ]
    assert hits == []


@pytest.mark.parametrize(
    "field",
    [
        "enable_rbac_test_route",
        "test_stub_descriptor_embedding",
        "test_amortize_typed_op_registrars",
    ],
)
def test_settings_have_no_test_only_field(field: str) -> None:
    assert field not in Settings.model_fields


@pytest.mark.asyncio
@pytest.mark.usefixtures("required_settings_env")
async def test_the_old_stub_variable_does_not_stub_the_embedding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the hook off and the old variable set, the real service embeds the text."""
    monkeypatch.setattr(embed, "STUB_DEFAULT_EMBEDDING", False)
    monkeypatch.setattr(typed_register, "AMORTIZE_REGISTRARS", False)
    for name in _GONE_VARIABLES:
        monkeypatch.setenv(name, "1")
    get_settings.cache_clear()
    service = AsyncMock()
    service.encode_one.return_value = [0.5] * embed.EMBEDDING_DIMENSION
    monkeypatch.setattr(embed, "get_embedding_service", lambda: service)

    assert await embed.encode_endpoint_text("list pods") == [0.5] * embed.EMBEDDING_DIMENSION
    service.encode_one.assert_awaited_once_with("list pods")
    assert typed_register.AMORTIZE_REGISTRARS is False
    get_settings.cache_clear()
