# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for the event_source admin UI (#2880).

Harness mirrors :mod:`tests.test_ui_conventions_write` (a real RSA-signed
``tenant_admin`` JWT lifted through the BFF session so
``resolve_operator_or_403`` passes). Covers the list render, the RBAC +
CSRF gates on writes, create (incl. Vault secret custody through the
reused REST handler), pause-via-edit, and soft-delete.
"""

from __future__ import annotations

import asyncio
import re
import uuid
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Self

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from pydantic import model_validator

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import EventSource as EventSourceORM
from meho_backplane.db.models import Tenant
from meho_backplane.event_source.schemas import EventSourceCreate, EventSourceUpdate
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME, UISessionMiddleware
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.auth.flow import clear_discovery_cache, reset_verifier_store_for_testing
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    CSRFMiddleware,
    mint_csrf_token,
)
from meho_backplane.ui.paths import static_root_dir
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.routes.event_source.routes import (
    _CORRECT_FIELDS_BANNER,
    _split_field_errors,
    _validation_banner,
)
from meho_backplane.ui.templating import reset_templating_for_testing

from ._oidc_jwt_helpers import make_rsa_keypair, mint_token, mock_discovery_and_jwks, public_jwks
from ._ui_role_helpers import allow_ui_operator_role


@pytest.fixture(autouse=True)
def _ui_operator_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """The console pages under test sit behind the ``operator`` role check."""
    allow_ui_operator_role(monkeypatch)


_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OPERATOR_SUB = "op-alice"


@pytest.fixture(autouse=True)
def _bff_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "test-client-secret")
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()
    yield
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(UISessionMiddleware)
    app.mount(
        "/ui/static",
        StaticFiles(directory=str(static_root_dir()), check_dir=False),
        name="ui_static",
    )
    app.include_router(build_ui_auth_router())
    app.include_router(build_ui_router())
    return app


def _seed_tenant(tenant_id: uuid.UUID = _TENANT_A) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=tenant_id, slug="tenant-a", name="Tenant A"))

    asyncio.run(_do())


def _seed_event_source(
    *, slug: str, status: str = "active", tenant_id: uuid.UUID = _TENANT_A
) -> None:
    now = datetime.now(UTC)

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                EventSourceORM(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    name=f"src {slug}",
                    slug=slug,
                    kind="alertmanager",
                    auth_strategy="hmac-sha256",
                    secret_ref=None,
                    status=status,
                    extras={},
                    created_by_sub=_OPERATOR_SUB,
                    created_at=now,
                    updated_at=now,
                )
            )

    asyncio.run(_do())


def _get_row(slug: str) -> EventSourceORM | None:
    async def _do() -> EventSourceORM | None:
        from sqlalchemy import select

        async with get_sessionmaker()() as session:
            stmt = select(EventSourceORM).where(EventSourceORM.slug == slug)
            return (await session.execute(stmt)).scalar_one_or_none()

    return asyncio.run(_do())


def _seed_session(tenant_id: uuid.UUID, access_token: str) -> uuid.UUID:
    async def _do() -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=_OPERATOR_SUB,
                tenant_id=tenant_id,
                access_token=access_token,
                refresh_token="refresh-token-plaintext",
                lifetime=timedelta(hours=1),
            )
            return decrypted.id

    return asyncio.run(_do())


def _role_session(role: TenantRole) -> tuple[uuid.UUID, dict[str, Any]]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        keypair = make_rsa_keypair("ui-event-source-test-kid")
    jwks = public_jwks(keypair)
    token = mint_token(keypair, sub=_OPERATOR_SUB, tenant_id=str(_TENANT_A), tenant_role=role.value)
    return _seed_session(_TENANT_A, token), jwks


def _client(session_id: uuid.UUID, jwks: dict[str, Any]) -> tuple[TestClient, respx.MockRouter]:
    mock = respx.mock(assert_all_called=False)
    mock.start()
    mock_discovery_and_jwks(mock, jwks)
    client = TestClient(_build_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    return client, mock


def _csrf(session_id: uuid.UUID) -> dict[str, Any]:
    token = mint_csrf_token(str(session_id))
    return {"headers": {CSRF_HEADER_NAME: token}, "cookies": {CSRF_COOKIE_NAME: token}}


def test_list_page_renders_with_new_button_for_admin() -> None:
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.get("/ui/event-sources")
    finally:
        mock.stop()
    assert resp.status_code == 200, resp.text
    assert "Event Sources" in resp.text
    assert "prod-am" in resp.text
    assert "New event source" in resp.text


def test_list_edit_link_targets_the_event_source() -> None:
    """The Edit link points at the source, with the slug still url-encoded.

    A regression guard for the same fault as the KB View link: the converted
    href was written as a quoted string holding ``{{ item.slug | urlencode }}``,
    which the template rendered literally. The slug must survive the
    conversion *and* stay encoded, so a slug needing encoding is used here.

    Found by the visible label so another anchor cannot satisfy it.
    """
    _seed_tenant()
    _seed_event_source(slug="prod am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.get("/ui/event-sources")
    finally:
        mock.stop()

    assert resp.status_code == 200, resp.text
    body = resp.text
    edit_links = re.findall(r'<a\b[^>]*href="([^"]*)"[^>]*>\s*Edit\s*</a>', body)
    assert edit_links, "no anchor labelled Edit in the event-source list"
    assert edit_links == ["/ui/event-sources/prod%20am/edit"], edit_links
    assert "{{" not in body, "a Jinja expression reached the rendered page"


def test_list_operator_hides_write_affordances() -> None:
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.OPERATOR)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.get("/ui/event-sources")
    finally:
        mock.stop()
    assert resp.status_code == 200
    assert "New event source" not in resp.text


def _form_markup(body: str) -> str:
    """Return just the `<form>` element from a rendered page.

    ``form.html`` extends ``base.html``, so the response carries the
    whole app shell -- which contributes its own ``w-full`` and
    ``disabled`` occurrences. Counting page-wide would couple these
    assertions to unrelated nav markup, so scope them to the form.
    """
    start = body.index('<form method="post"')
    return body[start : body.index("</form>", start)]


def _named_control_tag(body: str, needle: str) -> str:
    """Return the opening tag of the control matched by *needle*."""
    at = body.index(needle)
    return body[body.rindex("<", 0, at) : body.index(">", at)]


def test_new_form_renders_editable_fields() -> None:
    """The New page renders the form with the v5 markup (#383).

    The suite covered the list, the POST paths, CSRF and RBAC but never
    rendered this page, so the template's markup was unguarded.
    """
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.get("/ui/event-sources/new")
    finally:
        mock.stop()
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert "New event source" in body
    # #383: daisyUI v5 removed `form-control` / `label-text` (zero
    # compiled rules), collapsing every label onto its control.
    assert "form-control" not in body
    assert "label-text" not in body
    # Seven controls render per page; Name and Slug have separate
    # create/edit variants in the template but only one shows at a time.
    form = _form_markup(body)
    assert form.count("w-full") == 7
    assert "grid gap-3 md:grid-cols-3" in form
    # The plain-POST CSRF field is this form's only CSRF mechanism.
    assert 'name="csrf_token"' in body
    # mode == "create": the natural keys are editable.
    assert "disabled" not in _named_control_tag(body, 'name="name"')
    assert "disabled" not in _named_control_tag(body, 'name="slug"')


def test_edit_form_renders_immutable_keys_disabled() -> None:
    """The Edit page renders the same template with its mode branches (#383).

    Both pages render ``form.html``; the difference is that ``mode ==
    "edit"`` swaps Name and Slug for disabled inputs, so that branch is
    what this pins alongside the markup guard.
    """
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.get("/ui/event-sources/prod-am/edit")
    finally:
        mock.stop()
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert "Edit event source" in body
    assert "form-control" not in body
    assert "label-text" not in body
    form = _form_markup(body)
    assert form.count("w-full") == 7
    assert 'name="csrf_token"' in form
    # mode == "edit": Name and Slug are immutable, so they render as
    # disabled inputs that drop their `name` attribute entirely -- which
    # is also why they are never submitted.
    assert form.count("disabled") == 2
    assert 'name="slug"' not in form
    assert 'name="name"' not in form


def test_create_persists_and_redirects_with_secret_custody(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    async def _rec(operator: object, secret_ref: str, secret: object) -> None:
        calls.append((secret_ref, secret.get_secret_value()))  # type: ignore[attr-defined]

    monkeypatch.setattr("meho_backplane.api.v1.event_source.store_event_source_secret", _rec)
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "Prod Alertmanager",
                "slug": "prod-am",
                "kind": "alertmanager",
                "auth_strategy": "hmac-sha256",
                "status": "active",
                "extras": "",
                "secret": "hmac-signing-key",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"] == "/ui/event-sources"
    row = _get_row("prod-am")
    assert row is not None
    assert row.secret_ref == f"tenants/{_TENANT_A}/event-sources/prod-am"
    assert calls == [(f"tenants/{_TENANT_A}/event-sources/prod-am", "hmac-signing-key")]


def test_create_duplicate_slug_rerenders_error_no_redirect() -> None:
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "Another",
                "slug": "prod-am",
                "kind": "grafana",
                "auth_strategy": "basic",
                "status": "active",
                "extras": "",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    assert "location" not in resp.headers
    assert "data-write-error" in resp.text


def test_new_form_renders_clean_with_no_field_errors() -> None:
    """The New page renders when nothing has failed yet (#384).

    The `error_for` / `error_class` macros read `errors` from the render
    context, so a context that omits it raises `UndefinedError` and 500s
    the page *before* any validation runs. The edit-mode test alone would
    not have caught a create-only regression, so both GETs are pinned.
    """
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.get("/ui/event-sources/new")
    finally:
        mock.stop()
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert "New event source" in body
    # A clean render carries neither the banner nor any field error.
    assert "data-write-error" not in body
    assert "data-error-for" not in body


def test_new_form_slug_hint_is_in_plain_words() -> None:
    """Create mode explains the slug the way edit mode does.

    The create hint said "Globally unique; immutable after creation"; edit
    mode already said it in plain words. Create is the last moment the
    operator can still pick the slug, so it is the hint that matters most.
    """
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.get("/ui/event-sources/new")
    finally:
        mock.stop()
    assert resp.status_code == 200, resp.text
    # The hint wraps across template lines; compare with whitespace collapsed.
    form = " ".join(_form_markup(resp.text).split())
    assert "immutable" not in form.lower()
    assert "Globally unique" not in form
    assert "No other event source may use it." in form
    assert "other systems use it in the address they send events to" in form
    assert "You cannot change the name later." in form


def test_create_bad_extras_json_names_the_extras_field() -> None:
    """Malformed Extras JSON is attributed to Extras, not just the banner (#384)."""
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "Broken Extras",
                "slug": "broken-extras",
                "kind": "grafana",
                "auth_strategy": "basic",
                "status": "active",
                "extras": "{not json",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    assert "location" not in resp.headers
    body = resp.text
    assert 'data-error-for="extras"' in body
    # The operator's input survives the re-render -- retyping a rejected
    # JSON blob because the form cleared it is its own failure mode.
    assert "{not json" in body
    # The page-level banner still fires so the failure is visible above
    # the fold, but it no longer carries the whole message alone.
    assert "data-write-error" in body


def test_create_bad_enum_names_the_offending_select() -> None:
    """A value outside a closed enum is attributed to that select (#384)."""
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "Bad Kind",
                "slug": "bad-kind",
                "kind": "not-a-real-kind",
                "auth_strategy": "basic",
                "status": "active",
                "extras": "",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    body = resp.text
    assert 'data-error-for="kind"' in body
    # Only the offending field is flagged.
    assert 'data-error-for="auth_strategy"' not in body
    assert 'data-error-for="status"' not in body


def test_create_slug_pattern_violation_names_the_slug_field() -> None:
    """A Pydantic rejection lands on the field its ``loc`` names (#384).

    ``EventSourceCreate.slug`` carries a regex constraint, so this is the
    path through ``_field_errors_from_validation`` -- distinct from the
    enum/JSON coercion that runs before the model is built.
    """
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "Bad Slug",
                "slug": "Not A Valid Slug",
                "kind": "grafana",
                "auth_strategy": "basic",
                "status": "active",
                "extras": "",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    body = resp.text
    assert 'data-error-for="slug"' in body
    assert 'data-error-for="name"' not in body


class _CreateWithModelError(EventSourceCreate):
    """A create model with a model-level check, which Pydantic reports with no ``loc``."""

    @model_validator(mode="after")
    def _refuse(self) -> Self:
        raise ValueError("test model error")


class _UpdateWithModelError(EventSourceUpdate):
    """An update model with a model-level check, which Pydantic reports with no ``loc``."""

    @model_validator(mode="after")
    def _refuse(self) -> Self:
        raise ValueError("test model error")


def test_create_error_with_no_form_field_reaches_the_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model-level error is shown, not dropped.

    Its ``loc`` is empty, so it has no ``error_for`` slot on the form. Before
    the fix the page said "correct the highlighted fields" and highlighted
    nothing.
    """
    monkeypatch.setattr(
        "meho_backplane.ui.routes.event_source.routes.EventSourceCreate", _CreateWithModelError
    )
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "Model Error",
                "slug": "model-error",
                "kind": "grafana",
                "auth_strategy": "basic",
                "status": "active",
                "extras": "",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    body = resp.text
    assert "data-write-error" in body
    assert "test model error" in body
    assert "highlighted fields" not in body
    assert "data-error-for" not in body
    assert _get_row("model-error") is None


def test_edit_error_with_no_form_field_reaches_the_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edit path shows a model-level error in the banner too."""
    monkeypatch.setattr(
        "meho_backplane.ui.routes.event_source.routes.EventSourceUpdate", _UpdateWithModelError
    )
    _seed_tenant()
    _seed_event_source(slug="prod-am", status="active")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources/prod-am/edit",
            data={
                "kind": "alertmanager",
                "auth_strategy": "hmac-sha256",
                "status": "paused",
                "extras": "",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    body = resp.text
    assert "data-write-error" in body
    assert "test model error" in body
    assert "highlighted fields" not in body
    assert "data-error-for" not in body
    row = _get_row("prod-am")
    assert row is not None and row.status == "active"


def test_split_places_form_fields_and_banners_the_rest() -> None:
    """A field the form has is highlighted; any other key goes to the banner."""
    placed, unplaced = _split_field_errors({"slug": "x", "__root__": "y"})
    assert placed == {"slug": "x"}
    assert unplaced == ["y"]
    banner = _validation_banner(placed, unplaced)
    assert "y" in banner
    assert "highlighted fields" in banner


def test_validation_banner_wording_follows_what_is_highlighted() -> None:
    """The banner points at highlighted fields only when there are some."""
    assert _validation_banner({"slug": "x"}, []) == _CORRECT_FIELDS_BANNER
    only_unplaced = _validation_banner({}, ["first", "second"])
    assert only_unplaced == "Could not save the event source: first; second"
    assert "highlighted" not in only_unplaced


def test_create_blank_secret_names_the_secret_field() -> None:
    """A secret of only spaces is refused on the form, and no source is made."""
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "Blank",
                "slug": "blank-secret",
                "kind": "grafana",
                "auth_strategy": "basic",
                "status": "active",
                "extras": "",
                "secret": "   ",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    assert 'data-error-for="secret"' in resp.text
    assert _get_row("blank-secret") is None


def test_edit_blank_secret_names_the_secret_field() -> None:
    _seed_tenant()
    _seed_event_source(slug="prod-am", status="active")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources/prod-am/edit",
            data={
                "kind": "alertmanager",
                "auth_strategy": "hmac-sha256",
                "status": "active",
                "extras": "",
                "secret": "   ",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    assert 'data-error-for="secret"' in resp.text


def test_create_conflict_names_both_uniqueness_fields() -> None:
    """A 409 flags Name and Slug -- the API cannot tell which collided (#384).

    ``create_event_source`` raises one ``IntegrityError``-backed 409
    covering the per-tenant ``name`` and the global ``slug`` constraints,
    so attributing it to ``slug`` alone would be a guess.
    """
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "Another",
                "slug": "prod-am",
                "kind": "grafana",
                "auth_strategy": "basic",
                "status": "active",
                "extras": "",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 200
    body = resp.text
    assert 'data-error-for="slug"' in body
    assert 'data-error-for="name"' in body
    assert "data-write-error" in body


def test_edit_form_explains_the_immutable_fields() -> None:
    """Edit mode says *why* Name and Slug are greyed out (#384)."""
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.get("/ui/event-sources/prod-am/edit")
    finally:
        mock.stop()
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert 'aria-describedby="event-source-name-immutable"' in body
    assert 'aria-describedby="event-source-slug-immutable"' in body
    assert 'id="event-source-name-immutable"' in body
    assert 'id="event-source-slug-immutable"' in body


def test_create_non_admin_gets_403() -> None:
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.OPERATOR)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "N",
                "slug": "s",
                "kind": "alertmanager",
                "auth_strategy": "hmac-sha256",
                "status": "active",
                "extras": "",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 403
    assert _get_row("s") is None


def test_create_missing_csrf_blocked() -> None:
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources",
            data={
                "name": "N",
                "slug": "s",
                "kind": "alertmanager",
                "auth_strategy": "hmac-sha256",
                "status": "active",
                "extras": "",
                "secret": "",
            },
        )
    finally:
        mock.stop()
    assert resp.status_code == 403


def test_edit_pauses_source() -> None:
    _seed_tenant()
    _seed_event_source(slug="prod-am", status="active")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post(
            "/ui/event-sources/prod-am/edit",
            data={
                "kind": "alertmanager",
                "auth_strategy": "hmac-sha256",
                "status": "paused",
                "extras": "",
                "secret": "",
            },
            **_csrf(session_id),
        )
    finally:
        mock.stop()
    assert resp.status_code == 303
    row = _get_row("prod-am")
    assert row is not None and row.status == "paused"


def test_delete_soft_removes_source() -> None:
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        resp = client.post("/ui/event-sources/prod-am/delete", **_csrf(session_id))
    finally:
        mock.stop()
    assert resp.status_code == 303
    row = _get_row("prod-am")
    assert row is not None and row.deleted_at is not None


def _hidden_fields(form: str) -> dict[str, str]:
    """Return the hidden fields that a rendered form posts."""
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))


def _form_with_action(body: str, action: str) -> str:
    start = body.index(f'<form method="post" action="{action}"')
    return body[start : body.index("</form>", start)]


def test_new_form_posts_as_a_plain_form_with_the_fields_it_renders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _store(operator: object, secret_ref: str, secret: object) -> None:
        return None

    monkeypatch.setattr("meho_backplane.api.v1.event_source.store_event_source_secret", _store)
    _seed_tenant()
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        page = client.get("/ui/event-sources/new")
        hidden = _hidden_fields(_form_markup(page.text))
        resp = client.post(
            "/ui/event-sources",
            data={
                **hidden,
                "name": "Prod Alertmanager",
                "slug": "prod-am",
                "kind": "alertmanager",
                "auth_strategy": "hmac-sha256",
                "status": "active",
                "extras": "",
                "secret": "hmac-signing-key",
            },
            cookies={CSRF_COOKIE_NAME: hidden["csrf_token"]},
        )
    finally:
        mock.stop()
    assert hidden["meho_tenant"] == str(_TENANT_A)
    assert resp.status_code == 303, resp.text
    assert _get_row("prod-am") is not None


def test_delete_form_posts_as_a_plain_form_with_the_fields_it_renders() -> None:
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        page = client.get("/ui/event-sources")
        hidden = _hidden_fields(_form_with_action(page.text, "/ui/event-sources/prod-am/delete"))
        resp = client.post(
            "/ui/event-sources/prod-am/delete",
            data=hidden,
            cookies={CSRF_COOKIE_NAME: hidden["csrf_token"]},
        )
    finally:
        mock.stop()
    assert hidden["meho_tenant"] == str(_TENANT_A)
    assert resp.status_code == 303, resp.text
    row = _get_row("prod-am")
    assert row is not None and row.deleted_at is not None


def test_delete_form_without_the_page_tenant_field_is_refused_and_deletes_nothing() -> None:
    _seed_tenant()
    _seed_event_source(slug="prod-am")
    session_id, jwks = _role_session(TenantRole.TENANT_ADMIN)
    client, mock = _client(session_id, jwks)
    try:
        page = client.get("/ui/event-sources")
        hidden = _hidden_fields(_form_with_action(page.text, "/ui/event-sources/prod-am/delete"))
        without = {name: value for name, value in hidden.items() if name != "meho_tenant"}
        refused = client.post(
            "/ui/event-sources/prod-am/delete",
            data=without,
            cookies={CSRF_COOKIE_NAME: hidden["csrf_token"]},
        )
        row_after = _get_row("prod-am")
        resp = client.post(
            "/ui/event-sources/prod-am/delete",
            data=hidden,
            cookies={CSRF_COOKIE_NAME: hidden["csrf_token"]},
        )
    finally:
        mock.stop()
    assert "meho_tenant" in hidden
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "The tenant changed. Reload the page."
    assert row_after is not None and row_after.deleted_at is None
    assert resp.status_code == 303, resp.text
    row = _get_row("prod-am")
    assert row is not None and row.deleted_at is not None
