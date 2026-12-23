# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The key in the path of a chat webhook address stays hidden everywhere.

One made-up key per product goes through every place that could repeat an
address: the approval card and the stored request, the audit row text, an
error text, the flight recorder bodies and the address of a trace span.
"""

from __future__ import annotations

import json
import time
from typing import Any, Final
from urllib.parse import quote

import httpx
import pytest

from meho_backplane.flight_recorder._capture_util import encoded_safe_url, safe_url
from meho_backplane.operations._pre_policy_audit import bound_refusal_text
from meho_backplane.redaction.address_secret import hide_address_secrets, holds_address_secret
from meho_backplane.redaction.engine import redact
from meho_backplane.redaction.flight_recorder._content import scrub_content
from meho_backplane.redaction.patterns import NAMED_PATTERNS, secret_spans
from meho_backplane.redaction.resolver import get_default_policy
from meho_backplane.redaction.url_secret import hide_url_secrets
from tests._time_limits import wallclock_limit

# Made-up values only. Each one must be gone from every output.
_SLACK_KEY: Final = "MadeUpSlackKey0123456789"
_TEAMS_ID: Final = "0a" * 16
_TEAMS_SIG: Final = "madeUpTeamsSignature_0123456789-abcdefghijk"
_OFFICE_KEY: Final = "0b" * 16
_MM_KEY: Final = "madeupmattermostkey0123456"
_KEYS: Final = (_SLACK_KEY, _TEAMS_ID, _TEAMS_SIG, _OFFICE_KEY, _MM_KEY)

_TEAMS_PATH: Final = (
    f"/powerautomate/automations/direct/cu/20/workflows/{_TEAMS_ID}/triggers/manual/paths/invoke"
    f"?api-version=1&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0&sig={_TEAMS_SIG}"
)
_SLACK: Final = f"https://hooks.slack.com/services/T00MADEUP/B00MADEUP/{_SLACK_KEY}"

#: (address, the host that stays readable)
_URLS: Final[dict[str, tuple[str, str]]] = {
    "slack": (_SLACK, "hooks.slack.com"),
    "slack-workflow": (
        f"https://hooks.slack.com/triggers/T00MADEUP/123456/{_SLACK_KEY}",
        "hooks.slack.com",
    ),
    "slack-gov": (_SLACK.replace("slack.com", "slack-gov.com"), "hooks.slack-gov.com"),
    "slack-upper-case": (_SLACK.replace("hooks.slack.com", "HOOKS.Slack.COM"), "HOOKS.Slack.COM"),
    "slack-with-port": (_SLACK.replace("slack.com", "slack.com:443"), "hooks.slack.com:443"),
    "teams": (
        f"https://default01.d1.environment.api.powerplatform.com:443{_TEAMS_PATH}",
        "default01.d1.environment.api.powerplatform.com",
    ),
    "teams-old-flow": (
        f"https://prod-01.region.logic.azure.com:443/workflows/{_TEAMS_ID}/triggers/manual"
        f"/paths/invoke?api-version=1&sig={_TEAMS_SIG}",
        "prod-01.region.logic.azure.com",
    ),
    "teams-connector": (
        f"https://made-up.webhook.office.com/webhookb2/{_TEAMS_ID}@{_TEAMS_ID}/IncomingWebhook"
        f"/{_OFFICE_KEY}/{_TEAMS_ID}",
        "made-up.webhook.office.com",
    ),
    "teams-first-connector": (
        f"https://outlook.office.com/webhook/{_TEAMS_ID}/IncomingWebhook/{_OFFICE_KEY}",
        "outlook.office.com",
    ),
    "mattermost": (f"https://chat.example.com/hooks/{_MM_KEY}", "chat.example.com/hooks/"),
    "mattermost-below-a-path": (
        f"https://chat.example.com:8443/team/hooks/{_MM_KEY}",
        "chat.example.com:8443/team/hooks/",
    ),
}
_EACH_URL = pytest.mark.parametrize(("url", "host"), _URLS.values(), ids=_URLS)


def _assert_hidden(text: str, host: str = "") -> None:
    for key in _KEYS:
        assert key not in text
    assert host in text


@_EACH_URL
def test_every_place_that_repeats_an_address_hides_the_key(url: str, host: str) -> None:
    params: dict[str, Any] = {"url": url, "nested": [{"text": f"send to {url} now"}]}

    # The audit row and the error texts.
    _assert_hidden(json.dumps(redact(params, get_default_policy()).redacted), host)
    _assert_hidden(bound_refusal_text(url), host)
    _assert_hidden(bound_refusal_text(f"refused: {url}"), host)
    # The approval card and the stored request.
    shown, found = hide_address_secrets(params)
    assert found
    assert holds_address_secret(params)
    _assert_hidden(json.dumps(shown), host)
    # The flight recorder bodies, and the address of a trace span.
    body, fired = scrub_content(params)
    assert fired
    _assert_hidden(json.dumps(body), host)
    for span_url in (safe_url, encoded_safe_url):
        for form in (url, httpx.URL(url)):
            _assert_hidden(span_url(form))


@_EACH_URL
@pytest.mark.parametrize(
    "write",
    [
        lambda url: url.removeprefix("https://"),
        lambda url: url.replace("/", "\\/"),
        lambda url: json.dumps({"url": url}).replace("&", "\\u0026"),
        lambda url: json.dumps(json.dumps({"url": url.replace("/", "\\/")})),
        lambda url: "https://example.com/go?next=" + quote(url, safe=""),
        lambda url: "https://example.com/go?next=" + quote(quote(url, safe=""), safe=""),
        lambda url: f"['{url}','{url}']",
        lambda url: f"[the channel]({url})",
        lambda url: f"https://user@{url.removeprefix('https://')}",
    ],
    ids=[
        "no-scheme",
        "json-slash",
        "json-ampersand",
        "json-in-json",
        "encoded",
        "encoded-twice",
        "quoted-list",
        "markdown",
        "user-part",
    ],
)
def test_other_ways_to_write_the_address_hide_the_key(url: str, host: str, write: Any) -> None:
    del host
    _assert_hidden(hide_url_secrets(write(url)))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (_SLACK, "https://hooks.slack.com/[REDACTED:url_secret]"),
        (f'{{"url": "{_SLACK}"}}', '{"url": "https://hooks.slack.com/[REDACTED:url_secret]"}'),
        (
            f"POST /services/T00MADEUP/B00MADEUP/{_SLACK_KEY} HTTP/1.1",
            "POST /services/[REDACTED:url_secret] HTTP/1.1",
        ),
        (f"POST /hooks/{_MM_KEY} HTTP/1.1", "POST /hooks/[REDACTED:url_secret] HTTP/1.1"),
        (
            f"https://chat.example.com/hooks/{_MM_KEY}?x=1",
            "https://chat.example.com/hooks/[REDACTED:url_secret]?x=1",
        ),
    ],
)
def test_the_rest_of_the_text_stays_and_a_second_run_changes_nothing(
    text: str, expected: str
) -> None:
    assert hide_url_secrets(text) == expected
    assert hide_url_secrets(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "hooks.slack.com",
        "https://hooks.slack.com/",
        "https://api.github.com/repos/owner/repo/hooks/12345678",
        "https://chat.example.com/hooks/",
        "https://outlook.office.com/mail/inbox",
        "https://management.azure.com/subscriptions/made-up/resourceGroups/rg",
        "/services/telemetry/reports",
        "see docs/hooks/how-to-write-a-commit-hook.md",
    ],
)
def test_other_addresses_stay_as_they_are(text: str) -> None:
    assert hide_url_secrets(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "/hooks/" * 100_000,
        "hooks.slack.com/" * 50_000,
        "hooks.slack.com/" + "\\" * 500_000,
        "%25" * 200_000 + "2Fhooks",
        f"{_SLACK} " * 10_000,
    ],
    ids=["hooks", "slack-hosts", "backslashes", "percent", "many-links"],
)
def test_the_scan_is_fast_on_long_text(text: str) -> None:
    started = time.perf_counter()
    secret_spans(NAMED_PATTERNS["url_secret"], text)
    assert time.perf_counter() - started < wallclock_limit(2.0)
