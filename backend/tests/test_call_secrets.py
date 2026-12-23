# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the per-call secret-value registry (``redaction/call_secrets.py``)."""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.parse
import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared.vault_creds import (
    load_basic_credentials,
    load_vault_secret_data,
)
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.redaction import call_secrets as cs_mod
from meho_backplane.redaction.call_secrets import (
    CallSecrets,
    CallSecretsIncompleteError,
    call_secrets_scope,
    collect_param_secrets,
    current_call_secrets,
    forms_of,
    note_store_secret_data,
)
from tests.mcp_test_fixtures import (
    isolated_registry,  # noqa: F401
    required_settings_env,  # noqa: F401
)


def _secret_value() -> str:
    return "quokka-" + "7781-zebra-pass"


def _make_operator() -> Operator:
    return Operator(
        sub="operator-sub",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.OPERATOR,
        raw_jwt="eyJ" + "header.payload.sig",
    )


class _TargetStub:
    def __init__(self, *, name: str = "demo-target", secret_ref: str = "vault:secret/demo") -> None:
        self.name = name
        self.host = "target.example.invalid"
        self.secret_ref = secret_ref
        self.extras: dict[str, Any] = {}


def test_closed_table_collects_all_required_shapes() -> None:
    """List, mapping value-key, name/value pair, and SNMP community shapes all collect V."""
    val = _secret_value()
    cases: list[dict[str, Any]] = [
        {"passwords": [val]},
        {"license_keys": [val]},
        {"credentials": [{"type": "password", "value": val}]},
        {"credentials": {"type": "password", "value": val}},
        {"settings": [{"name": "PASSWORD", "value": val}]},
        {"snmp": {"version": "v2c", "community": val}},
        {"body": {"auth": {"password": val}}},
    ]
    for params in cases:
        collected = collect_param_secrets(params)
        assert val in collected, f"Expected secret in {params!r}, got {collected!r}"
        # Plain keys like "type" must never be collected alongside "value".
        assert "password" not in collected


def test_k8s_secret_reference_and_plain_mapping_keys_collect_nothing() -> None:
    """Reference dicts under secret names collect nothing (no over-masking)."""
    k8s_ref = {
        "role_name": "ci-role",
        "store": {
            "k8s_secret": {
                "target": "cluster-a",
                "namespace": "ci",
                "name": "vault-token",
                "key": "token",
            }
        },
    }
    assert collect_param_secrets(k8s_ref) == ()

    generic_ref = {
        "secret": {
            "name": "db-cred",
            "key": "pw-field",
            "type": "Opaque",
            "target": "c1",
        }
    }
    assert collect_param_secrets(generic_ref) == ()

    # User-keyed mapping under a secret name is a documented limit and collects nothing.
    assert collect_param_secrets({"passwords": {"admin": _secret_value()}}) == ()


def test_credentials_mapping_collects_value_only_not_type_label() -> None:
    """In credentials mappings, 'value' is collected while 'type': 'password' is ignored."""
    val = _secret_value()
    secrets = CallSecrets()
    secrets.add_params({"credentials": [{"type": "password", "value": val}]})
    assert secrets.values == (val,)
    assert secrets.find_spans("the password field is wrong") == ()
    assert len(secrets.find_spans(f"rejected {val} here")) == 1


def test_booleans_nulls_and_short_values_never_collected() -> None:
    """Booleans, None, and 1..3 char values are never collected."""
    params: dict[str, Any] = {
        "password": True,
        "token": False,
        "api_key": None,
        "secrets": [False, True, None, "a", "ab", "k7Q"],
        "client_secret": "k7Q",
    }
    assert collect_param_secrets(params) == ()


def test_numbers_follow_number_name_is_secret_rule() -> None:
    """Numeric settings like password_max_age_days are skipped; secret numbers are collected."""
    params = {
        "password_max_age_days": 90,
        "password_min_length": 12345,
        "admin_password": 12345678,
        "settings": [
            {"name": "password_max_age_days", "value": 9000},
            {"name": "admin_password", "value": 87654321},
        ],
    }
    assert collect_param_secrets(params) == ("12345678", "87654321")


def test_non_snmp_community_key_is_not_collected() -> None:
    """Bare 'community' outside an SNMP context is not treated as a secret."""
    assert collect_param_secrets({"community": "neighborhood-group"}) == ()


def test_forms_of_covers_closed_list_and_excludes_mixed_case_hex() -> None:
    """Plain, JSON (ASCII+UTF-8), percent (upper+lower), and base64/urlsafe (with/without =)."""
    raw = 'quo"te\\back/slash Zx9-ä'
    forms = forms_of(raw)

    assert raw in forms
    assert json.dumps(raw, ensure_ascii=True)[1:-1] in forms
    assert json.dumps(raw, ensure_ascii=False)[1:-1] in forms

    q_upper = urllib.parse.quote(raw, safe="")
    qp_upper = urllib.parse.quote_plus(raw)
    assert q_upper in forms
    assert q_upper.replace("%2F", "%2f").replace("%22", "%22") in forms or any(
        "%2f" in f for f in forms
    )
    assert qp_upper in forms
    assert any("%2f" in f and "+" in f for f in forms)

    b64 = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    b64u = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
    assert b64 in forms
    assert b64.rstrip("=") in forms
    assert b64u in forms
    assert b64u.rstrip("=") in forms

    # Mixed-case percent hex (e.g. %2f with %2B) is intentionally excluded.
    mixed = "ab%2fcd%2Bef"
    s = CallSecrets(["ab/cd+ef"])
    assert s.find_spans(f"val={mixed}") == ()
    assert len(s.find_spans("val=ab%2fcd%2bef")) == 1
    assert len(s.find_spans("val=ab%2Fcd%2Bef")) == 1


def test_find_spans_merges_overlaps_and_prefers_longer_values() -> None:
    """One scan finds contained and overlapping values and returns merged spans."""
    s = CallSecrets(["hunter2-Kq", "xx-hunter2-Kq-yy", "aa-secret", "secret-bb"])
    text = "a xx-hunter2-Kq-yy b hunter2-Kq c aa-secret-bb d"
    spans = s.find_spans(text)
    matched = [text[a:b] for a, b in spans]
    assert matched == ["xx-hunter2-Kq-yy", "hunter2-Kq", "aa-secret-bb"]


def test_no_known_value_does_no_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no secret values, forms_of and _compile_uncached are never called."""
    called = 0

    def _boom(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called += 1
        raise AssertionError("must not run when CallSecrets is empty")

    monkeypatch.setattr(cs_mod, "forms_of", _boom)
    monkeypatch.setattr(cs_mod, "_compile_uncached", _boom)

    with call_secrets_scope({"name": "plain-name"}) as secrets:
        assert not secrets.has_values
        assert secrets.find_spans("some vendor error text") == ()
    assert called == 0
    assert current_call_secrets() is None


def test_values_never_enter_repr_str_or_global_re_cache() -> None:
    """Secret values never appear in repr/str or Python's global re._cache."""
    val = "canary-uncached-" + uuid.uuid4().hex[:12]
    s = CallSecrets([val])
    assert val not in repr(s)
    assert val not in str(s)
    spans = s.find_spans(f"prefix {val} suffix")
    assert spans == ((7, 7 + len(val)),)

    re_cache = getattr(re, "_cache", {})
    assert val not in str(re_cache)


def test_nested_step_scope_adds_values_to_parent() -> None:
    """A nested step adds its secret values to its parent's list and keeps them after exit."""
    val = _secret_value()
    assert current_call_secrets() is None
    with call_secrets_scope({"name": "parent-op"}) as parent:
        assert not parent.has_values
        with call_secrets_scope({"password": val}) as child:
            assert child is parent
            assert val in parent.values
        # Still known to the parent after the step finishes.
        assert val in parent.values
        assert len(parent.find_spans(f"step failed with {val}")) == 1
    assert current_call_secrets() is None


async def test_store_loaders_record_raw_and_stripped_and_skip_username_and_bools() -> None:
    """load_basic_credentials and load_vault_secret_data record secrets, skip username/bool."""
    val = _secret_value()
    raw_pw = val + "\n"
    op = _make_operator()
    target = _TargetStub()

    store_payload: dict[str, object] = {
        "username": "service-account-user",
        "password": raw_pw,
        "bind_secret_id": True,
        "secret_id": "made-up-value-123",
    }

    with patch(
        "meho_backplane.connectors._shared.vault_creds._resolve_and_load",
        new=AsyncMock(return_value=("secret/demo", store_payload)),
    ):
        with call_secrets_scope({"name": "plain-name"}) as secrets:
            creds = await load_basic_credentials(target, op)
            assert creds["password"] == val
            assert raw_pw in secrets.values
            assert val in secrets.values
            assert "service-account-user" not in secrets.values
            assert secrets.find_spans("login service-account-user ok") == ()
            assert len(secrets.find_spans(f"login {val} refused")) == 1

        with call_secrets_scope({"name": "plain-name"}) as secrets:
            data = await load_vault_secret_data(target, op)
            assert data["bind_secret_id"] is True
            assert "made-up-value-123" in secrets.values
            assert "True" not in secrets.values
            assert "service-account-user" not in secrets.values
            assert secrets.find_spans("Field enabled: True ok") == ()
            assert len(secrets.find_spans("Field enabled: True made-up-value-123")) == 1

    # Outside a scope, note_store_secret_data is a safe no-op.
    assert current_call_secrets() is None
    note_store_secret_data(store_payload)
    assert current_call_secrets() is None


@pytest.mark.slow_runner_tolerant
def test_timing_100k_text_under_50ms() -> None:
    """Scanning a 100,000-char text for two call secrets completes in under 50 ms (best of 3)."""
    from tests._time_limits import check_time_limit

    val = _secret_value()
    s = CallSecrets([val, "second-made-up-value"])
    text = ("a" * 50_000) + val + ("b" * 50_000)
    # Warm compilation, then measure best of 3 scans.
    best_ms = min(
        ((t_end - t_start) * 1000.0)
        for _ in range(3)
        for t_start in [time.perf_counter()]
        for spans in [s.find_spans(text)]
        for t_end in [time.perf_counter()]
        if spans == ((50_000, 50_000 + len(val)),)
    )
    check_time_limit(best_ms, 50.0, f"Scan took {best_ms:.2f} ms (limit 50 ms)")


_SEEN_INSIDE_CHILD: list[tuple[str, ...]] = []
_SEEN_AFTER_CHILD: list[tuple[str, ...]] = []


class _DemoCsConnector(Connector):
    product = "democs"
    version = "1.x"
    impl_id = "democs"

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        raise NotImplementedError

    async def probe(self, target: Any, operator: Any = None) -> ProbeResult:
        raise NotImplementedError


async def _democs_child_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    active = current_call_secrets()
    assert active is not None
    _SEEN_INSIDE_CHILD.append(active.values)
    return {"ok": True}


async def _democs_parent_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    from meho_backplane.operations import dispatch

    res = await dispatch(
        operator=operator,
        connector_id="democs-1.x",
        op_id="democs.child",
        target=None,
        params={"password": _secret_value()},
        _approved=True,
    )
    assert res.status == "ok"
    active = current_call_secrets()
    assert active is not None
    _SEEN_AFTER_CHILD.append(active.values)
    return {"ok": True}


@pytest.mark.usefixtures("isolated_registry", "required_settings_env")
async def test_dispatcher_opens_call_secrets_scope_and_joins_nested_steps() -> None:
    """Dispatch opens a CallSecrets scope and nested dispatches add values to the parent."""
    from meho_backplane.operations import (
        dispatch,
        register_typed_operation,
        reset_dispatcher_caches,
    )
    from meho_backplane.retrieval.embedding import EMBEDDING_DIMENSION

    val = _secret_value()
    _SEEN_INSIDE_CHILD.clear()
    _SEEN_AFTER_CHILD.clear()

    reset_dispatcher_caches()
    embed = AsyncMock()
    embed.encode_one.return_value = [0.0] * EMBEDDING_DIMENSION
    embed.encode.return_value = [[0.0] * EMBEDDING_DIMENSION]
    embed.dimension = EMBEDDING_DIMENSION
    register_connector_v2(product="democs", version="1.x", impl_id="democs", cls=_DemoCsConnector)
    await register_typed_operation(
        product="democs",
        version="1.x",
        impl_id="democs",
        op_id="democs.child",
        handler=_democs_child_handler,
        safety_level="safe",
        parameter_schema={"type": "object", "properties": {"password": {"type": "string"}}},
        summary="Child",
        description="Child",
        when_to_use=None,
        embedding_service=embed,
    )
    await register_typed_operation(
        product="democs",
        version="1.x",
        impl_id="democs",
        op_id="democs.parent",
        handler=_democs_parent_handler,
        safety_level="safe",
        parameter_schema={"type": "object", "properties": {"name": {"type": "string"}}},
        summary="Parent",
        description="Parent",
        when_to_use=None,
        embedding_service=embed,
    )
    try:
        op = _make_operator()
        res = await dispatch(
            operator=op,
            connector_id="democs-1.x",
            op_id="democs.parent",
            target=None,
            params={"name": "plain"},
            _approved=True,
        )
        assert res.status == "ok"
        assert list(_SEEN_INSIDE_CHILD) == [(val,)]
        assert list(_SEEN_AFTER_CHILD) == [(val,)]
        assert current_call_secrets() is None
    finally:
        reset_dispatcher_caches()


def test_depth_boundary_and_partial_collection_fail_closed() -> None:
    """Depth 32 collects normally; depth 33 fails closed and prevents partial scans."""
    val = _secret_value()

    def _nest(depth: int, leaf: dict[str, Any]) -> dict[str, Any]:
        node: dict[str, Any] = leaf
        for _ in range(depth):
            node = {"wrap": node}
        return node

    # Depth 32 (root=0 -> 31 wrappers -> leaf dict at 31 -> string at 32) succeeds.
    at_limit = _nest(31, {"password": val})
    assert collect_param_secrets(at_limit) == (val,)

    # Depth 33 exceeds the bound: collect_param_secrets raises, never truncating silently.
    over_limit = _nest(33, {"password": val})
    with pytest.raises(CallSecretsIncompleteError):
        collect_param_secrets(over_limit)

    # Partial collection (shallow token + deep secret beyond limit) marks CallSecrets
    # incomplete and refuses every accessor so callers cannot trust empty or partial state.
    mixed: dict[str, Any] = {"token": "shallow-token-value", "deep": over_limit}
    with call_secrets_scope(mixed) as secrets:
        assert not secrets.complete
        assert secrets.incomplete
        assert bool(secrets) is True
        assert "complete=False" in repr(secrets)
        with pytest.raises(CallSecretsIncompleteError):
            _ = secrets.values
        with pytest.raises(CallSecretsIncompleteError):
            _ = secrets.has_values
        with pytest.raises(CallSecretsIncompleteError):
            _ = len(secrets)
        with pytest.raises(CallSecretsIncompleteError):
            secrets.find_spans("shallow-token-value")

    # Subsequent failed collection on an existing registry with earlier secrets also
    # fails closed on every accessor instead of returning the stale partial snapshot.
    existing = CallSecrets(["earlier-known-secret"])
    assert existing.complete
    assert existing.has_values is True
    assert len(existing) == 1
    existing.add_params(over_limit)
    assert not existing.complete
    assert existing.incomplete
    assert "earlier-known-secret" not in repr(existing)
    with pytest.raises(CallSecretsIncompleteError):
        _ = existing.values
    with pytest.raises(CallSecretsIncompleteError):
        _ = existing.has_values
    with pytest.raises(CallSecretsIncompleteError):
        _ = len(existing)
    with pytest.raises(CallSecretsIncompleteError):
        existing.find_spans("earlier-known-secret")


def test_compile_uncached_refuses_when_uncached_compiler_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Python's uncached compiler is absent, refuse compilation instead of touching caches."""
    import re
    import types

    from meho_backplane.redaction import call_secrets as mod

    canary = "uncached-missing-" + "canary-secret"
    monkeypatch.setattr(mod, "re", types.SimpleNamespace(compile=re.compile))
    with pytest.raises(RuntimeError, match="Uncached regex compiler is unavailable"):
        mod._compile_uncached(canary)
    assert (str, canary, 0) not in getattr(re, "_cache", {})
    assert (str, canary, 0) not in getattr(re, "_cache2", {})


def test_large_integers_do_not_overflow_in_params_or_store() -> None:
    """Large integers such as 10**400 work in params and store without OverflowError."""
    huge = 10**400
    huge_str = str(huge)

    collected = collect_param_secrets({"admin_password": huge, "password_max_age_days": huge})
    assert collected == (huge_str,)

    secrets = CallSecrets()
    secrets.add_store_data({"password": huge, "username": huge})
    assert secrets.complete
    huge_pair = f"{huge_str}:{huge_str}"
    huge_b64 = base64.b64encode(huge_pair.encode("utf-8")).decode("ascii")
    assert secrets.values == (huge_str, huge_pair, huge_b64)
    assert len(secrets.find_spans(f"leaked {huge_str} here")) == 1
    assert len(secrets.find_spans(f"Basic {huge_b64}")) == 1

    overflow_login = CallSecrets()
    overflow_login.add_store_data({"username": 10**5000, "password": "made-up-password"})
    assert overflow_login.incomplete


def test_unpaired_surrogate_secret_never_raises_or_leaks_in_exception() -> None:
    """Unpaired surrogates are handled safely in forms_of and find_spans without raising."""
    canary = "surr-canary-\ud800-tail"
    forms = forms_of(canary)
    assert canary in forms
    s = CallSecrets([canary])
    spans = s.find_spans(f"prefix {canary} suffix")
    assert spans == ((7, 7 + len(canary)),)


async def test_concurrent_two_tenant_scopes_stay_isolated() -> None:
    """Concurrent async tasks for two tenants keep completely separate CallSecrets scopes."""
    import asyncio

    secret_a = "tenant-a-" + "alpha-canary-secret"
    secret_b = "tenant-b-" + "beta-canary-secret"
    both_entered = asyncio.Event()
    entered = 0

    async def _run_tenant(secret: str) -> tuple[str, ...]:
        nonlocal entered
        with call_secrets_scope({"password": secret}):
            entered += 1
            if entered == 2:
                both_entered.set()
            await both_entered.wait()
            active = current_call_secrets()
            assert active is not None
            return active.values

    res_a, res_b = await asyncio.gather(_run_tenant(secret_a), _run_tenant(secret_b))
    assert res_a == (secret_a,)
    assert res_b == (secret_b,)
    assert current_call_secrets() is None
