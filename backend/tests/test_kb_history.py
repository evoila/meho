# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""History, compare and restore of a kb entry: the service and the REST routes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from meho_backplane.api.v1.kb_history import router
from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, Document, KbRevision
from meho_backplane.kb import history
from meho_backplane.kb.history import (
    MAX_REVISION_NUMBER,
    KbNothingToRestoreError,
    KbRevisionPage,
    compare_revisions,
    list_revisions,
    read_revision,
    restore_revision,
)
from meho_backplane.kb.schemas import KbEntry
from meho_backplane.kb.secret_check import KbSecretDetectedError
from meho_backplane.kb.service import KbService
from meho_backplane.kb.stale_revision import KbStaleRevisionError
from meho_backplane.middleware import RequestContextMiddleware, verify_jwt_and_bind
from meho_backplane.settings import get_settings
from tests._kb_embedding_stub import fake_embedding_service

A = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
B = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000002")
#: Built at run time, so no scanner reads it as a real one.
SECRET = "tok_made_up_" + "998877665544332211"
#: A made-up token that is also a valid slug.
SECRET_SLUG = "backup-glpat-" + "madeup0123456789abcdef"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    with patch(
        "meho_backplane.retrieval.indexer.get_embedding_service",
        return_value=fake_embedding_service(),
    ):
        yield
    get_settings.cache_clear()


async def _write(
    body: str,
    header: dict[str, Any] | None = None,
    *,
    after: KbEntry | None = None,
    actor: str = "ana",
    tenant: uuid.UUID = A,
) -> KbEntry:
    entry, _ = await KbService().create_entry(
        tenant,
        "entry",
        body,
        header,
        actor_sub=actor,
        expected_revision=after.revision_id if after else None,
    )
    return entry


async def _page(tenant: uuid.UUID = A, **more: Any) -> KbRevisionPage:
    page = await list_revisions(tenant, slug="entry", **more)
    assert page is not None
    return page


def _rev(entry: KbEntry) -> uuid.UUID:
    assert entry.revision_id is not None
    return entry.revision_id


async def _change_revision(entry: KbEntry, **values: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(KbRevision).where(KbRevision.id == entry.revision_id).values(**values)
        )


async def test_the_list_says_who_changed_what_newest_first() -> None:
    one = await _write("v1", {"tags": ["a"]})
    two = await _write("v2", {"tags": ["a"]}, after=one, actor="ben")
    three = await _write("v2", {"tags": ["b"]}, after=two)
    page = await _page()
    assert [
        (r.revision_number, r.written_by, r.body_changed, r.metadata_changed)
        for r in page.revisions
    ] == [(3, "ana", False, True), (2, "ben", True, False), (1, "ana", True, True)]
    assert (page.current_revision_id, page.next_before) == (three.revision_id, None)


async def test_the_pages_hold_every_revision_once() -> None:
    entry = await _write("v0")
    for number in range(1, 5):
        entry = await _write(f"v{number}", after=entry)
    seen: list[int] = []
    before = None
    for _ in range(3):
        page = await _page(limit=2, before=before)
        seen += [r.revision_number for r in page.revisions]
        assert all(r.body_changed for r in page.revisions)
        assert page.current_revision_id == entry.revision_id
        before = page.next_before
    assert (seen, before) == ([5, 4, 3, 2, 1], None)


async def test_a_page_size_out_of_range_is_refused() -> None:
    for limit in (0, 101):
        with pytest.raises(ValueError, match="limit"):
            await list_revisions(A, slug="entry", limit=limit)
    for before in (0, MAX_REVISION_NUMBER + 1):
        with pytest.raises(ValueError, match="before"):
            await list_revisions(A, slug="entry", before=before)
    with pytest.raises(ValueError, match="slug or by entry_id"):
        await list_revisions(A)


async def test_another_tenant_sees_no_history_even_of_a_shared_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KB_SHARED_TENANT_IDS", str(A))
    get_settings.cache_clear()
    draft = await _write("private draft")
    shared = await _write("public text", {"shared": True}, after=draft)
    assert await KbService().get_entry(B, "entry") is not None
    assert await list_revisions(B, slug="entry") is None
    assert await list_revisions(B, entry_id=shared.id) is None
    assert await read_revision(B, "entry", _rev(draft)) is None
    assert await compare_revisions(B, "entry", _rev(draft)) is None
    restored = await restore_revision(
        B, "entry", _rev(draft), expected_revision=_rev(shared), actor_sub="eve"
    )
    assert restored is None


async def test_a_revision_of_another_entry_or_tenant_is_not_found() -> None:
    own = await _write("own")
    foreign = await _write("foreign", tenant=B)
    assert await read_revision(A, "entry", _rev(foreign)) is None
    assert await compare_revisions(A, "entry", _rev(own), _rev(foreign)) is None
    assert (
        await restore_revision(
            A, "entry", _rev(foreign), expected_revision=_rev(own), actor_sub="ana"
        )
        is None
    )
    assert len((await _page()).revisions) == 1


async def test_compare_shows_text_and_header_changes() -> None:
    one = await _write("same\nold", {"product": "p", "level": None})
    two = await _write("same\nnew", {"status": "confirmed", "level": 1}, after=one)
    diff = await compare_revisions(A, "entry", _rev(one))
    assert diff is not None
    assert (diff.from_revision_number, diff.to_revision_number) == (1, 2)
    assert "-old\n+new" in diff.body_diff
    assert " same" in diff.body_diff
    assert diff.metadata_changes is not None
    assert [(c.key, c.change, c.before, c.after) for c in diff.metadata_changes] == [
        ("level", "changed", None, 1),
        ("product", "removed", "p", None),
        ("status", "added", None, "confirmed"),
    ]
    back = await compare_revisions(A, "entry", _rev(two), _rev(one))
    assert back is not None
    assert "-new\n+old" in back.body_diff


async def test_compare_says_when_it_was_cut_and_when_only_line_ends_differ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    one = await _write("a\nb")
    two = await _write("a\r\nb", after=one)
    ends = await compare_revisions(A, "entry", _rev(one), _rev(two))
    assert ends is not None
    assert (ends.body_changed, ends.body_diff, ends.body_diff_truncated) == (True, "", False)
    await _write("\n".join(map(str, range(50))), after=two)
    monkeypatch.setattr(history, "_MAX_DIFF_LINES", 10)
    cut = await compare_revisions(A, "entry", _rev(one))
    assert cut is not None
    assert cut.body_diff_truncated is True


async def test_a_restore_adds_a_revision_and_keeps_every_old_one() -> None:
    one = await _write("v1", {"tags": ["a"], "status": "confirmed"}, actor="ana")
    two = await _write("v2", {"tags": ["b"]}, after=one, actor="ben")
    restored = await restore_revision(
        A, "entry", _rev(one), expected_revision=_rev(two), actor_sub="cid"
    )
    assert restored is not None
    assert restored.body == "v1"
    assert (restored.metadata["tags"], restored.metadata["status"]) == (["a"], "confirmed")
    assert restored.metadata["created_by_sub"] == "ana"
    assert restored.metadata["last_updated_by_sub"] == "cid"
    assert restored.provenance.restored_from == one.revision_id
    page = await _page()
    assert [(r.revision_number, r.restored_from) for r in page.revisions] == [
        (3, one.revision_id),
        (2, None),
        (1, None),
    ]
    for old, body in ((one, "v1"), (two, "v2")):
        kept = await read_revision(A, "entry", _rev(old))
        assert kept is not None
        assert kept.body == body
    # The next normal write does not claim to be a restore.
    assert (await _write("v4", after=restored)).provenance.restored_from is None


async def test_a_restore_is_refused_when_the_entry_changed() -> None:
    one = await _write("v1")
    two = await _write("v2", after=one)
    three = await _write("v3", after=two)
    with pytest.raises(KbStaleRevisionError) as refused:
        await restore_revision(A, "entry", _rev(one), expected_revision=_rev(two), actor_sub="ana")
    assert refused.value.detail.current_revision_id == three.revision_id
    assert len((await _page()).revisions) == 3


async def test_a_write_between_the_check_and_the_restore_wins() -> None:
    one = await _write("v1")
    two = await _write("v2", after=one)
    real = KbService.create_entry

    async def _other_writer_first(self: KbService, *args: Any, **kwargs: Any) -> Any:
        with patch.object(KbService, "create_entry", real):
            await _write("v3", after=two)
        return await real(self, *args, **kwargs)

    with (
        patch.object(KbService, "create_entry", _other_writer_first),
        pytest.raises(KbStaleRevisionError),
    ):
        await restore_revision(A, "entry", _rev(one), expected_revision=_rev(two), actor_sub="ana")
    assert (await KbService().get_entry(A, "entry")).body == "v3"  # type: ignore[union-attr]


async def test_a_revision_without_a_header_keeps_the_current_header() -> None:
    one = await _write("v1", {"tags": ["old"]})
    two = await _write("v2", {"tags": ["now"]}, after=one)
    await _change_revision(one, entry_metadata=None, provenance=None)
    page = await _page()
    assert (page.revisions[1].written_by, page.revisions[1].metadata_changed) == (None, None)
    assert page.revisions[0].metadata_changed is None
    diff = await compare_revisions(A, "entry", _rev(one))
    assert diff is not None
    assert diff.metadata_changes is None
    restored = await restore_revision(
        A, "entry", _rev(one), expected_revision=_rev(two), actor_sub="ana"
    )
    assert restored is not None
    assert (restored.body, restored.metadata["tags"]) == ("v1", ["now"])


async def test_a_restore_that_changes_nothing_is_refused() -> None:
    one = await _write("v1", {"tags": ["a"]})
    with pytest.raises(KbNothingToRestoreError):
        await restore_revision(A, "entry", _rev(one), expected_revision=_rev(one), actor_sub="ana")
    assert len((await _page()).revisions) == 1


async def test_an_old_text_with_a_secret_is_not_restored() -> None:
    one = await _write("v1")
    two = await _write("v2", after=one)
    await _change_revision(one, body=f"Authorization: Bearer {SECRET}", body_hash="0" * 64)
    with pytest.raises(KbSecretDetectedError) as refused:
        await restore_revision(A, "entry", _rev(one), expected_revision=_rev(two), actor_sub="ana")
    assert SECRET not in str(refused.value)
    assert (await KbService().get_entry(A, "entry")).body == "v2"  # type: ignore[union-attr]


# --- REST ---


def _client(
    role: TenantRole, tenant: uuid.UUID = A, kind: PrincipalKind = PrincipalKind.USER
) -> TestClient:
    app = FastAPI()
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(router)

    async def _signed_in() -> Operator:
        # The audit row is written only for a request with a bound person.
        structlog.contextvars.bind_contextvars(operator_sub="ana", tenant_id=str(tenant))
        return Operator(
            sub="ana", raw_jwt="", tenant_id=tenant, tenant_role=role, principal_kind=kind
        )

    app.dependency_overrides[verify_jwt_and_bind] = _signed_in
    return TestClient(app)


async def _audit_text() -> str:
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(AuditLog))).all()
    return " ".join(str(row.payload) for row in rows)


async def test_rest_lists_shows_compares_and_restores() -> None:
    one = await _write("v1", {"tags": ["a"]})
    two = await _write("v2", after=one)
    reader = _client(TenantRole.OPERATOR)
    base = "/api/v1/kb/entry"
    page = reader.get(f"{base}/revisions", params={"limit": 1}).json()
    assert (len(page["revisions"]), page["next_before"]) == (1, 2)
    old = reader.get(f"{base}/revisions/{one.revision_id}").json()
    assert (old["body"], old["metadata"]["tags"]) == ("v1", ["a"])
    diff = reader.get(f"{base}/revisions/{one.revision_id}/diff").json()
    assert "-v1\n+v2" in diff["body_diff"]

    order = {"revision_id": str(one.revision_id), "expected_revision": str(two.revision_id)}
    admin = _client(TenantRole.TENANT_ADMIN)
    done = admin.post(f"{base}/restore", json=order)
    assert done.status_code == 200, done.text
    assert done.json()["body"] == "v1"
    assert done.json()["provenance"]["restored_from"] == str(one.revision_id)
    # The same order again: the entry has moved on.
    again = admin.post(f"{base}/restore", json=order)
    assert again.status_code == 409
    assert again.json()["detail"]["error"] == "stale_revision"
    same = admin.post(
        f"{base}/restore", json={**order, "expected_revision": done.json()["revision_id"]}
    )
    assert same.status_code == 409
    assert "nothing to restore" in same.json()["detail"]
    audit = await _audit_text()
    for op_id in ("kb.history", "kb.show_revision", "kb.compare", "kb.restore"):
        assert op_id in audit


async def test_rest_checks_the_role_and_the_tenant() -> None:
    one = await _write("v1")
    two = await _write("v2", after=one)
    base = "/api/v1/kb/entry"
    order = {"revision_id": str(one.revision_id), "expected_revision": str(two.revision_id)}
    paths = [f"{base}/revisions", f"{base}/revisions/{one.revision_id}"]
    paths.append(f"{paths[1]}/diff")
    for path in paths:
        assert _client(TenantRole.READ_ONLY).get(path).status_code == 403
        assert _client(TenantRole.TENANT_ADMIN, B).get(path).status_code == 404
    assert _client(TenantRole.OPERATOR).post(f"{base}/restore", json=order).status_code == 403
    machine = _client(TenantRole.TENANT_ADMIN, kind=PrincipalKind.AGENT)
    assert machine.post(f"{base}/restore", json=order).status_code == 403
    other = _client(TenantRole.TENANT_ADMIN, B).post(f"{base}/restore", json=order)
    assert other.status_code == 404
    assert len((await _page()).revisions) == 2


async def test_rest_refuses_bad_input() -> None:
    one = await _write("v1")
    admin = _client(TenantRole.TENANT_ADMIN)
    base = "/api/v1/kb/entry"
    for query in ("limit=0", "limit=101", "before=0", "before=x", "before=2147483648"):
        assert admin.get(f"{base}/revisions?{query}").status_code == 422
    # The largest number the column holds is still a good one.
    assert admin.get(f"{base}/revisions?before=2147483647").status_code == 200
    assert admin.get(f"{base}/revisions/not-an-id").status_code == 422
    assert admin.get(f"{base}/revisions/{uuid.uuid4()}").status_code == 404
    only_one: list[dict[str, Any]] = [{}, {"revision_id": str(one.revision_id)}]
    for order in only_one:
        assert admin.post(f"{base}/restore", json=order).status_code == 422


async def test_rest_never_shows_the_secret_of_a_refused_restore() -> None:
    one = await _write("v1")
    two = await _write("v2", after=one)
    await _change_revision(one, body=f"Authorization: Bearer {SECRET}", body_hash="0" * 64)
    order = {"revision_id": str(one.revision_id), "expected_revision": str(two.revision_id)}
    refused = _client(TenantRole.TENANT_ADMIN).post("/api/v1/kb/entry/restore", json=order)
    assert refused.status_code == 422
    assert SECRET not in refused.text
    audit = await _audit_text()
    assert "kb.restore" in audit
    assert SECRET not in audit


@pytest.mark.parametrize("stale", [False, True])
async def test_rest_hides_a_slug_that_is_a_secret_in_the_audit_rows(stale: bool) -> None:
    """An entry from before the secret check can have such a slug; also hide it on a 409."""
    one = await _write("v1")
    two = await _write("v2", after=one)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(Document).where(Document.id == one.id).values(source_id=SECRET_SLUG)
        )
    base = f"/api/v1/kb/{SECRET_SLUG}"
    admin = _client(TenantRole.TENANT_ADMIN)
    assert admin.get(f"{base}/revisions").status_code == 200
    expected = one if stale else two
    order = {"revision_id": str(one.revision_id), "expected_revision": str(expected.revision_id)}
    refused = admin.post(f"{base}/restore", json=order)
    assert refused.status_code == (409 if stale else 422)
    audit = await _audit_text()
    assert "kb.restore" in audit
    assert SECRET_SLUG not in audit
    assert "[REDACTED:secret_detected]" in audit
