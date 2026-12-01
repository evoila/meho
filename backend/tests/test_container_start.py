# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``start_test_container`` (tests/_container_ready.py).

A container that does not start ends the test with a fixed message: the
image without its registry part and the kind of error. The text of the
Docker daemon's error is in no output line, no traceback and no junit file.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from requests.exceptions import ReadTimeout

from tests._container_ready import (
    ContainerStartRetryWarning,
    site_time_factor,
    start_test_container,
)
from tests._stand_in_docker_daemon import stand_in_docker_daemon  # noqa: F401 -- pytest fixture
from tests._strategies import wait_for_log_message

if TYPE_CHECKING:
    from testcontainers.core.waiting_utils import WaitStrategyTarget

# A made-up text in the daemon's errors and in the registry part of the image.
_MARKER = "zz-daemon-marker-41c9"
_IMAGE = f"{_MARKER}.registry.example/library/mongo:7"


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class APIError(Exception):
    """Stands in for ``docker.errors.APIError``: a status code and the daemon's text."""

    def __init__(self, status: int, detail: str = "") -> None:
        super().__init__(
            f"{status} Client Error for http+docker://{_MARKER}/v1.47/images/create: "
            f"{_MARKER}{detail}"
        )
        self.status_code = status


def _api_error(status: int, detail: str = "") -> APIError:
    """A Docker client error with the marker in its text."""
    return APIError(status, detail)


class _StandInContainer:
    """A container made but not started; ``start()`` does what its plan says."""

    def __init__(self, outcome: bool | BaseException) -> None:
        self.outcome = outcome
        self.ready = outcome is True
        self.stopped = False

    def start(self) -> _StandInContainer:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self

    def stop(self) -> None:
        self.stopped = True


class _ExitedDockerObject:
    def __init__(self) -> None:
        self.status = "exited"
        self.attrs = {"State": {"ExitCode": 1, "Error": _MARKER}}

    def reload(self) -> None:
        pass


class _ExitedContainer:
    """Stands in for a started container that stopped before its log line."""

    def get_wrapped_container(self) -> _ExitedDockerObject:
        return _ExitedDockerObject()

    def get_logs(self) -> tuple[bytes, bytes]:
        return _MARKER.encode(), b""


def _maker(
    *tries: bool | BaseException,
) -> tuple[list[_StandInContainer], Callable[[], _StandInContainer]]:
    """Each try is ``True`` (ready), ``False`` (no answer) or an error that ``start()`` raises."""
    made: list[_StandInContainer] = []

    def make() -> _StandInContainer:
        container = _StandInContainer(tries[len(made)])
        made.append(container)
        return container

    return made, make


def _probe(container: _StandInContainer) -> None:
    if not container.ready:
        raise ConnectionRefusedError(f"connection refused {_MARKER}")


def _start(make: Callable[[], _StandInContainer]) -> _StandInContainer:
    fake = _FakeClock()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ContainerStartRetryWarning)
        return start_test_container(
            make,
            image=_IMAGE,
            what="mongodb",
            probe=_probe,
            interval=1,
            clock=fake.clock,
            sleep=fake.sleep,
        )


@pytest.fixture(autouse=True)
def no_site_factor(monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner site job sets the factor; these tests check the limits without it."""
    monkeypatch.delenv("MEHO_CI_SITE_TIME_FACTOR", raising=False)


@pytest.fixture
def on_a_laptop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.fixture
def under_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")


def test_returns_the_container_when_it_starts(on_a_laptop: None) -> None:
    made, make = _maker(True)

    assert _start(make) is made[0]
    assert not made[0].stopped


def test_no_probe_means_a_container_that_started_is_ready(on_a_laptop: None) -> None:
    made, make = _maker(False)

    assert start_test_container(make, image=_IMAGE, what="x") is made[0]


def test_makes_a_fresh_container_for_the_second_try(on_a_laptop: None) -> None:
    made, make = _maker(TimeoutError(_MARKER), True)

    assert _start(make) is made[1]
    assert made[0].stopped
    assert not made[1].stopped


@pytest.mark.parametrize(
    ("tries", "kind"),
    [
        ((_api_error(500),), "start failed (APIError)"),
        (
            (RuntimeError(f"Container exited. Container error: {_MARKER}"),),
            "start failed (RuntimeError)",
        ),
        ((_api_error(429),), "the registry refused the pull, too many requests (APIError)"),
        (
            (TimeoutError(_MARKER), _api_error(429)),
            "the registry refused the pull, too many requests (APIError)",
        ),
        (
            (_api_error(500, " (unexpected HTTP status: 429)"),),
            "the registry refused the pull, too many requests (APIError)",
        ),
        (
            (TimeoutError(_MARKER), _api_error(500, " (unexpected HTTP status: 429)")),
            "the registry refused the pull, too many requests (APIError)",
        ),
        ((_api_error(500, " (layer 14290)"),), "start failed (APIError)"),
        (
            (_api_error(404, " (manifest for worker:build429a not found)"),),
            "start failed (APIError)",
        ),
    ],
)
def test_a_start_error_gives_the_fixed_message(
    on_a_laptop: None, tries: tuple[BaseException, ...], kind: str
) -> None:
    made, make = _maker(*tries)

    with pytest.raises(pytest.skip.Exception) as excinfo:
        _start(make)

    assert str(excinfo.value) == f"container did not start: mongodb (image mongo:7): {kind}"
    assert excinfo.value.__context__ is None
    assert all(container.stopped for container in made)


def test_both_tries_without_an_answer_name_both_tries(on_a_laptop: None) -> None:
    made, make = _maker(False, RuntimeError(_MARKER))

    with pytest.raises(pytest.skip.Exception) as excinfo:
        _start(make)

    assert str(excinfo.value) == (
        "container not ready: mongodb (image mongo:7) failed on both tries\n"
        "  try 1: no answer in 60 s (ContainerNotReadyError), took 60 s\n"
        "  try 2: start failed (RuntimeError), took 0 s"
    )
    assert excinfo.value.__context__ is None
    assert made[0].stopped


def test_a_429_inside_a_word_is_no_rate_limit_on_the_second_try(on_a_laptop: None) -> None:
    error = _api_error(404, " (manifest for worker:build429a not found)")
    made, make = _maker(TimeoutError(_MARKER), error)

    with pytest.raises(pytest.skip.Exception) as excinfo:
        _start(make)

    assert str(excinfo.value) == (
        "container not ready: mongodb (image mongo:7) failed on both tries\n"
        "  try 1: start timed out (TimeoutError), took 0 s\n"
        "  try 2: start failed (APIError), took 0 s"
    )
    assert all(container.stopped for container in made)


def test_a_slow_docker_call_on_the_first_start_gets_a_second_start(on_a_laptop: None) -> None:
    made, make = _maker(ReadTimeout(_MARKER), True)

    assert _start(make) is made[1]
    assert made[0].stopped
    assert not made[1].stopped


def test_a_container_whose_docker_call_always_times_out_fails_with_the_time_of_each_try(
    under_ci: None,
) -> None:
    fake = _FakeClock()
    made: list[_StandInContainer] = []

    def make() -> _StandInContainer:
        # Each start waits for the Docker client's limit of 60 s, then times out.
        container = _StandInContainer(ReadTimeout(_MARKER))
        made.append(container)
        fake.now += 61 if len(made) == 1 else 62
        return container

    with (
        warnings.catch_warnings(),
        pytest.raises(pytest.fail.Exception) as excinfo,
    ):
        warnings.simplefilter("ignore", ContainerStartRetryWarning)
        start_test_container(
            make, image=_IMAGE, what="pgvector", clock=fake.clock, sleep=fake.sleep
        )

    assert str(excinfo.value) == (
        "container not ready: pgvector (image mongo:7) failed on both tries\n"
        "  try 1: start timed out (ReadTimeout), took 61 s\n"
        "  try 2: start timed out (ReadTimeout), took 62 s"
    )
    assert excinfo.value.pytrace is False
    assert excinfo.value.__context__ is None
    assert _MARKER not in str(excinfo.value)
    assert len(made) == 2
    assert all(container.stopped for container in made)


def test_on_a_runner_site_both_wait_limits_are_times_the_factor(
    on_a_laptop: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEHO_CI_SITE_TIME_FACTOR", "1.5")
    _, make = _maker(False, False)

    with pytest.raises(pytest.skip.Exception) as excinfo:
        _start(make)

    assert str(excinfo.value) == (
        "container not ready: mongodb (image mongo:7) failed on both tries\n"
        "  try 1: no answer in 90 s (ContainerNotReadyError), took 90 s\n"
        "  try 2: no answer in 180 s (ContainerNotReadyError), took 180 s"
    )


@pytest.mark.parametrize(("value", "factor"), [(None, 1.0), ("", 1.0), ("1.5", 1.5)])
def test_site_time_factor_reads_the_ci_variable(
    monkeypatch: pytest.MonkeyPatch, value: str | None, factor: float
) -> None:
    if value is not None:
        monkeypatch.setenv("MEHO_CI_SITE_TIME_FACTOR", value)

    assert site_time_factor() == factor


def test_a_container_that_stopped_ends_the_wait_at_once(on_a_laptop: None) -> None:
    made, make = _maker(True)
    fake = _FakeClock()
    calls: list[int] = []

    def probe(container: _StandInContainer) -> None:
        calls.append(1)
        exited = cast("WaitStrategyTarget", _ExitedContainer())
        wait_for_log_message(exited, "Listening on:", timeout=240)

    with pytest.raises(pytest.skip.Exception) as excinfo:
        start_test_container(
            make,
            image=_IMAGE,
            what="keycloak",
            probe=probe,
            timeout=240,
            second_timeout=240,
            clock=fake.clock,
            sleep=fake.sleep,
        )

    assert str(excinfo.value) == (
        "container did not start: keycloak (image mongo:7): start failed (ContainerExitedError)"
    )
    assert excinfo.value.__context__ is None
    assert _MARKER not in str(excinfo.value)
    assert calls == [1]
    assert fake.now == 0
    assert len(made) == 1
    assert made[0].stopped


def test_under_ci_the_test_fails_without_a_traceback(under_ci: None) -> None:
    _, make = _maker(_api_error(500))

    with pytest.raises(pytest.fail.Exception) as excinfo:
        _start(make)

    assert (
        str(excinfo.value)
        == "container did not start: mongodb (image mongo:7): start failed (APIError)"
    )
    assert excinfo.value.pytrace is False
    assert excinfo.value.__context__ is None


_INNER_TEST = """
import pytest

from tests.test_container_start import _MARKER, _api_error, _maker, _start


_CASES = ["first", "rate-limit-first", "rate-limit-second", "exited-second", "no-answer"]


@pytest.fixture(params=_CASES)
def container(request):
    tries = {
        "first": (_api_error(500),),
        "rate-limit-first": (_api_error(429),),
        "rate-limit-second": (TimeoutError(_MARKER), _api_error(429)),
        "exited-second": (False, RuntimeError("Container exited. Container error: " + _MARKER)),
        "no-answer": (False, False),
    }[request.param]
    _, make = _maker(*tries)
    return _start(make)


def test_uses_the_container(container):
    assert container
"""


@pytest.mark.parametrize("ci", [True, False], ids=["fail-under-ci", "skip-on-a-laptop"])
def test_the_daemon_text_is_in_no_output_and_no_junit_file(tmp_path: Path, ci: bool) -> None:
    """Run a real pytest with the CI flags: the marker is in no output line and no junit file."""
    (tmp_path / "test_inner.py").write_text(_INNER_TEST)
    junit = tmp_path / "junit.xml"
    backend = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(backend)}
    env.pop("GITHUB_ACTIONS", None)
    if ci:
        env["GITHUB_ACTIONS"] = "true"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-c",
            os.devnull,
            "--rootdir",
            str(tmp_path),
            "-rA",
            "-o",
            "junit_family=xunit1",
            f"--junitxml={junit}",
            str(tmp_path / "test_inner.py"),
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=120,
        check=False,
    )

    output = result.stdout + result.stderr
    if ci:
        assert result.returncode == 1, output
        assert "5 errors" in output
    else:
        assert result.returncode == 0, output
        assert "5 skipped" in output
    assert output.count("container did not start: mongodb (image mongo:7)") >= 2
    assert "failed on both tries" in output
    assert _MARKER not in output
    assert _MARKER not in junit.read_text()


@pytest.fixture
def package_loggers_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turns on the package loggers that a log setup of another test turned off."""
    import testcontainers.core.container  # noqa: F401 -- makes its loggers

    for name, logger in list(logging.Logger.manager.loggerDict.items()):
        if name.split(".")[0] in {"testcontainers", "docker", "urllib3"} and isinstance(
            logger, logging.Logger
        ):
            monkeypatch.setattr(logger, "disabled", False)


def _package_log_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.split(".")[0] in {"testcontainers", "docker", "urllib3"}
    ]


@pytest.mark.usefixtures("stand_in_docker_daemon", "package_loggers_on")
def test_a_failed_pull_gives_the_fixed_message_with_the_package_logger_setting(
    under_ci: None,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    from testcontainers.core.container import DockerContainer

    caplog.set_level(logging.DEBUG)

    with pytest.raises(pytest.fail.Exception) as excinfo:
        start_test_container(lambda: DockerContainer(_IMAGE), image=_IMAGE, what="mongodb")

    assert str(excinfo.value) == (
        "container did not start: mongodb (image mongo:7): start failed (APIError)"
    )
    assert not [record for record in caplog.records if _MARKER in record.getMessage()]
    out, err = capfd.readouterr()
    assert _MARKER not in out + err


@pytest.mark.usefixtures("stand_in_docker_daemon", "package_loggers_on")
def test_the_check_above_needs_the_package_logger_setting(
    under_ci: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shows that the check above depends on the package logger setting."""
    from testcontainers.core.container import DockerContainer

    caplog.set_level(logging.INFO, logger="testcontainers")

    with pytest.raises(pytest.fail.Exception):
        start_test_container(lambda: DockerContainer(_IMAGE), image=_IMAGE, what="mongodb")

    assert [line for line in _package_log_lines(caplog) if _MARKER in line]
