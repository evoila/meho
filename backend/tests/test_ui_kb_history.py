# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Console: history, compare, restore and the edit page of a kb entry."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.kb.schemas import KbEntry
from meho_backplane.kb.service import KbService
from meho_backplane.settings import get_settings
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRF_HEADER_NAME
from tests._kb_embedding_stub import fake_embedding_service

from . import test_ui_kb_editor as editor
from ._ui_role_helpers import allow_ui_operator_role

A, B = editor._TENANT_A, editor._TENANT_B
#: The console settings and clean caches of the editor suite.
_bff_env = editor._bff_env


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch, _bff_env: None) -> Iterator[None]:
    allow_ui_operator_role(monkeypatch)
    editor._seed_tenant(A, "tenant-a")
    editor._seed_tenant(B, "tenant-b")
    with patch(
        "meho_backplane.retrieval.indexer.get_embedding_service",
        return_value=fake_embedding_service(),
    ):
        yield


def _write(body: str, after: KbEntry | None = None, **header: Any) -> KbEntry:
    async def _do() -> KbEntry:
        entry, _ = await KbService().create_entry(
            A,
            "entry",
            body,
            header or None,
            actor_sub="ben",
            expected_revision=after.revision_id if after else None,
        )
        return entry

    return asyncio.run(_do())


def _now() -> KbEntry:
    entry = asyncio.run(KbService().get_entry(A, "entry"))
    assert entry is not None
    return entry


class _Console:
    """A signed-in console client; every call runs with the given role."""

    def __init__(self, tenant: uuid.UUID, operator: Operator) -> None:
        session = editor._seed_session_sync(tenant_id=tenant)
        self.client: TestClient = editor._authenticated_client(session)
        self.csrf = editor._csrf_token(session)
        self.client.cookies.set(CSRF_COOKIE_NAME, self.csrf)
        self.operator = operator

    def _send(self, method: str, path: str, **more: Any) -> Any:
        answer = AsyncMock(return_value=(None, self.operator))
        with (
            patch("meho_backplane.ui.roles.verify_access_token_with_refresh", answer),
            patch("meho_backplane.ui.auth.refresh.verify_access_token_with_refresh", answer),
        ):
            return self.client.request(method, path, **more)

    def get(self, path: str) -> Any:
        return self._send("GET", path)

    def post(self, path: str, **data: object) -> Any:
        form = {key: str(value) for key, value in data.items()}
        return self._send("POST", path, data=form, headers={CSRF_HEADER_NAME: self.csrf})


def _admin(tenant: uuid.UUID = A) -> _Console:
    return _Console(tenant, editor._make_fake_admin_operator(tenant))


def _operator(tenant: uuid.UUID = A) -> _Console:
    return _Console(tenant, editor._make_fake_operator_operator(tenant))


def test_the_entry_page_offers_edit_and_history() -> None:
    _write("text")
    page = _operator().get("/ui/kb/entry").text
    assert 'href="/ui/kb/entry/edit"' in page
    assert 'hx-get="/ui/kb/entry/history"' in page


def test_a_shared_entry_of_another_tenant_offers_neither(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_SHARED_TENANT_IDS", str(A))
    get_settings.cache_clear()
    entry = _write("company text", shared=True)
    console = _admin(B)
    page = console.get("/ui/kb/entry")
    assert page.status_code == 200
    assert "/ui/kb/entry/edit" not in page.text
    assert "/ui/kb/entry/history" not in page.text
    for path in ("edit", "history", f"history/{entry.revision_id}"):
        assert console.get(f"/ui/kb/entry/{path}").status_code == 404
    form = {"body": "mine", "expected_revision": entry.revision_id}
    assert console.post("/ui/kb/entry/edit", **form).status_code == 404
    form = {"revision_id": entry.revision_id, "expected_revision": entry.revision_id}
    assert console.post("/ui/kb/entry/restore", **form).status_code == 404
    assert _now().body == "company text"


def test_the_history_pages_and_the_compare_view() -> None:
    entry = first = _write("<script>v0</script>", status="candidate")
    for number in range(1, 22):
        entry = _write(f"v{number}", entry)
    console = _operator()
    page = console.get("/ui/kb/entry/history").text
    assert page.count("data-revision=") == 20
    assert "current" in page
    assert "/ui/kb/entry/history?before=3" in page
    rest = console.get("/ui/kb/entry/history?before=3").text
    assert re.findall(r'data-revision="(\d+)"', rest) == ["2", "1"]
    assert "Older revisions" not in rest
    old = console.get(f"/ui/kb/entry/history/{first.revision_id}").text
    assert "+v21" in old
    assert "<script>v0" not in old
    assert "&lt;script&gt;v0" in old
    assert f'name="expected_revision" value="{entry.revision_id}"' in old
    for before in (0, 2147483648):
        assert console.get(f"/ui/kb/entry/history?before={before}").status_code == 422


def test_restore_makes_a_new_revision_and_refuses_a_stale_one() -> None:
    one = _write("v1")
    two = _write("v2", one)
    console = _admin()
    form = {"revision_id": one.revision_id, "expected_revision": two.revision_id}
    done = console.post("/ui/kb/entry/restore", **form)
    assert (done.status_code, done.headers["HX-Redirect"]) == (204, "/ui/kb/entry")
    now = _now()
    assert (now.body, now.provenance.restored_from) == ("v1", one.revision_id)

    refused = console.post("/ui/kb/entry/restore", **form)
    assert refused.status_code == 200
    assert "Nothing was restored" in refused.text
    assert "merged_revision" not in refused.text
    same = console.post("/ui/kb/entry/restore", **{**form, "expected_revision": now.revision_id})
    assert "nothing to restore" in same.text
    assert _now().revision_id == now.revision_id


def test_the_writes_need_a_tenant_admin() -> None:
    one = _write("v1")
    two = _write("v2", one)
    console = _operator()
    assert console.get("/ui/kb/entry/edit").status_code == 403
    edit = {"body": "mine", "expected_revision": two.revision_id}
    assert console.post("/ui/kb/entry/edit", **edit).status_code == 403
    restore = {"revision_id": one.revision_id, "expected_revision": two.revision_id}
    assert console.post("/ui/kb/entry/restore", **restore).status_code == 403
    assert _now().revision_id == two.revision_id


def test_the_writes_refuse_an_agent_and_a_missing_csrf_token() -> None:
    one = _write("v1")
    two = _write("v2", one)
    edit = {"body": "mine", "expected_revision": two.revision_id}
    restore = {"revision_id": one.revision_id, "expected_revision": two.revision_id}
    admin = editor._make_fake_admin_operator(A)
    agent = _Console(A, admin.model_copy(update={"principal_kind": PrincipalKind.AGENT}))
    assert agent.get("/ui/kb/entry/edit").status_code == 403
    no_token = _admin()
    no_token.csrf = ""
    for console in (agent, no_token):
        assert console.post("/ui/kb/entry/edit", **edit).status_code == 403
        assert console.post("/ui/kb/entry/restore", **restore).status_code == 403
    assert _now().revision_id == two.revision_id


def test_the_edit_page_saves_the_text_and_keeps_the_header() -> None:
    entry = _write("\n<b>first</b>", tags=["a"])
    console = _admin()
    page = console.get("/ui/kb/entry/edit").text
    # One line break after the tag belongs to HTML, the next one to the text.
    assert "\n  >\n\n&lt;b&gt;first&lt;/b&gt;</textarea>" in page
    assert f'name="expected_revision" value="{entry.revision_id}"' in page
    assert 'hx-target="#kb-change-notice"' in page
    form = {"body": "one\r\ntwo", "expected_revision": entry.revision_id}
    saved = console.post("/ui/kb/entry/edit", **form)
    assert (saved.status_code, saved.headers["HX-Redirect"]) == (204, "/ui/kb/entry")
    now = _now()
    assert (now.body, now.metadata["tags"]) == ("one\ntwo", ["a"])


def test_a_save_over_someone_elses_change_is_refused_and_loses_nothing() -> None:
    opened = _write("base")
    theirs = _write("base\ntheir line", opened)
    console = _admin()
    form = {"body": "my own text", "expected_revision": opened.revision_id}
    refused = console.post("/ui/kb/entry/edit", **form)
    assert refused.status_code == 200
    assert "HX-Redirect" not in refused.headers
    assert "Nothing was saved" in refused.text
    assert "+their line" in refused.text
    assert "by ben" in refused.text
    # Only the notice comes back, so the text field in the page is not touched.
    assert refused.text.count("<div") == 1
    assert 'id="kb-change-notice"' in refused.text
    assert "<textarea" not in refused.text
    assert _now().revision_id == theirs.revision_id
    # Still refused without the box; saved once the person ticked it.
    assert "Nothing was saved" in console.post("/ui/kb/entry/edit", **form).text
    assert f'name="merged_revision" value="{theirs.revision_id}"' in refused.text
    merged = console.post("/ui/kb/entry/edit", **form, merged_revision=theirs.revision_id)
    assert merged.status_code == 204
    assert _now().body == "my own text"
    # A third change after the box was ticked is refused again.
    late = console.post("/ui/kb/entry/edit", **form, merged_revision=theirs.revision_id)
    assert "Nothing was saved" in late.text


@pytest.mark.parametrize("body", ["", " \r\n "])
def test_an_empty_text_is_not_saved(body: str) -> None:
    entry = _write("text")
    form = {"body": body, "expected_revision": entry.revision_id}
    assert "text is empty" in _admin().post("/ui/kb/entry/edit", **form).text
    assert _now().revision_id == entry.revision_id


def test_a_secret_is_refused_and_not_sent_back() -> None:
    entry = _write("text")
    secret = "tok_made_up_" + "998877665544332211"
    form = {"body": f"Authorization: Bearer {secret}", "expected_revision": entry.revision_id}
    refused = _admin().post("/ui/kb/entry/edit", **form)
    assert refused.status_code == 200
    assert 'id="kb-change-notice"' in refused.text
    assert secret not in refused.text
    assert _now().body == "text"
