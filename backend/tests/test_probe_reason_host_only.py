# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``reason`` of a failed probe names an address of a redirect answer by its host name only.

Each connector's probe gets the error its HTTP read raises: a 3xx answer to
another host that MEHO does not follow, or an error answer after a followed
redirect on the same host. The addresses hold made-up values in the path, the
query (also a made-up one-time value), the fragment and the user part, and the
status line holds a made-up reason phrase. The probe's ``reason`` holds none
of them, and it names the host. Any other error keeps its text.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from meho_backplane.connectors._shared.log_host import FIRST_REQUEST_URL_EXTENSION, error_text
from meho_backplane.connectors.gcloud.connector import GcloudConnector
from meho_backplane.connectors.harbor.connector import HarborConnector
from meho_backplane.connectors.hetzner_robot.connector import HetznerRobotConnector
from meho_backplane.connectors.profiled import ProfiledRestConnector
from meho_backplane.connectors.schemas import ProbeResult

_HOST = "appliance.test.invalid"
_OTHER_HOST = "other.test.invalid"


def _made_up() -> str:
    return "zq" + secrets.token_hex(14)


def _address(host: str) -> tuple[str, list[str]]:
    """An address on *host* with made-up values in every part, and those values."""
    user, password, path, fragment, ticket_user, ticket_sig = (_made_up() for _ in range(6))
    hex_part = secrets.token_hex(4).upper()
    ticket = f"PVE:{ticket_user}@pve:{hex_part}::{ticket_sig}"
    address = f"https://{user}:{password}@{host}/{path}?ticket={ticket}#{fragment}"
    return address, [user, password, path, fragment, ticket_user, hex_part, ticket_sig]


def _raised(response: httpx.Response) -> httpx.HTTPStatusError:
    """The error ``raise_for_status`` raises for *response*, with its own text."""
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return exc
    raise AssertionError("the answer raised no error")


def _refused_redirect() -> tuple[httpx.HTTPStatusError, list[str], str]:
    """A 3xx to another host, with made-up values in both addresses."""
    start, start_values = _address(_HOST)
    location, location_values = _address(_OTHER_HOST)
    request = httpx.Request("GET", start)
    response = httpx.Response(302, headers={"Location": location}, request=request)
    text = f"Redirect response 302 from {_HOST} to {_OTHER_HOST}, not followed."
    return _raised(response), [*start_values, *location_values], text


def _followed_redirect(status: int) -> tuple[httpx.HTTPStatusError, list[str], str]:
    """An error answer of a hop on the same host, with a made-up reason phrase."""
    first, first_values = _address(_HOST)
    hop, hop_values = _address(_HOST)
    phrase = _made_up()
    request = httpx.Request("GET", hop)
    response = httpx.Response(
        status,
        request=request,
        extensions={FIRST_REQUEST_URL_EXTENSION: first, "reason_phrase": phrase.encode()},
    )
    return _raised(response), [*first_values, *hop_values, phrase], _HOST


def _profiled() -> tuple[Any, str, Any]:
    connector = ProfiledRestConnector()
    spec = SimpleNamespace(path="/health", ok_field="status", ok_value="ok")
    connector._require_profile = lambda _target: SimpleNamespace(probe=spec)  # type: ignore[method-assign]
    return connector, "_get_unauthenticated_json", SimpleNamespace(name="demo")


def _harbor(*, with_login: bool) -> tuple[Any, str, Any]:
    if with_login:
        return (
            HarborConnector(),
            "_get_json",
            SimpleNamespace(name="demo", secret_ref="secret/data/demo"),
        )
    return HarborConnector(), "_get_json_unauthenticated", SimpleNamespace(name="demo")


def _hetzner_robot() -> tuple[Any, str, Any]:
    return HetznerRobotConnector(), "_get_robot_json", SimpleNamespace(name="demo")


def _gcloud() -> tuple[Any, str, Any]:
    target = SimpleNamespace(name="demo", gcp_project="demo-project")
    return GcloudConnector(), "_get_json_abs", target


_CONNECTORS: dict[str, Callable[[], tuple[Any, str, Any]]] = {
    "profiled": _profiled,
    "hetzner_robot": _hetzner_robot,
    "gcloud": _gcloud,
}

_ERRORS: dict[str, Callable[[], tuple[httpx.HTTPStatusError, list[str], str]]] = {
    "refused redirect": _refused_redirect,
    "followed redirect, then 404": lambda: _followed_redirect(404),
    "followed redirect, then 429": lambda: _followed_redirect(429),
    "followed redirect, then 500": lambda: _followed_redirect(500),
}


async def _probe(kind: str, error: BaseException) -> ProbeResult:
    connector, read, target = _CONNECTORS[kind]()

    async def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    setattr(connector, read, _fail)
    return await connector.probe(target)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_CONNECTORS))
@pytest.mark.parametrize("case", sorted(_ERRORS))
async def test_probe_reason_names_only_the_host_of_a_redirect_answer(kind: str, case: str) -> None:
    error, values, expected = _ERRORS[case]()

    result = await _probe(kind, error)

    assert result.ok is False
    reason = result.reason or ""
    assert reason.startswith("HTTPStatusError: ")
    assert expected in reason
    for value in values:
        assert value not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_CONNECTORS))
async def test_probe_reason_of_another_error_keeps_its_text(kind: str) -> None:
    result = await _probe(kind, httpx.ConnectError("connection refused"))

    assert result.ok is False
    assert result.reason == "ConnectError: connection refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_login", [False, True], ids=["no-login", "with-login"])
@pytest.mark.parametrize("case", sorted(_ERRORS))
async def test_harbor_probe_reason_omits_error_text_and_urls(case: str, with_login: bool) -> None:
    error, values, _expected = _ERRORS[case]()
    connector, read, target = _harbor(with_login=with_login)

    async def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    setattr(connector, read, _fail)
    result = await connector.probe(target)

    assert result.ok is False
    reason = result.reason or ""
    assert reason == f"HTTPStatusError: HTTP {error.response.status_code}"
    for value in values:
        assert value not in reason


def test_error_text_of_an_error_with_no_answer_is_its_own_text() -> None:
    assert error_text(RuntimeError("")) == ""
    assert error_text(ValueError("the answer is not a JSON object")) == (
        "the answer is not a JSON object"
    )


def test_error_text_of_a_redirect_with_no_location_names_the_host() -> None:
    start, values = _address(_HOST)
    response = httpx.Response(302, request=httpx.Request("GET", start))

    text = error_text(_raised(response))

    assert text == f"Redirect response 302 from {_HOST}, with no Location header."
    for value in values:
        assert value not in text
