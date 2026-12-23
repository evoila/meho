# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The target form shows the extra settings and the default port a connector declares.

Covers: the fragment for a product with a required and an optional setting, the
declared port (filled, kept when typed, replaced when it was only the old
default), the 422 for a missing required setting with the typed values kept,
storing ``extras`` on create, showing and changing stored ``extras`` on edit,
a product with two declared classes (the choice and ``preferred_impl_id``), a
product with no declaration, and the role gate.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.postgres.query_guard import (
    ALLOW_SUPERUSER_QUERY_EXTRA,
    _allows_superuser,
)
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult
from meho_backplane.connectors.target_form import TargetField
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.ui.routes.connectors import forms as forms_module

from .test_ui_connectors_forms import (  # noqa: F401  (the autouse fixture)
    _OP_ADMIN,
    _OP_OPERATOR,
    _PRODUCT,
    _TENANT_A,
    _TENANT_B,
    _bff_env,
    _client_with_role,
    _form_headers,
    _load_target,
    _seed_target,
    _seed_tenant,
)

_FIELDS = "/ui/connectors/target-form/create/fields"


class _Base(Connector):
    version = "1.0"
    supported_version_range = None

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        raise NotImplementedError  # pragma: no cover

    async def probe(self, target: Any) -> Any:
        raise NotImplementedError  # pragma: no cover

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:
        raise NotImplementedError  # pragma: no cover


class _Plain(_Base):
    product = _PRODUCT
    impl_id = _PRODUCT


class _Declared(_Base):
    product = "declprod"
    impl_id = "declprod"
    summary = "Reads the Declared service."
    default_port = 8123
    target_fields = (
        TargetField(
            key="tenant_code", label="Tenant code", help="Given by the vendor.", required=True
        ),
        TargetField(key="site", label="Site name"),
        TargetField(key="retries", label="Retries", kind="number"),
        TargetField(key="mode", label="Mode", kind="choice", choices=("fast", "safe")),
        TargetField(key="verify", label="Check the certificate", kind="boolean", default=True),
    )


class _TwoA(_Base):
    product = "twoprod"
    impl_id = "twoprod-a"
    default_port = 1111
    target_fields = (TargetField(key="a_field", label="Setting of A", required=True),)


class _TwoB(_Base):
    product = "twoprod"
    impl_id = "twoprod-b"
    default_port = 2222
    target_fields = (TargetField(key="b_field", label="Setting of B"),)


class _PgLike(_Base):
    product = "pglike"
    impl_id = "pglike"
    target_fields = (
        TargetField(
            key=ALLOW_SUPERUSER_QUERY_EXTRA,
            label="Allow queries as a superuser login",
            kind="boolean",
            default=False,
        ),
    )


class _ChoiceLike(_Base):
    product = "choicelike"
    impl_id = "choicelike"
    target_fields = (
        TargetField(
            key="scheme",
            label="Scheme",
            kind="choice",
            choices=("http", "https"),
            default="http",
        ),
    )


class _VaultLike(_Base):
    product = "vaultlike"
    impl_id = "vaultlike"
    target_fields = (
        TargetField(key="vault_role", label="Login role"),
        TargetField(key="vault_mount", label="Login mount"),
    )


class _RequiredBool(_Base):
    product = "reqbool"
    impl_id = "reqbool"
    target_fields = (
        TargetField(
            key="strict",
            label="Strict mode",
            help="Must be chosen.",
            required=True,
            kind="boolean",
        ),
        TargetField(
            key="verify",
            label="Verify",
            required=False,
            kind="boolean",
            default=True,
        ),
    )


@pytest.fixture(autouse=True)
def _registry() -> Iterator[None]:
    clear_registry()
    register_connector_v2(product=_PRODUCT, version="1.0", impl_id=_PRODUCT, cls=_Plain)
    register_connector_v2(product="declprod", version="1.0", impl_id="declprod", cls=_Declared)
    register_connector_v2(product="twoprod", version="1.0", impl_id="twoprod-a", cls=_TwoA)
    register_connector_v2(product="twoprod", version="1.0", impl_id="twoprod-b", cls=_TwoB)
    register_connector_v2(product="pglike", version="1.0", impl_id="pglike", cls=_PgLike)
    register_connector_v2(
        product="choicelike", version="1.0", impl_id="choicelike", cls=_ChoiceLike
    )
    register_connector_v2(product="vaultlike", version="1.0", impl_id="vaultlike", cls=_VaultLike)
    register_connector_v2(product="reqbool", version="1.0", impl_id="reqbool", cls=_RequiredBool)
    yield
    clear_registry()


def _admin() -> Any:
    _seed_tenant(_TENANT_A, "tenant-a")
    return _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )


def _create_data(**extra: str) -> dict[str, str]:
    return {
        "name": "t1",
        "product": "declprod",
        "host": "h.example.test",
        "auth_model": "shared_service_account",
        **extra,
    }


def test_fragment_shows_summary_fields_and_required_mark() -> None:
    client, mock, _csrf = _admin()
    try:
        response = client.get(_FIELDS, params={"product": "declprod"})
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    assert "Reads the Declared service." in body
    assert 'name="extra__tenant_code"' in body
    assert "Given by the vendor." in body
    assert 'name="extra__site"' in body
    # The required one has the mark and the attribute; the optional one does not.
    assert body.count("required") >= 1
    assert "(optional)" in body
    assert 'name="extra__verify"' in body
    assert "checked" in body  # the declared default of the boolean
    assert 'name="declared_port" value="8123"' in body


def test_fragment_fills_an_empty_port_and_keeps_a_typed_one() -> None:
    client, mock, _csrf = _admin()
    try:
        empty = client.get(_FIELDS, params={"product": "declprod"})
        typed = client.get(_FIELDS, params={"product": "declprod", "port": "9999"})
        old_default = client.get(
            _FIELDS,
            params={"product": "declprod", "port": "1111", "declared_port": "1111"},
        )
    finally:
        mock.stop()
    assert 'hx-swap-oob="outerHTML"' in empty.text and 'value="8123"' in empty.text
    assert 'value="9999"' in typed.text and 'value="8123"' not in typed.text.split("<label id")[1]
    assert 'value="8123"' in old_default.text.split("<label id")[1]


def test_fragment_for_a_product_with_no_declaration_is_empty() -> None:
    client, mock, _csrf = _admin()
    try:
        response = client.get(_FIELDS, params={"product": _PRODUCT})
        unknown = client.get(_FIELDS, params={"product": "nothing"})
    finally:
        mock.stop()
    assert response.status_code == 200 and response.text.strip() == ""
    assert unknown.status_code == 200 and unknown.text.strip() == ""


def test_fragment_needs_a_tenant_admin() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock, _csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    try:
        response = client.get(_FIELDS, params={"product": "declprod"})
    finally:
        mock.stop()
    assert response.status_code == 403


def test_create_stores_the_declared_values_in_extras() -> None:
    client, mock, csrf = _admin()
    try:
        response = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(
                extra__tenant_code=" acme ",
                extra__site="",
                extra__retries="3",
                extra__mode="safe",
                extra__verify=["false", "true"],
            ),
        )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    row = _load_target(_TENANT_A, "t1")
    assert row is not None
    assert row.extras == {"tenant_code": "acme", "retries": 3, "mode": "safe", "verify": True}
    assert row.preferred_impl_id is None


def test_create_without_a_required_setting_is_422_and_keeps_typed_values() -> None:
    client, mock, csrf = _admin()
    try:
        response = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(extra__tenant_code="  ", extra__site="north", port="8443"),
        )
    finally:
        mock.stop()
    assert response.status_code == 422
    body = response.text
    assert 'data-error-for="extra__tenant_code"' in body
    assert "This setting is required." in body
    assert 'value="north"' in body
    assert 'value="8443"' in body
    assert _load_target(_TENANT_A, "t1") is None


def test_create_with_a_bad_number_or_choice_is_422() -> None:
    client, mock, csrf = _admin()
    try:
        response = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(extra__tenant_code="x", extra__retries="many", extra__mode="wild"),
        )
    finally:
        mock.stop()
    assert response.status_code == 422
    assert "Enter a whole number." in response.text
    assert "Pick one of the listed values." in response.text


def test_edit_modal_shows_the_stored_extras() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(
        tenant_id=_TENANT_A,
        name="e1",
        product="declprod",
        extras={"tenant_code": "acme", "site": "north", "verify": False, "other": "keep"},
    )
    client, mock, _csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.get("/ui/connectors/target/e1/edit")
    finally:
        mock.stop()
    assert response.status_code == 200, response.text
    body = response.text
    assert 'name="extra__tenant_code"' in body and 'value="acme"' in body
    assert 'value="north"' in body
    assert "Reads the Declared service." in body
    # The stored False beats the declared default True: the box is not checked.
    box = body.split('name="extra__verify"')[2]
    assert "checked" not in box.split("/>")[0]


def test_edit_submit_changes_declared_values_and_keeps_other_extras() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(
        tenant_id=_TENANT_A,
        name="e1",
        product="declprod",
        extras={"tenant_code": "acme", "site": "north", "other": "keep"},
    )
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.patch(
            "/ui/connectors/target/e1",
            headers=_form_headers(csrf),
            data={
                "product": "declprod",
                "host": "h.example.test",
                "auth_model": "shared_service_account",
                "extra__tenant_code": "beta",
                "extra__site": "",
            },
        )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    row = _load_target(_TENANT_A, "e1")
    assert row is not None
    assert row.extras == {"tenant_code": "beta", "other": "keep", "verify": False}


def test_two_classes_ask_which_one_and_store_preferred_impl_id() -> None:
    client, mock, csrf = _admin()
    try:
        fragment = client.get(
            _FIELDS,
            params={"product": "twoprod", "preferred_impl_id": "twoprod-b"},
        )
        missing = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(product="twoprod", extra__b_field="x"),
        )
        done = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(product="twoprod", preferred_impl_id="twoprod-b", extra__b_field="x"),
        )
    finally:
        mock.stop()
    assert 'name="preferred_impl_id"' in fragment.text
    assert "twoprod-a" in fragment.text and "twoprod-b" in fragment.text
    # The chosen class decides the settings and the port.
    assert 'name="extra__b_field"' in fragment.text
    assert 'name="extra__a_field"' not in fragment.text
    assert 'value="2222"' in fragment.text
    assert missing.status_code == 422
    assert "Pick one of the listed connectors." in missing.text
    assert done.status_code == 204, done.text
    row = _load_target(_TENANT_A, "t1")
    assert row is not None
    assert row.preferred_impl_id == "twoprod-b"
    assert row.extras == {"b_field": "x"}


def test_a_product_with_no_declaration_creates_as_before() -> None:
    client, mock, csrf = _admin()
    try:
        modal = client.get("/ui/connectors/create")
        response = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(product=_PRODUCT, extra__stray="ignored"),
        )
    finally:
        mock.stop()
    assert 'id="target-declared-fields"' in modal.text
    assert "extra__" not in modal.text
    assert response.status_code == 204, response.text
    row = _load_target(_TENANT_A, "t1")
    assert row is not None
    assert row.extras == {}


def _create_twoprod(client: Any, csrf: str, impl: str, b_field: str = "kept") -> None:
    response = client.post(
        "/ui/connectors/create",
        headers=_form_headers(csrf),
        data=_create_data(product="twoprod", preferred_impl_id=impl, extra__b_field=b_field),
    )
    assert response.status_code == 204, response.text


def _edit_data(impl: str, b_field: str) -> dict[str, str]:
    return {
        "product": "twoprod",
        "host": "h.example.test",
        "auth_model": "shared_service_account",
        "preferred_impl_id": impl,
        "extra__b_field": b_field,
    }


def _input_value(body: str, name: str) -> str:
    rest = body.split(f'name="{name}"', 1)[1].split("/>", 1)[0]
    return rest.split('value="', 1)[1].split('"', 1)[0]


def test_class_select_sends_only_the_product_class_and_port() -> None:
    client, mock, _csrf = _admin()
    try:
        fragment = client.get(_FIELDS, params={"product": "twoprod"})
    finally:
        mock.stop()
    select = fragment.text.split('name="preferred_impl_id"', 1)[1].split(">", 1)[0]
    include = select.split('hx-include="', 1)[1].split('"', 1)[0]
    params = select.split('hx-params="', 1)[1].split('"', 1)[0]
    # Only the target form: the product filter of the list page has the same name.
    assert include == "closest form"
    assert params.split(",") == ["product", "preferred_impl_id", "port", "declared_port"]


def test_edit_switch_away_and_back_keeps_the_stored_setting() -> None:
    client, mock, csrf = _admin()
    fields = "/ui/connectors/target-form/edit/t1/fields"
    try:
        _create_twoprod(client, csrf, "twoprod-b")
        modal = client.get("/ui/connectors/target/t1/edit")
        away = client.get(fields, params={"product": "twoprod", "preferred_impl_id": "twoprod-a"})
        other = client.get(fields, params={"product": "declprod"})
        back = client.get(fields, params={"product": "twoprod", "preferred_impl_id": "twoprod-b"})
        typed = client.get(
            fields,
            params={
                "product": "twoprod",
                "preferred_impl_id": "twoprod-b",
                "extra__b_field": "typed",
            },
        )
        saved = client.patch(
            "/ui/connectors/target/t1",
            headers=_form_headers(csrf),
            data=_edit_data("twoprod-b-1.0", _input_value(back.text, "extra__b_field")),
        )
        unknown = client.get(
            "/ui/connectors/target-form/edit/nope/fields", params={"product": "twoprod"}
        )
    finally:
        mock.stop()
    assert f'hx-get="{fields}"' in modal.text
    assert 'name="extra__b_field"' not in away.text
    assert 'name="extra__b_field"' not in other.text
    assert _input_value(back.text, "extra__b_field") == "kept"
    assert _input_value(typed.text, "extra__b_field") == "typed"
    assert saved.status_code == 204, saved.text
    row = _load_target(_TENANT_A, "t1")
    assert row is not None
    assert row.extras == {"b_field": "kept"}
    assert unknown.status_code == 404


def test_a_stored_versioned_class_id_stays_selected_and_saved() -> None:
    client, mock, csrf = _admin()
    try:
        _create_twoprod(client, csrf, "twoprod-b-1.0")
        modal = client.get("/ui/connectors/target/t1/edit")
        saved = client.patch(
            "/ui/connectors/target/t1",
            headers=_form_headers(csrf),
            data=_edit_data("twoprod-b-1.0", "kept"),
        )
    finally:
        mock.stop()
    assert '<option value="twoprod-b-1.0" selected>' in " ".join(modal.text.split())
    assert '<option value="twoprod-a-1.0" >' in " ".join(modal.text.split())
    assert saved.status_code == 204, saved.text
    row = _load_target(_TENANT_A, "t1")
    assert row is not None
    assert row.preferred_impl_id == "twoprod-b-1.0"


def test_a_typed_port_equal_to_the_declared_port_stays() -> None:
    client, mock, _csrf = _admin()
    try:
        modal = client.get("/ui/connectors/create")
        # The person typed 1111 while class A (port 1111) was picked: typing
        # cleared ``declared_port``, so the browser sends it empty.
        switched = client.get(
            _FIELDS,
            params={
                "product": "twoprod",
                "preferred_impl_id": "twoprod-b",
                "port": "1111",
                "declared_port": "",
            },
        )
    finally:
        mock.stop()
    port_input = modal.text.split('name="port"', 1)[1].split("/>", 1)[0]
    assert "oninput=" in port_input and "declared_port" in port_input
    port_field = switched.text.split('<label id="target-port-field"', 1)[1]
    assert 'value="1111"' in port_field and 'value="2222"' not in port_field
    # The kept port is the person's own, so no declared port goes back.
    assert 'name="declared_port"' not in switched.text


def test_a_typed_port_equal_to_the_first_declared_port_stays_through_two_changes() -> None:
    client, mock, _csrf = _admin()
    try:
        # The person typed 1111 with no product picked, then picked the product.
        first = client.get(_FIELDS, params={"product": "twoprod", "port": "1111"})
        has_marker = 'name="declared_port"' in first.text
        sent_back = _input_value(first.text, "declared_port") if has_marker else ""
        second = client.get(
            _FIELDS,
            params={
                "product": "twoprod",
                "preferred_impl_id": "twoprod-b",
                "port": "1111",
                "declared_port": sent_back,
            },
        )
    finally:
        mock.stop()
    assert 'name="declared_port"' not in first.text
    port_field = second.text.split('<label id="target-port-field"', 1)[1]
    assert 'value="1111"' in port_field and 'value="2222"' not in port_field


def test_a_target_named_like_the_form_path_opens_its_page() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(
        tenant_id=_TENANT_A, name="target-fields", product="declprod", host="page.example.test"
    )
    client, mock, _csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        page = client.get("/ui/connectors/target/target-fields")
    finally:
        mock.stop()
    assert page.status_code == 200, page.text
    assert "page.example.test" in page.text


def test_postgres_superuser_checkbox_ignores_string_true_and_never_flips_to_bool() -> None:
    """Only stored boolean ``True`` checks the box; saving never flips ``"true"`` to ``True``."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(
        tenant_id=_TENANT_A,
        name="pg-str",
        product="pglike",
        extras={ALLOW_SUPERUSER_QUERY_EXTRA: "true"},
    )
    _seed_target(
        tenant_id=_TENANT_A,
        name="pg-bool",
        product="pglike",
        extras={ALLOW_SUPERUSER_QUERY_EXTRA: True},
    )
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        modal_str = client.get("/ui/connectors/target/pg-str/edit")
        modal_bool = client.get("/ui/connectors/target/pg-bool/edit")
        saved_str = client.patch(
            "/ui/connectors/target/pg-str",
            headers=_form_headers(csrf),
            data={
                "product": "pglike",
                "host": "pg.example.test",
                "auth_model": "shared_service_account",
                "notes": "updated note",
                f"extra__{ALLOW_SUPERUSER_QUERY_EXTRA}": "false",
            },
        )
        saved_bool = client.patch(
            "/ui/connectors/target/pg-bool",
            headers=_form_headers(csrf),
            data={
                "product": "pglike",
                "host": "pg.example.test",
                "auth_model": "shared_service_account",
                "notes": "updated note",
                f"extra__{ALLOW_SUPERUSER_QUERY_EXTRA}": ["false", "true"],
            },
        )
    finally:
        mock.stop()
    assert modal_str.status_code == 200
    checkbox_str = modal_str.text.split(f'name="extra__{ALLOW_SUPERUSER_QUERY_EXTRA}"')[2].split(
        "/>"
    )[0]
    assert "checked" not in checkbox_str
    checkbox_bool = modal_bool.text.split(f'name="extra__{ALLOW_SUPERUSER_QUERY_EXTRA}"')[2].split(
        "/>"
    )[0]
    assert "checked" in checkbox_bool
    assert saved_str.status_code == 204, saved_str.text
    row_str = _load_target(_TENANT_A, "pg-str")
    assert row_str is not None
    assert row_str.extras[ALLOW_SUPERUSER_QUERY_EXTRA] is not True
    assert not _allows_superuser(row_str)
    assert row_str.notes == "updated note"
    assert saved_bool.status_code == 204, saved_bool.text
    row_bool = _load_target(_TENANT_A, "pg-bool")
    assert row_bool is not None
    assert row_bool.extras[ALLOW_SUPERUSER_QUERY_EXTRA] is True
    assert _allows_superuser(row_bool)


def test_select_with_unrecognized_stored_value_stays_selected_and_preserved_on_save() -> None:
    """An unrecognized stored select value (e.g. ``HTTPS``) is kept selectable and never dropped."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(
        tenant_id=_TENANT_A,
        name="loki-upper",
        product="choicelike",
        extras={"scheme": "HTTPS"},
    )
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        modal = client.get("/ui/connectors/target/loki-upper/edit")
        saved_untouched = client.patch(
            "/ui/connectors/target/loki-upper",
            headers=_form_headers(csrf),
            data={
                "product": "choicelike",
                "host": "loki.example.test",
                "auth_model": "shared_service_account",
                "notes": "only note changed",
                "extra__scheme": "HTTPS",
            },
        )
        bad_port_rerender = client.patch(
            "/ui/connectors/target/loki-upper",
            headers=_form_headers(csrf),
            data={
                "product": "choicelike",
                "host": "loki.example.test",
                "port": "70000",
                "auth_model": "shared_service_account",
                "extra__scheme": "HTTPS",
            },
        )
        bad_new_choice = client.patch(
            "/ui/connectors/target/loki-upper",
            headers=_form_headers(csrf),
            data={
                "product": "choicelike",
                "host": "loki.example.test",
                "auth_model": "shared_service_account",
                "extra__scheme": "ftp",
            },
        )
    finally:
        mock.stop()
    assert modal.status_code == 200
    assert '<option value="HTTPS" selected>HTTPS</option>' in modal.text
    assert saved_untouched.status_code == 204, saved_untouched.text
    row = _load_target(_TENANT_A, "loki-upper")
    assert row is not None
    assert row.extras == {"scheme": "HTTPS"}
    assert row.notes == "only note changed"
    assert bad_port_rerender.status_code == 422
    assert '<option value="HTTPS" selected>HTTPS</option>' in bad_port_rerender.text
    assert bad_new_choice.status_code == 422
    assert "Pick one of the listed values." in bad_new_choice.text


@pytest.mark.parametrize("stored_role", ["", "   ", " my-role "])
def test_untouched_vault_role_empty_or_whitespace_is_not_treated_as_changed(
    stored_role: str,
) -> None:
    """A non-platform admin editing other fields does not trip the vault_role guard."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(
        tenant_id=_TENANT_A,
        name="vault-t",
        product="vaultlike",
        extras={"vault_role": stored_role},
    )
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        saved = client.patch(
            "/ui/connectors/target/vault-t",
            headers=_form_headers(csrf),
            data={
                "product": "vaultlike",
                "host": "vault.example.test",
                "auth_model": "shared_service_account",
                "notes": "updated note",
                "extra__vault_role": stored_role,
                "extra__vault_mount": "",
            },
        )
        changed = client.patch(
            "/ui/connectors/target/vault-t",
            headers=_form_headers(csrf),
            data={
                "product": "vaultlike",
                "host": "vault.example.test",
                "auth_model": "shared_service_account",
                "extra__vault_role": "hijacked-role",
                "extra__vault_mount": "",
            },
        )
    finally:
        mock.stop()
    assert saved.status_code == 204, saved.text
    row = _load_target(_TENANT_A, "vault-t")
    assert row is not None
    assert row.extras == {"vault_role": stored_role}
    assert row.notes == "updated note"
    assert changed.status_code == 403
    row_after = _load_target(_TENANT_A, "vault-t")
    assert row_after is not None
    assert row_after.extras == {"vault_role": stored_role}


def test_edit_merges_declared_settings_under_row_lock_without_clobbering_concurrent_extras(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent extras written before the row lock survive a declared-fields edit save."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(
        tenant_id=_TENANT_A,
        name="conc-t",
        product="declprod",
        extras={"tenant_code": "acme", "other": "v1"},
    )
    real_resolve_by_id = forms_module.resolve_target_by_id
    lock_calls: list[bool] = []
    injected = False

    async def _resolve_with_concurrent_write(
        session: Any, tenant_id: Any, target_id: Any, *, for_update: bool = False
    ) -> Any:
        nonlocal injected
        lock_calls.append(for_update)
        if for_update and not injected:
            injected = True
            # Simulate another transaction committing an extras change before the lock.
            async with get_sessionmaker()() as other_session, other_session.begin():
                other_row = await other_session.get(TargetORM, target_id)
                assert other_row is not None
                other_row.extras = {**(other_row.extras or {}), "other": "v2", "concurrent": True}
        return await real_resolve_by_id(session, tenant_id, target_id, for_update=for_update)

    monkeypatch.setattr(forms_module, "resolve_target_by_id", _resolve_with_concurrent_write)
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.patch(
            "/ui/connectors/target/conc-t",
            headers=_form_headers(csrf),
            data={
                "product": "declprod",
                "host": "h.example.test",
                "auth_model": "shared_service_account",
                "extra__tenant_code": "beta",
                "extra__site": "",
                "extra__verify": ["false", "true"],
            },
        )
    finally:
        mock.stop()
    assert response.status_code == 204, response.text
    assert lock_calls == [True]
    row = _load_target(_TENANT_A, "conc-t")
    assert row is not None
    assert row.extras == {"tenant_code": "beta", "other": "v2", "concurrent": True}


def test_edit_declared_fields_isolates_other_tenant() -> None:
    """An admin in tenant B cannot edit tenant A's target with declared fields (404)."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_target(
        tenant_id=_TENANT_A,
        name="tenant-a-decl",
        product="declprod",
        extras={"tenant_code": "acme"},
    )
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_B, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        response = client.patch(
            "/ui/connectors/target/tenant-a-decl",
            headers=_form_headers(csrf),
            data={
                "product": "declprod",
                "host": "h.example.test",
                "auth_model": "shared_service_account",
                "extra__tenant_code": "",
            },
        )
    finally:
        mock.stop()
    assert response.status_code == 404
    row = _load_target(_TENANT_A, "tenant-a-decl")
    assert row is not None
    assert row.extras == {"tenant_code": "acme"}


def test_required_boolean_shows_required_mark_and_rejects_unanswered_on_create() -> None:
    """Create form marks a required yes/no field, rejects missing/blank, and accepts explicit no."""
    client, mock, csrf = _admin()
    try:
        fragment = client.get(_FIELDS, params={"product": "reqbool"})
        missing = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(name="rb-miss", product="reqbool"),
        )
        blank = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(name="rb-blank", product="reqbool", extra__strict=""),
        )
        bad = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(name="rb-bad", product="reqbool", extra__strict="maybe"),
        )
        explicit_no = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(name="rb-no", product="reqbool", extra__strict="false"),
        )
        explicit_yes = client.post(
            "/ui/connectors/create",
            headers=_form_headers(csrf),
            data=_create_data(
                name="rb-yes",
                product="reqbool",
                extra__strict="true",
                extra__verify=["false", "true"],
            ),
        )
    finally:
        mock.stop()
    assert fragment.status_code == 200
    assert 'name="extra__strict"' in fragment.text
    strict_section = fragment.text.split("Strict mode", 1)[1].split("</label>", 1)[0]
    assert 'class="text-error"' in strict_section and "*" in strict_section
    assert "required" in strict_section
    assert 'value="true"' in strict_section and 'value="false"' in strict_section
    # Optional boolean keeps checkbox behavior.
    assert 'type="checkbox"' in fragment.text and 'name="extra__verify"' in fragment.text
    for resp, name in ((missing, "rb-miss"), (blank, "rb-blank")):
        assert resp.status_code == 422
        assert 'data-error-for="extra__strict"' in resp.text
        assert "This setting is required." in resp.text
        assert _load_target(_TENANT_A, name) is None
    assert bad.status_code == 422
    assert 'data-error-for="extra__strict"' in bad.text
    assert _load_target(_TENANT_A, "rb-bad") is None
    assert explicit_no.status_code == 204, explicit_no.text
    row_no = _load_target(_TENANT_A, "rb-no")
    assert row_no is not None
    assert row_no.extras["strict"] is False
    assert row_no.extras["verify"] is False
    assert explicit_yes.status_code == 204, explicit_yes.text
    row_yes = _load_target(_TENANT_A, "rb-yes")
    assert row_yes is not None
    assert row_yes.extras["strict"] is True
    assert row_yes.extras["verify"] is True


def test_required_boolean_rejects_unanswered_and_accepts_explicit_no_on_edit() -> None:
    """Edit form rejects a missing/blank required yes/no setting and stores explicit ``false``."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_target(
        tenant_id=_TENANT_A,
        name="rb-edit",
        product="reqbool",
        extras={"strict": True, "verify": True},
    )
    client, mock, csrf = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_ADMIN, role=TenantRole.TENANT_ADMIN
    )
    try:
        modal = client.get("/ui/connectors/target/rb-edit/edit")
        missing = client.patch(
            "/ui/connectors/target/rb-edit",
            headers=_form_headers(csrf),
            data={
                "product": "reqbool",
                "host": "h.example.test",
                "auth_model": "shared_service_account",
                "notes": "should not save",
            },
        )
        blank = client.patch(
            "/ui/connectors/target/rb-edit",
            headers=_form_headers(csrf),
            data={
                "product": "reqbool",
                "host": "h.example.test",
                "auth_model": "shared_service_account",
                "extra__strict": "",
            },
        )
        unchanged = _load_target(_TENANT_A, "rb-edit")
        explicit_no = client.patch(
            "/ui/connectors/target/rb-edit",
            headers=_form_headers(csrf),
            data={
                "product": "reqbool",
                "host": "h.example.test",
                "auth_model": "shared_service_account",
                "extra__strict": "false",
                "extra__verify": ["false", "true"],
            },
        )
    finally:
        mock.stop()
    assert modal.status_code == 200
    assert '<option value="true" selected>Yes</option>' in modal.text
    for resp in (missing, blank):
        assert resp.status_code == 422
        assert 'data-error-for="extra__strict"' in resp.text
        assert "This setting is required." in resp.text
    assert unchanged is not None
    assert unchanged.extras["strict"] is True
    assert unchanged.notes is None
    assert explicit_no.status_code == 204, explicit_no.text
    row = _load_target(_TENANT_A, "rb-edit")
    assert row is not None
    assert row.extras["strict"] is False
    assert row.extras["verify"] is True
