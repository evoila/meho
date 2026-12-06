# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``preview_operation`` tool text is true for every built-in operation that needs approval.

The test reads the tool text an agent gets (full and short), with
``PREVIEW_TYPED_WRITES`` off and on. It then asks the agent preview of every
built-in typed or multi-step operation that needs approval, and checks the
answer against what the text says:

* off: such an operation previews, unless it works with a credential and is
  not destructive, or it is an operation whose preview needs the switch
  (``targets.register``);
* on: such an operation previews; one that works with a credential previews
  only when it has its own safe preview or is destructive.

The kinds come from where the preview decides: the credential classes of
``operations/_preview.py`` and ``operations/preview_needs_switch.py``.
"""

from __future__ import annotations

import importlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import respx

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.mcp import registry as mcp_registry
from meho_backplane.mcp.registry import tool_for_settings
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations._preview import _SENSITIVE_CLASSES, has_preview_builder
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations.level_fit import is_built_in
from meho_backplane.operations.op_class_of import descriptor_op_class
from meho_backplane.operations.preview_needs_switch import preview_needs_switch
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors
from tests.mcp_test_fixtures import build_operator
from tests.test_operations_request_preview import _FakeTarget, _make_operator

_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007827")

#: The word the text uses for each credential class that gets no preview.
_CLASS_WORDS = {
    "credential_write": "writes",
    "credential_mint": "makes",
    "credential_read": "reads",
    "credential_use": "uses",
}
_CREDENTIAL_KIND = "writes, makes, reads or uses a credential"

#: What the text says, by switch value and text: each sentence must be in it.
_TEXT_SAYS: dict[tuple[bool, bool], tuple[str, ...]] = {
    (False, False): (
        '`status="unavailable"` (no single literal HTTP request), except a destructive or '
        'approval-gated one: it returns `status="ok"`',
        f"An approval-gated typed/composite op that {_CREDENTIAL_KIND} and is not "
        "destructive (for example `vault.kv.put`) is NOT previewable",
    ),
    (False, True): (
        'A typed operation gives `status="unavailable"`, except a destructive or '
        "approval-gated one:",
        f'A typed one that {_CREDENTIAL_KIND} stays `status="unavailable"`, unless it is '
        "destructive",
    ),
    (True, False): (
        '`status="unavailable"` (no single literal HTTP request), except a write or an '
        'approval-gated one: it returns `status="ok"`',
        f"A typed/composite op that {_CREDENTIAL_KIND} (for example "
        '`keycloak.user.reset_password`) with its own safe preview returns `status="ok"`',
        'One with no safe preview of its own stays `status="unavailable"`, unless it is '
        "destructive.",
    ),
    (True, True): (
        'A typed operation gives `status="unavailable"`, except a write or an approval-gated one:',
        f"A typed one that {_CREDENTIAL_KIND} and has its own safe preview shows a `preview_hash`",
        "Without one, a destructive one shows the redacted params and a `preview_hash`; any "
        'other stays `status="unavailable"`.',
    ),
}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    reset_dispatcher_caches()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()
    reset_dispatcher_caches()


def _tool_text(monkeypatch: pytest.MonkeyPatch, *, short: bool) -> str:
    monkeypatch.setenv("MCP_SHORT_TOOL_TEXTS", "true" if short else "false")
    get_settings.cache_clear()
    # The import registers the tool.
    importlib.import_module("meho_backplane.mcp.tools.operations")
    definition = mcp_registry._TOOLS["preview_operation"][0]
    text = tool_for_settings(definition, build_operator()).to_wire()["description"]
    assert isinstance(text, str)
    return text


def _text_says_it_previews(row: Any, *, switch_on: bool) -> bool:
    """Whether the text promises a preview for *row*, an operation that needs approval."""
    if row.safety_level == "destructive":
        return True
    if descriptor_op_class(row) in _SENSITIVE_CLASSES:
        return switch_on and has_preview_builder(row.op_id)
    return switch_on or not preview_needs_switch(row.op_id)


def test_the_text_names_every_credential_class_without_a_preview() -> None:
    assert set(_CLASS_WORDS) == set(_SENSITIVE_CLASSES)
    for word in _CLASS_WORDS.values():
        assert word in _CREDENTIAL_KIND.replace(",", "").split(), word


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_on", [False, True], ids=["switch-off", "switch-on"])
async def test_the_tool_text_is_true_for_every_built_in_operation_that_needs_approval(
    monkeypatch: pytest.MonkeyPatch, switch_on: bool
) -> None:
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "true" if switch_on else "false")
    texts = {short: _tool_text(monkeypatch, short=short) for short in (False, True)}
    for short, text in texts.items():
        for sentence in _TEXT_SAYS[(switch_on, short)]:
            assert sentence in text, (switch_on, short, sentence)
    stored = [
        d
        for d in await register_all_descriptors()
        if d.tenant_id is None and d.source_kind != "ingested" and is_built_in(d.handler_ref or "")
    ]
    get_settings.cache_clear()
    reset_dispatcher_caches()
    agent = _make_operator(
        sub="agent:preview", principal_kind=PrincipalKind.AGENT, client_id="agent:preview"
    ).model_copy(update={"tenant_id": _TENANT})
    checked = 0
    wrong: list[tuple[str, str, bool]] = []
    for stored_row in sorted(stored, key=lambda r: (connector_id_of(r), r.op_id)):
        row = await lookup_descriptor(
            tenant_id=_TENANT,
            product=stored_row.product,
            version=stored_row.version,
            impl_id=stored_row.impl_id,
            op_id=stored_row.op_id,
        )
        assert row is not None, stored_row.op_id
        if not row.requires_approval:
            continue
        if preview_needs_switch(row.op_id):
            # The text names each such operation exactly while the switch is off.
            named = f'`{row.op_id}` stays `status="unavailable"` too.'
            for text in texts.values():
                assert (named in text) is not switch_on, (row.op_id, switch_on)
        target = _FakeTarget(product=row.product, version=row.version, name="t1", host="t1.test")
        with respx.mock(assert_all_called=False):
            answer = await preview_dispatch(
                operator=agent,
                connector_id=connector_id_of(row),
                op_id=row.op_id,
                target=target,
                params={},
            )
        previews = answer["status"] != "unavailable"
        if previews is not _text_says_it_previews(row, switch_on=switch_on):
            wrong.append((connector_id_of(row), row.op_id, previews))
        checked += 1
    assert checked > 100
    assert wrong == []
