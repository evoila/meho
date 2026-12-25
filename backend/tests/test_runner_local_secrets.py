# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A satellite runner reads the passwords of its site from a folder at the site.

``local:<name>`` on a target names a file. Only the runner reads it: the
central MEHO refuses. The value goes to the target system and nowhere else: no
log line, no result, no retry file, no request to the central MEHO.
"""

from __future__ import annotations

import base64
import json
import os
import traceback
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared.credential_backend import needs_operator_token
from meho_backplane.connectors._shared.local_creds import (
    LOCAL_SECRET_MISSING_CODE,
    LOCAL_SECRETS_DIR_ENV,
    LocalSecretError,
    LocalSecretKeptAtSiteError,
    LocalSecretMissingError,
    LocalSecretsNotSetUpError,
)
from meho_backplane.connectors._shared.token_cache import BaseTokenCache
from meho_backplane.connectors._shared.vault_creds import (
    OperatorTokenRequiredError,
    SecretRefScopeError,
    check_param_secret_ref,
    load_basic_credentials,
    load_vault_secret_data,
)
from meho_backplane.connectors._shared.vcf_auth import CredentialsCache
from meho_backplane.connectors._shared.wrapped_creds import screen_remote_write_credential
from meho_backplane.connectors.harbor import HarborConnector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.input_refusal import FixedMessageError
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.redaction.target_secrets import forget_all_login_secrets
from meho_backplane.runner.client import RunnerClient
from meho_backplane.runner.executor import _build_operator, execute_work_item
from meho_backplane.runner.loop import RunnerState, run_one_tick
from meho_backplane.runner.spool import ResultSpool
from meho_backplane.runner.wire import (
    ResolvedTargetDescriptor,
    RunnerAssignment,
    RunnerPrincipal,
    RunnerWorkItem,
)
from meho_backplane.targets.field_rules import check_target_secret_ref, is_safe_secret_ref

#: A made-up password; only the target system may see it.
_PASSWORD = "zq-made-up-site-4b8e2d"
_NAME = "site-harbor"
_HOST = "harbor-site.test.invalid"
_QUOTAS = f"https://{_HOST}/api/v2.0/quotas"
_CENTRAL = "https://central.test.invalid"
_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER_TENANT = uuid.UUID("99999999-9999-9999-9999-999999999999")


@pytest.fixture(autouse=True)
def _connector() -> Iterator[None]:
    reset_dispatcher_caches()
    clear_registry()
    forget_all_login_secrets()
    register_connector_v2(
        product="harbor", version="2.x", impl_id="harbor-rest", cls=HarborConnector
    )
    yield
    reset_dispatcher_caches()
    clear_registry()
    forget_all_login_secrets()


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The site's folder, set on this runner, with one good password file."""
    path = tmp_path / "site-secrets"
    path.mkdir()
    _write(path, _NAME, json.dumps({"username": "reader", "password": _PASSWORD}))
    monkeypatch.setenv(LOCAL_SECRETS_DIR_ENV, str(path))
    return path


def _write(folder: Path, name: str, content: str | bytes, mode: int = 0o600) -> Path:
    path = folder / name
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    path.chmod(mode)
    return path


def _item(
    secret_ref: str = f"local:{_NAME}",
    *,
    principal_tenant: uuid.UUID = _TENANT,
    target_tenant: uuid.UUID = _TENANT,
) -> RunnerWorkItem:
    return RunnerWorkItem(
        check_ref="chk-1",
        op_id="harbor.quota.list",
        product="harbor",
        version="2.x",
        impl_id="harbor-rest",
        handler_ref="meho_backplane.connectors.harbor.connector.HarborConnector.quota_list",
        safety_level="safe",
        principal=RunnerPrincipal(
            sub="runner-svc", tenant_id=principal_tenant, tenant_role=TenantRole.READ_ONLY
        ),
        target_descriptor=ResolvedTargetDescriptor(
            id=uuid.uuid4(),
            tenant_id=target_tenant,
            name="harbor-site",
            product="harbor",
            host=_HOST,
            port=443,
            secret_ref=secret_ref,
        ),
    )


def _runner_operator() -> Operator:
    return _build_operator(_item())


def _central_operator() -> Operator:
    return Operator(
        sub="op-1", raw_jwt="a-token", tenant_id=_TENANT, tenant_role=TenantRole.TENANT_ADMIN
    )


async def _load(secret_ref: str, operator: Operator | None = None) -> dict[str, object]:
    return await load_vault_secret_data(
        _item(secret_ref).target_descriptor,  # type: ignore[arg-type]
        operator or _runner_operator(),
    )


# --- the runner reads the file ------------------------------------------------


async def test_a_runner_check_logs_in_with_the_password_of_the_site(folder: Path) -> None:
    with respx.mock as router:
        route = router.get(url__startswith=_QUOTAS).mock(return_value=httpx.Response(200, json=[]))
        result = await execute_work_item(_item())

    assert result.status == "ok", result.error
    sent = base64.b64encode(f"reader:{_PASSWORD}".encode()).decode()
    assert route.calls.last.request.headers["Authorization"] == f"Basic {sent}"


async def test_a_kubernetes_secret_mount_is_read_through_its_links(folder: Path) -> None:
    data = folder / "..2026_12_25"
    data.mkdir()
    _write(data, "from-k8s", '{"username": "u", "password": "p"}', mode=0o440)
    (folder / "..data").symlink_to("..2026_12_25")
    (folder / "from-k8s").symlink_to("..data/from-k8s")

    assert await _load("local:from-k8s") == {"username": "u", "password": "p"}


@pytest.mark.parametrize("answer", ["ok", "error", "unreachable centre"])
async def test_the_password_goes_nowhere_but_to_the_target(
    folder: Path,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    answer: str,
) -> None:
    """The system repeats the password in its answer; a whole tick lets none of it out."""
    basic = base64.b64encode(f"reader:{_PASSWORD}".encode()).decode()
    echo = {"seen": _PASSWORD, "header": f"Basic {basic}", "url": f"https://reader:{_PASSWORD}@x"}
    quota = {"id": 1, "ref": {"name": f"p {_PASSWORD}"}, "hard": echo, "used": echo}
    status = 500 if answer == "error" else 200
    central_status = 503 if answer == "unreachable centre" else 200
    spool = ResultSpool(str(tmp_path / "spool"), max_files=10)
    assignment = RunnerAssignment(runner_id="site-a", assignment_version="v1", items=[_item()])

    with respx.mock as router, capture_logs() as logs:
        router.get(url__startswith=_QUOTAS).mock(
            return_value=httpx.Response(status, json=[quota] if status == 200 else echo)
        )
        central = router.route(url__startswith=_CENTRAL)
        central.side_effect = lambda request: (
            httpx.Response(200, text=assignment.model_dump_json())
            if request.method == "GET"
            else httpx.Response(central_status, json={"accepted": 1, "duplicates": 0})
        )
        async with RunnerClient(central_url=_CENTRAL, runner_id="site-a", token="t") as client:
            await run_one_tick(client=client, spool=spool, state=RunnerState(), runner_id="site-a")
        posts = [call.request.content.decode() for call in central.calls]

    out, err = capfd.readouterr()
    files = "".join(p.read_text() for p in (tmp_path / "spool").rglob("*") if p.is_file())
    assert any("harbor.quota.list" in post for post in posts)
    if answer == "unreachable centre":
        assert "harbor.quota.list" in files
    everything = "\n".join([*posts, files, repr(logs), caplog.text, out, err])
    assert _PASSWORD not in everything
    assert basic not in everything


async def test_the_password_stays_hidden_when_the_login_is_kept(folder: Path) -> None:
    """The second call reads no file, and its answer is still cleaned."""
    item = _item()
    with respx.mock as router:
        router.get(url__startswith=_QUOTAS).mock(return_value=httpx.Response(200, json=[]))
        assert (await execute_work_item(item)).status == "ok"
        (folder / _NAME).unlink()
        router.get(url__startswith=_QUOTAS).mock(
            return_value=httpx.Response(200, json=[{"id": 1, "ref": {"name": f"p {_PASSWORD}"}}])
        )
        result = await execute_work_item(item)
    assert result.status == "ok"
    assert _PASSWORD not in result.model_dump_json()


# --- refused names and bad files ----------------------------------------------


@pytest.mark.parametrize(
    "name", ["../x", "a/b", ".x", "/etc/passwd", "..", "a..b", "-x", "x#password", "x y", "x\n"]
)
async def test_a_name_that_is_not_a_plain_file_name_is_refused(folder: Path, name: str) -> None:
    outside = folder.parent / "x"
    _write(folder.parent, "x", '{"password": "outside"}')
    assert outside.exists()
    if name != "x\n":  # a reference is trimmed before it is read
        with pytest.raises(LocalSecretError, match="plain file name"):
            await _load(f"local:{name}")
    assert not is_safe_secret_ref(f"local:{name}")
    with pytest.raises(FixedMessageError, match="plain file name"):
        check_target_secret_ref(f"local:{name}")


async def test_a_link_put_in_place_after_the_check_is_refused(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _write(folder.parent, "outside", '{"password": "p"}')
    real_open = os.open

    def swap_then_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path).name == _NAME:
            (folder / _NAME).unlink()
            (folder / _NAME).symlink_to(outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(LocalSecretError, match="could not be read"):
        await _load(f"local:{_NAME}")


def test_a_target_may_name_a_password_kept_at_a_site() -> None:
    assert is_safe_secret_ref(f"local:{_NAME}")


async def test_a_missing_file_says_the_password_is_missing_at_the_site(folder: Path) -> None:
    with pytest.raises(LocalSecretMissingError):
        await _load("local:not-there")

    result = await execute_work_item(_item("local:not-there"))

    assert result.status == "error"
    assert result.error_code == LOCAL_SECRET_MISSING_CODE
    assert result.error == "LocalSecretMissingError: password missing at the site"


async def test_without_the_setting_the_runner_reads_no_local_password(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(LOCAL_SECRETS_DIR_ENV)
    with pytest.raises(LocalSecretsNotSetUpError, match=LOCAL_SECRETS_DIR_ENV):
        await _load(f"local:{_NAME}")
    monkeypatch.setenv(LOCAL_SECRETS_DIR_ENV, "  ")
    result = await execute_work_item(_item())
    assert result.status == "error"
    assert result.error_code is None
    assert LOCAL_SECRETS_DIR_ENV in (result.error or "")


@pytest.mark.parametrize(
    "content",
    [
        "",
        _PASSWORD,
        f'{{"password": "{_PASSWORD}"',
        json.dumps([_PASSWORD]),
        json.dumps(_PASSWORD),
        "null",
        "{}",
        json.dumps({"username": _PASSWORD, "password": None}),
        json.dumps({"username": _PASSWORD, "password": ""}),
        json.dumps({"username": _PASSWORD, "password": " \n"}),
        b"\xff\xfe\x00" + _PASSWORD.encode(),
        "[" * 100_000,
        '{"password": "' + _PASSWORD * 60_000 + '"}',
    ],
    ids=[
        "empty",
        "plain text",
        "cut JSON",
        "list",
        "text",
        "null",
        "no field",
        "null value",
        "empty value",
        "blank value",
        "not UTF-8",
        "deep",
        "too large",
    ],
)
async def test_a_bad_file_is_refused_and_its_content_stays_hidden(
    folder: Path, content: str | bytes
) -> None:
    _write(folder, "bad", content)
    with pytest.raises(LocalSecretError) as caught:
        await _load("local:bad")
    assert not isinstance(caught.value, LocalSecretMissingError)
    seen: BaseException | None = caught.value
    while seen is not None:
        assert _PASSWORD not in repr(vars(seen)) + str(seen)
        seen = seen.__cause__ or seen.__context__
    assert _PASSWORD not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("mode", [0o644, 0o604, 0o620, 0o601])
async def test_a_file_other_users_can_use_is_refused(folder: Path, mode: int) -> None:
    _write(folder, "open", '{"password": "p"}', mode=mode)
    with pytest.raises(LocalSecretError, match=f"{mode:04o}"):
        await _load("local:open")


async def test_a_link_out_of_the_folder_a_folder_and_a_pipe_are_refused(folder: Path) -> None:
    outside = _write(folder.parent, "outside", '{"password": "p"}')
    (folder / "link").symlink_to(outside)
    (folder / "sub").mkdir(mode=0o700)
    os.mkfifo(folder / "pipe", 0o600)
    for name in ("link", "sub", "pipe"):
        with pytest.raises(LocalSecretError) as caught:
            await _load(f"local:{name}")
        assert not isinstance(caught.value, LocalSecretMissingError)


async def test_a_file_without_a_needed_field_names_only_the_field(folder: Path) -> None:
    _write(folder, "half", json.dumps({"username": _PASSWORD}))
    with pytest.raises(Exception, match="'password'") as caught:
        await load_basic_credentials(
            _item("local:half").target_descriptor,  # type: ignore[arg-type]
            _runner_operator(),
        )
    assert _PASSWORD not in str(caught.value)


# --- who may read ---------------------------------------------------------------


@pytest.mark.parametrize("raw_jwt", ["a-token", ""])
async def test_the_centre_refuses_a_local_reference(folder: Path, raw_jwt: str) -> None:
    """Also when the setting and the file are there by mistake."""
    operator = _central_operator().model_copy(update={"raw_jwt": raw_jwt})
    with pytest.raises(
        LocalSecretKeptAtSiteError,
        match=r"^this password is kept at a site; only a runner reads it$",
    ):
        await _load(f"local:{_NAME}", operator)


def test_an_operation_parameter_may_not_name_a_local_password() -> None:
    for operator in (_central_operator(), _runner_operator()):
        with pytest.raises(SecretRefScopeError):
            check_param_secret_ref(operator, f"local:{_NAME}", param="password_secret_ref")


async def test_an_item_for_a_target_of_another_tenant_reads_no_password(folder: Path) -> None:
    with respx.mock as router:  # any request fails the test
        result = await execute_work_item(_item(target_tenant=_OTHER_TENANT))
        assert not router.calls
    assert result.status == "refused"
    assert "tenant" in (result.error or "")


def test_a_change_never_uses_a_password_kept_at_the_site() -> None:
    assert screen_remote_write_credential(_item().target_descriptor) is not None


def test_only_a_runner_with_a_local_reference_needs_no_token() -> None:
    local, vault, none = (_item(ref).target_descriptor for ref in (f" local:{_NAME}", "t/x", ""))
    runner, person = _runner_operator(), _central_operator()
    system = person.model_copy(update={"raw_jwt": "", "in_code_kind": "system"})
    assert not needs_operator_token(local, runner)
    assert needs_operator_token(vault, runner)
    assert needs_operator_token(none, runner)
    assert needs_operator_token(None, runner)
    assert needs_operator_token(local, system)
    assert not needs_operator_token(vault, person)


async def test_a_kept_login_token_works_on_the_runner_only(folder: Path) -> None:
    cache: BaseTokenCache[dict[str, Any], str] = BaseTokenCache()
    target = _item().target_descriptor
    assert target is not None

    async def get(operator: Operator) -> str:
        async def login(secret: dict[str, Any]) -> str:
            return f"token-of-{secret['username']}"

        return await cache.get(
            target,
            operator,
            read_secret=lambda: load_vault_secret_data(target, operator),
            login=login,
        )

    assert await get(_runner_operator()) == "token-of-reader"
    system = _central_operator().model_copy(update={"raw_jwt": "", "in_code_kind": "system"})
    with pytest.raises(OperatorTokenRequiredError):
        await get(system)
    same_name = _central_operator().model_copy(update={"sub": _runner_operator().sub})
    for person in (_central_operator(), same_name):
        with pytest.raises(LocalSecretKeptAtSiteError):
            await get(person)


async def test_kept_credentials_work_on_the_runner_only(folder: Path) -> None:
    """The same rule for the cache of user names and passwords."""
    cache = CredentialsCache(load_basic_credentials, product_label="test")
    target: Any = _item().target_descriptor
    runner = _runner_operator()

    assert (await cache.get(target, runner))["password"] == _PASSWORD
    same_name = _central_operator().model_copy(update={"sub": runner.sub})
    with pytest.raises(LocalSecretKeptAtSiteError):
        await cache.get(target, same_name)
