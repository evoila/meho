# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A trace hides a secret inside a YAML, XML or INI text, and matches op ids in any case.

Two gaps of the flight-recorder trace scrub:

* ``scrub_content`` hid a ``"password": "..."`` pair written as JSON, but not
  ``password: ...`` in a YAML file, ``<password>...</password>`` in XML or
  ``password = ...`` in an INI file sent as one string (a ConfigMap value,
  a vendor config export). The normal answer hides those
  (``redaction/secret_text.py``); the trace now does too.
* ``SECRET_FAMILY_PATTERNS`` were matched case-sensitively, so
  ``POST:/api/Session`` recorded its body while ``POST:/api/session`` did not.

The secret is made up and built from pieces, so secret scanners do not flag
this file.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import respx
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.adapters import HttpConnector
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import DispatchTrace, DispatchTraceSpan, Tenant
from meho_backplane.flight_recorder import capture
from meho_backplane.flight_recorder.config import reset_flight_recorder_config_cache_for_testing
from meho_backplane.redaction.flight_recorder import (
    classify_body_exclusion,
    redact_body,
    redact_query,
    redact_span,
)
from meho_backplane.redaction.flight_recorder._content import scrub_content
from meho_backplane.redaction.secret_assignments import hide_secret_assignments
from meho_backplane.settings import get_settings
from tests._time_limits import check_time_limit

_BASE_URL = "https://vendor.example.com"

#: A made-up secret, built from pieces.
_SENTINEL = "Sntl" + "Qx7v" + "Pw93" + "Made"

_YAML_TEXT = "db:\n  host: db.example.com\n  dbPassword: " + _SENTINEL + "\n  port: 5432\n"
_XML_TEXT = "<config><user>svc</user><password>" + _SENTINEL + "</password></config>"
_INI_TEXT = "[database]\nhost = db.example.com\npassword = " + _SENTINEL + "\n"

#: Each text above as the trace keeps it.
_HIDDEN = {
    _YAML_TEXT: (
        'db:\n  host: db.example.com\n  dbPassword: "[REDACTED:param_name]"\n  port: 5432\n'
    ),
    _XML_TEXT: "<config><user>svc</user><password>[REDACTED:param_name]</password></config>",
    _INI_TEXT: "[database]\nhost = db.example.com\npassword = [REDACTED:param_name]\n",
}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_flight_recorder_config_cache_for_testing()
    yield
    get_settings.cache_clear()
    reset_flight_recorder_config_cache_for_testing()


# --------------------------------------------------------------------------
# scrub_content: secrets inside a text
# --------------------------------------------------------------------------


@pytest.mark.parametrize("text", [_YAML_TEXT, _XML_TEXT, _INI_TEXT], ids=["yaml", "xml", "ini"])
def test_scrub_content_hides_a_secret_in_a_text_leaf(text: str) -> None:
    payload = {"kind": "ConfigMap", "data": {"app.conf": text}}

    scrubbed, fired = scrub_content(payload)

    assert fired is True
    assert _SENTINEL not in repr(scrubbed)
    assert scrubbed["kind"] == "ConfigMap"
    # The rest of the text stays readable for debugging.
    assert scrubbed["data"]["app.conf"] == _HIDDEN[text]


@pytest.mark.parametrize("text", [_YAML_TEXT, _XML_TEXT, _INI_TEXT], ids=["yaml", "xml", "ini"])
def test_scrub_content_hides_a_secret_in_a_bare_string(text: str) -> None:
    # A header value or a query value reaches the scrub as a bare string.
    scrubbed, fired = scrub_content(text)

    assert fired is True
    assert _SENTINEL not in scrubbed


def test_scrub_content_hides_a_secret_in_a_text_inside_a_list() -> None:
    scrubbed, fired = scrub_content([{"files": [_YAML_TEXT, "plain line"]}])

    assert fired is True
    assert _SENTINEL not in repr(scrubbed)
    assert scrubbed[0]["files"][1] == "plain line"


def test_scrub_content_hides_a_secret_in_broken_yaml() -> None:
    # Not valid YAML: the line step still finds the secret line.
    text = "db: [unclosed\npassword: " + _SENTINEL + "\n"

    scrubbed, fired = scrub_content({"note": text})

    assert fired is True
    assert _SENTINEL not in repr(scrubbed)


def test_scrub_content_keeps_a_text_without_a_secret() -> None:
    payload = {"data": {"app.yaml": "db:\n  host: db.example.com\n  port: 5432\n"}}

    scrubbed, fired = scrub_content(payload)

    assert fired is False
    assert scrubbed == payload


@pytest.mark.parametrize(
    "payload",
    ["", None, 0, 12.5, True, {}, [], {"empty": ""}, {"none": None}, ["", None]],
    ids=repr,
)
def test_scrub_content_edge_inputs_pass_through(payload: Any) -> None:
    scrubbed, fired = scrub_content(payload)

    assert fired is False
    assert scrubbed == payload


def test_scrub_content_hides_a_secret_in_a_text_twice_the_same() -> None:
    once, _ = scrub_content({"data": _YAML_TEXT})
    twice, fired = scrub_content(once)

    assert twice == once
    assert fired is False


# --------------------------------------------------------------------------
# key = value lines (INI, .env)
# --------------------------------------------------------------------------

_M = "[REDACTED:param_name]"


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (
            "[aws]\naws_secret_access_key = " + _SENTINEL + "\n",
            "[aws]\naws_secret_access_key = " + _M + "\n",
        ),
        ("dbPassword = " + _SENTINEL, "dbPassword = " + _M),
        (
            "[app]\nsecretToken=" + _SENTINEL + "\nuser=svc",
            "[app]\nsecretToken=" + _M + "\nuser=svc",
        ),
        ("passphrase = " + _SENTINEL, "passphrase = " + _M),
        ('db_password = "word1 ' + _SENTINEL + ' word2"', "db_password = " + _M),
        ("db_password = '" + _SENTINEL + "' ; rotate monthly", "db_password = " + _M),
        ("password = " + _SENTINEL + " # rotate monthly", "password = " + _M),
        ("password = " + _SENTINEL[:5], "password = " + _M),
        ("Admin Password = " + _SENTINEL, "Admin Password = " + _M),
        ("  password\t=\t" + _SENTINEL, "  password\t=\t" + _M),
        ("# password = " + _SENTINEL + "\nhost = h", "# password = " + _M + "\nhost = h"),
        ("; token = " + _SENTINEL + "\nhost = h", "; token = " + _M + "\nhost = h"),
        ("export DB_PASSWORD=" + _SENTINEL + "\necho ok", "export DB_PASSWORD=" + _M + "\necho ok"),
        (
            "[s]\r\npassword = " + _SENTINEL + "\r\nuser = u",
            "[s]\r\npassword = " + _M + "\r\nuser = u",
        ),
        (
            "password =\n    " + _SENTINEL + "\n    more\nhost = h",
            "password =" + _M + "\nhost = h",
        ),
        (
            "password = first\n  " + _SENTINEL + "\n\nhost = h",
            "password = " + _M + "\n\nhost = h",
        ),
    ],
    ids=[
        "aws-key",
        "camel-case",
        "no-spaces",
        "passphrase",
        "double-quoted-with-spaces",
        "single-quoted-with-note",
        "hash-note",
        "short-value",
        "key-with-space",
        "tabs",
        "hash-comment",
        "semicolon-comment",
        "export",
        "crlf",
        "value-on-next-lines",
        "value-goes-on",
    ],
)
def test_scrub_content_hides_a_secret_assignment(text: str, kept: str) -> None:
    scrubbed, fired = scrub_content({"c.ini": text})

    assert fired is True
    assert scrubbed == {"c.ini": kept}
    assert _SENTINEL[:5] not in repr(scrubbed)


@pytest.mark.parametrize(
    "text",
    [
        "host = db.example.com\nport = 5432",
        "password =",
        "password = ",
        "password = true",
        "password = null",
        "password = " + _M,
        "if password == other",
        "user=svc password",
        "=" * 10_000,
        "a" * 10_000 + " = b",
    ],
    ids=[
        "plain-keys",
        "empty",
        "empty-with-space",
        "true",
        "null",
        "already-hidden",
        "comparison",
        "secret-word-after-the-equals",
        "only-equals",
        "long-key",
    ],
)
def test_scrub_content_keeps_an_assignment_without_a_secret(text: str) -> None:
    scrubbed, fired = scrub_content({"c.ini": text})

    assert fired is False
    assert scrubbed == {"c.ini": text}


@pytest.mark.parametrize(
    "key", ["API Key", "Secret Key", "Client Secret", "Access Token", "Private Key", "db\tpassword"]
)
def test_scrub_content_hides_a_secret_under_a_key_with_spaces(key: str) -> None:
    scrubbed, fired = scrub_content({"c.ini": f"[app]\n{key} = {_SENTINEL}\nhost = h"})

    assert fired is True
    assert scrubbed == {"c.ini": f"[app]\n{key} = {_M}\nhost = h"}


@pytest.mark.parametrize(
    "text",
    [
        "pwd=" + _SENTINEL,
        "PWD = " + _SENTINEL,
        "pwd = " + _SENTINEL + "/tmp",
        "pwd = /abc",
        "pwd=/abc",
        "Pwd = /abc",
        "Pwd=/abc",
        "pWd=/abc",
        "export pwd=/abc",
        "PWD = /abc",
        "# PWD=/abc",
        'PWD="/abc"',
        "APP_PWD=/abc",
    ],
    ids=[
        "lower-no-slash",
        "upper-no-slash",
        "lower-trailing-slash",
        "lower-spaced-slash-short",
        "lower-nospace-slash-short",
        "mixed-spaced-slash-short",
        "mixed-nospace-slash-short",
        "weird-case-slash-short",
        "export-lower-slash-short",
        "upper-spaced-slash-short",
        "commented-upper-slash-short",
        "quoted-upper-slash-short",
        "prefixed-upper-slash-short",
    ],
)
def test_scrub_content_hides_a_pwd_value_that_is_not_a_folder(text: str) -> None:
    scrubbed, fired = scrub_content({"c.ini": text})

    assert fired is True
    assert _SENTINEL not in repr(scrubbed)
    assert "/abc" not in repr(scrubbed)
    assert _M in scrubbed["c.ini"]


def _dsn(*pairs: tuple[str, str]) -> str:
    return ";".join(f"{key}={value}" for key, value in pairs)


@pytest.mark.parametrize(
    ("field", "value", "secret"),
    [
        ("url", "https://db.example.com/connect?user=u&pwd=/abc", "/abc"),
        ("url", "https://db.example.com/connect?user=u&pwd=%2Fabc", "%2Fabc"),
        ("url", "https://db.example.com/connect?user=u&Pwd=/abc", "/abc"),
        ("dsn", _dsn(("Server", "db"), ("Uid", "u"), ("pwd", "/abc"), ("Encrypt", "yes")), "/abc"),
        ("dsn", _dsn(("Server", "db"), ("Uid", "u"), ("Pwd", "/abc"), ("Encrypt", "yes")), "/abc"),
        ("dsn", _dsn(("pwd", "/abc"), ("Server", "db"), ("Uid", "u")), "/abc"),
    ],
    ids=[
        "url-query-lower-slash",
        "url-query-encoded-slash",
        "url-query-mixed-slash",
        "conn-str-lower-slash",
        "conn-str-mixed-slash",
        "conn-str-leading-pwd-slash",
    ],
)
def test_scrub_content_hides_pwd_in_url_query_and_connection_strings(
    field: str, value: str, secret: str
) -> None:
    scrubbed, fired = scrub_content({field: value})

    assert fired is True
    assert secret not in repr(scrubbed)


def test_redact_query_hides_lowercase_pwd_slash_in_unsafe_and_safe_params() -> None:
    unsafe = redact_query({"user": "u", "pwd": "/abc"}, safe_names=("user",))
    assert unsafe.uncertain is False
    assert unsafe.value == "user=u&pwd=[redacted]"

    safe_carrying_ini = redact_query({"note": "pwd=/abc"}, safe_names=("note",))
    assert safe_carrying_ini.uncertain is False
    assert "/abc" not in (safe_carrying_ini.value or "")
    assert _M in (safe_carrying_ini.value or "")


@pytest.mark.parametrize(
    "text",
    [
        "PWD=/srv/app",
        "export PWD=/srv/app",
        "OLDPWD=/home/svc\nHOME=/home/svc",
        "  PWD=/srv/app",
    ],
    ids=["upper-pwd", "export-upper-pwd", "oldpwd", "indented-upper-pwd"],
)
def test_the_key_value_step_keeps_the_working_folder(text: str) -> None:
    # ``env`` prints the shell's working folder as uppercase PWD/OLDPWD; it is no password.
    assert hide_secret_assignments(text) == text


@pytest.mark.parametrize("text", ["PWD=/tmp", "OLDPWD=/home/svc"])
def test_scrub_content_keeps_short_uppercase_working_folder(text: str) -> None:
    scrubbed, fired = scrub_content({"env": text})

    assert fired is False
    assert scrubbed == {"env": text}


@pytest.mark.parametrize(
    "line",
    [
        "--passwd=" + _SENTINEL + " --host db.example.com",
        "mysqladmin --password=" + _SENTINEL + " --host db.example.com status",
        "tool --client-secret=" + _SENTINEL + " --region eu-1 run",
    ],
)
def test_a_command_line_option_is_left_to_the_command_line_step(line: str) -> None:
    # The option's value is hidden by the command-line step; the words after
    # it stay readable, so the key = value step does not take the line.
    scrubbed, _fired = scrub_content(line)

    assert _SENTINEL not in scrubbed
    assert hide_secret_assignments(line) == line
    assert scrubbed.endswith(line.rsplit(_SENTINEL, 1)[1])


def test_hiding_assignments_is_linear_in_the_text_size() -> None:
    # Many keys with spaces and no equals sign: each line is read once.
    text = ("password " * 50 + "\n") * 2_000 + "password = " + _SENTINEL

    assert hide_secret_assignments(text).endswith("password = " + _M)


# --------------------------------------------------------------------------
# key = value: a value over more lines, a byte order mark
# --------------------------------------------------------------------------

#: The second line of a value over more lines: a made-up secret.
_TAIL = "Tail" + "Cnry" + "79Zq"

_MULTILINE = [
    (
        'PASSWORD="first\n' + _TAIL + '"\nUSER=svc',
        "PASSWORD=" + _M + "\nUSER=svc",
    ),
    (
        "PASSWORD='first\n" + _TAIL + "'\nUSER=svc",
        "PASSWORD=" + _M + "\nUSER=svc",
    ),
    (
        "PASSWORD=first\\\n" + _TAIL + "\nUSER=svc",
        "PASSWORD=" + _M + "\nUSER=svc",
    ),
    (
        "[app]\npassword = first\n\n  " + _TAIL + "\nhost = h",
        "[app]\npassword = " + _M + "\nhost = h",
    ),
    (
        "[app]\npassword = first\n# note\n  " + _TAIL + "\nhost = h",
        "[app]\npassword = " + _M + "\nhost = h",
    ),
    (
        "\ufeffpassword = " + _TAIL + "\nhost = h",
        "\ufeffpassword = " + _M + "\nhost = h",
    ),
]
_MULTILINE_IDS = [
    "double-quoted-over-two-lines",
    "single-quoted-over-two-lines",
    "backslash-at-line-end",
    "indented-after-a-blank-line",
    "indented-after-a-comment-line",
    "byte-order-mark-on-line-one",
]


@pytest.mark.parametrize(("text", "kept"), _MULTILINE, ids=_MULTILINE_IDS)
def test_scrub_content_hides_a_value_over_more_lines(text: str, kept: str) -> None:
    scrubbed, fired = scrub_content({"c.env": text})

    assert fired is True
    assert scrubbed == {"c.env": kept}
    assert _TAIL not in repr(scrubbed)


@pytest.mark.parametrize(("text", "kept"), _MULTILINE, ids=_MULTILINE_IDS)
def test_redact_body_hides_a_value_over_more_lines(text: str, kept: str) -> None:
    out = redact_body({"files": {"c.env": text}}, content_type="application/json")

    assert out.value == {"files": {"c.env": kept}}
    assert _TAIL not in repr(out.value)


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ('PASSWORD="first\n' + _TAIL, "PASSWORD=" + _M),
        ('PASSWORD="a\\"\n' + _TAIL + '"\nUSER=svc', "PASSWORD=" + _M + "\nUSER=svc"),
        ('PASSWORD="first\r\n' + _TAIL + '"\r\nUSER=svc', "PASSWORD=" + _M + "\r\nUSER=svc"),
        ("PASSWORD=first\\\n\\\n" + _TAIL + "\nUSER=svc", "PASSWORD=" + _M + "\nUSER=svc"),
        ("password = first\n\n\nhost = h", "password = " + _M + "\n\n\nhost = h"),
        ("password = first\n# note\nhost = h", "password = " + _M + "\n# note\nhost = h"),
        ("password = first\n\n", "password = " + _M + "\n\n"),
        ("# password = first\n\n  user = svc", "# password = " + _M + "\n\n  user = svc"),
    ],
    ids=[
        "no-closing-quote-runs-to-the-end",
        "quote-after-a-backslash-does-not-close",
        "crlf-inside-quotes",
        "two-backslash-lines",
        "blank-lines-then-a-key",
        "comment-then-a-key",
        "blank-lines-at-the-end",
        "commented-key-takes-no-lines-after-a-blank",
    ],
)
def test_the_key_value_step_ends_a_value_over_more_lines(text: str, kept: str) -> None:
    assert hide_secret_assignments(text) == kept


def test_an_empty_quoted_value_over_more_lines_stays() -> None:
    text = 'PASSWORD="\n"\nUSER=svc'

    assert hide_secret_assignments(text) == text


#: Values whose next line would leak: Windows line ends, and a comment line
#: inside a value that would else stay.
_NEXT_LINE_LEAKS = [
    (
        "password=first\\\r\n" + _TAIL + "\r\nUSER=svc",
        "password=" + _M + "\r\nUSER=svc",
    ),
    (
        "# password = first\r\n  " + _TAIL + "\r\nhost = h",
        "# password = " + _M + "\r\nhost = h",
    ),
    (
        "[app]\npassword =\n# token = " + _TAIL + "\n  true\nhost = h",
        "[app]\npassword =" + _M + "\nhost = h",
    ),
    (
        "[app]\r\npassword =\r\n# token = " + _TAIL + "\r\n  true\r\nhost = h",
        "[app]\r\npassword =" + _M + "\r\nhost = h",
    ),
    (
        "# password = first\n#   " + _TAIL + "\n# host = h",
        "# password = " + _M + "\n# host = h",
    ),
    (
        "; password = first\n;   " + _TAIL + "\n; host = h",
        "; password = " + _M + "\n; host = h",
    ),
    (
        "# password = first\r\n#   " + _TAIL + "\r\n# host = h",
        "# password = " + _M + "\r\n# host = h",
    ),
    (
        "; password = first\r\n;   " + _TAIL + "\r\n; host = h",
        "; password = " + _M + "\r\n; host = h",
    ),
    (
        "# API Key = first\n#\t" + _TAIL + "\n# host = h",
        "# API Key = " + _M + "\n# host = h",
    ),
    (
        "\tpassword = first\n  " + _TAIL + "\n\thost = h",
        "\tpassword = " + _M + "\n\thost = h",
    ),
    (
        "\tpassword = first\n    " + _TAIL + "\n\thost = h",
        "\tpassword = " + _M + "\n\thost = h",
    ),
    (
        "\tpassword = first\n        " + _TAIL + "\n\thost = h",
        "\tpassword = " + _M + "\n\thost = h",
    ),
    (
        "#\tpassword = first\n#  " + _TAIL + "\n# host = h",
        "#\tpassword = " + _M + "\n# host = h",
    ),
    (
        "#\tpassword = first\n#    " + _TAIL + "\n# host = h",
        "#\tpassword = " + _M + "\n# host = h",
    ),
    (
        "#\tpassword = first\n#        " + _TAIL + "\n# host = h",
        "#\tpassword = " + _M + "\n# host = h",
    ),
]
_NEXT_LINE_LEAKS_IDS = [
    "crlf-backslash-at-line-end",
    "crlf-commented-key-then-an-indented-line",
    "comment-line-inside-a-kept-value",
    "crlf-comment-line-inside-a-kept-value",
    "commented-hash-continuation",
    "commented-semicolon-continuation",
    "crlf-commented-hash-continuation",
    "crlf-commented-semicolon-continuation",
    "commented-tab-continuation",
    "tab-key-2-space-continuation",
    "tab-key-4-space-continuation",
    "tab-key-8-space-continuation",
    "commented-tab-key-2-space-continuation",
    "commented-tab-key-4-space-continuation",
    "commented-tab-key-8-space-continuation",
]


@pytest.mark.parametrize(("text", "kept"), _NEXT_LINE_LEAKS, ids=_NEXT_LINE_LEAKS_IDS)
def test_the_key_value_step_hides_the_next_line_too(text: str, kept: str) -> None:
    out = hide_secret_assignments(text)

    assert out == kept
    assert _TAIL not in out
    assert hide_secret_assignments(out) == out


@pytest.mark.parametrize(("text", "kept"), _NEXT_LINE_LEAKS, ids=_NEXT_LINE_LEAKS_IDS)
def test_redact_span_hides_the_next_line_too(text: str, kept: str) -> None:
    out = redact_span(
        op_id="svc.configs.get",
        method="GET",
        request_body={"c.ini": text},
        response_body={"files": {"c.ini": text}},
        request_content_type="application/json",
        response_content_type="application/json",
    )

    assert out.body_recorded is True
    assert out.request_body == {"c.ini": kept}
    assert out.response_body == {"files": {"c.ini": kept}}
    assert _TAIL not in repr(out)


@pytest.mark.parametrize(
    "text",
    [
        "[app]\npassword =\n# note\nhost = h",
        "[app]\r\npassword =\r\n# note\r\nhost = h",
        "[app]\npassword =\n\n  true\nhost = h",
    ],
    ids=[
        "comment-after-an-empty-value",
        "crlf-comment-after-an-empty-value",
        "kept-word-over-a-blank-line",
    ],
)
def test_a_kept_value_without_a_comment_inside_stays(text: str) -> None:
    assert hide_secret_assignments(text) == text


def test_a_byte_order_mark_only_counts_before_line_one() -> None:
    # A byte order mark inside the text is no line start: the key stays.
    text = "host = h\n\ufeffpassword = " + _TAIL

    assert hide_secret_assignments(text) == text


def test_hiding_values_over_more_lines_is_linear_in_the_text_size() -> None:
    # Quoted values over two lines and a long run of commented keys: each
    # line is read a fixed number of times.
    quotes = ('PASSWORD="' + _TAIL + "\n") * 10_000
    comments = "password = x\n" + "# password = y\n" * 10_000

    assert hide_secret_assignments(quotes) == ("PASSWORD=" + _M + "\n") * 5_000
    assert hide_secret_assignments(comments).count(_M) == 10_001


# --------------------------------------------------------------------------
# INI secrets inside JSON-encoded strings (escaped, multiline, nested, ReDoS)
# --------------------------------------------------------------------------

_JSON_INI_CASES = [
    (
        "[db]\npassword = " + _SENTINEL + "\nhost = db.example.com",
        "[db]\npassword = " + _M + "\nhost = db.example.com",
    ),
    (
        "[app]\nsecret = "
        + _SENTINEL
        + "\ntoken = "
        + _TAIL
        + "\napi_key = "
        + _SENTINEL[:6]
        + "\nhost = h",
        "[app]\nsecret = " + _M + "\ntoken = " + _M + "\napi_key = " + _M + "\nhost = h",
    ),
    (
        "[app]\nAPI Key = " + _SENTINEL + "\nClient Secret = " + _TAIL + "\nhost = h",
        "[app]\nAPI Key = " + _M + "\nClient Secret = " + _M + "\nhost = h",
    ),
    (
        '[db]\npassword = "word1 \\"quoted\\" ' + _SENTINEL + '"\nhost = h',
        "[db]\npassword = " + _M + "\nhost = h",
    ),
    (
        '[db]\npassword = "first\n' + _TAIL + '"\nhost = h',
        "[db]\npassword = " + _M + "\nhost = h",
    ),
    (
        "[db]\npassword = 'first\n" + _TAIL + "'\nhost = h",
        "[db]\npassword = " + _M + "\nhost = h",
    ),
    (
        "[db]\npassword = first\n  " + _TAIL + "\nhost = h",
        "[db]\npassword = " + _M + "\nhost = h",
    ),
    (
        "[db]\npassword = first\n# note\n  " + _TAIL + "\nhost = h",
        "[db]\npassword = " + _M + "\nhost = h",
    ),
    (
        "[db]\npassword = first\\\n" + _TAIL + "\nhost = h",
        "[db]\npassword = " + _M + "\nhost = h",
    ),
    (
        "[db]\r\npassword = first\\\r\n" + _TAIL + "\r\nhost = h",
        "[db]\r\npassword = " + _M + "\r\nhost = h",
    ),
    (
        "[db]\n# password = first\n#   " + _TAIL + "\n# host = h",
        "[db]\n# password = " + _M + "\n# host = h",
    ),
    (
        "[db]\n; password = first\n;   " + _TAIL + "\n; host = h",
        "[db]\n; password = " + _M + "\n; host = h",
    ),
    (
        "[db]\npwd = /" + _TAIL[:5] + "\npwd=/" + _TAIL[:5] + "\nPwd = /" + _TAIL[:5],
        "[db]\npwd = " + _M + "\npwd=" + _M + "\nPwd = " + _M,
    ),
    (
        "export DB_PASSWORD=" + _SENTINEL + "\nPWD=/srv/app",
        "export DB_PASSWORD=" + _M + "\nPWD=/srv/app",
    ),
    (
        "[db]\n\tpassword = first\n    " + _TAIL + "\n\thost = h",
        "[db]\n\tpassword = " + _M + "\n\thost = h",
    ),
]
_JSON_INI_IDS = [
    "basic-password",
    "secret-token-api-key",
    "spaced-keys",
    "escaped-quotes",
    "double-quoted-multiline",
    "single-quoted-multiline",
    "indented-multiline",
    "comment-plus-indented-multiline",
    "backslash-continuation",
    "crlf-backslash-continuation",
    "commented-hash-multiline",
    "commented-semicolon-multiline",
    "lowercase-and-mixed-pwd-slash",
    "export-plus-shell-pwd-kept",
    "tab-key-4-space-continuation-in-json",
]


@pytest.mark.parametrize(("ini", "kept_ini"), _JSON_INI_CASES, ids=_JSON_INI_IDS)
def test_scrub_content_hides_ini_secrets_inside_json_string(ini: str, kept_ini: str) -> None:
    encoded = json.dumps({"file": ini})

    # The assignment step preserves valid JSON and keeps plain lines/shell PWD intact.
    step_out = hide_secret_assignments(encoded)
    assert json.loads(step_out) == {"file": kept_ini}
    assert hide_secret_assignments(step_out) == step_out

    payload = {"note": encoded}
    scrubbed, fired = scrub_content(payload)

    assert fired is True
    assert _SENTINEL not in repr(scrubbed)
    assert _TAIL not in repr(scrubbed)
    assert _TAIL[:5] not in repr(scrubbed)
    # Idempotent on second pass.
    twice, fired_twice = scrub_content(scrubbed)
    assert twice == scrubbed
    assert fired_twice is False


def test_scrub_content_hides_ini_secrets_in_nested_json_and_arrays_and_yaml() -> None:
    ini = f"[db]\npassword = first\n  {_TAIL}\nAPI Key = {_SENTINEL}\npwd = /abc\nhost = h"
    expected_ini = f"[db]\npassword = {_M}\nAPI Key = {_M}\npwd = {_M}\nhost = h"

    # Double-nested JSON object.
    nested = {"note": json.dumps({"inner": json.dumps({"file": ini})})}
    out_nested, fired_nested = scrub_content(nested)
    assert fired_nested is True
    assert _TAIL not in repr(out_nested)
    assert _SENTINEL not in repr(out_nested)
    assert "/abc" not in repr(out_nested)
    assert json.loads(json.loads(out_nested["note"])["inner"]) == {"file": expected_ini}

    # JSON array without any ':' (would bypass YAML ':' pre-check).
    arr = {"note": json.dumps([ini, "plain line"])}
    out_arr, fired_arr = scrub_content(arr)
    assert fired_arr is True
    assert json.loads(out_arr["note"]) == [expected_ini, "plain line"]

    # Bare JSON-encoded string leaf.
    bare = json.dumps(ini)
    out_bare, fired_bare = scrub_content(bare)
    assert fired_bare is True
    assert json.loads(out_bare) == expected_ini

    # Unicode-escaped '=' (\u003d) and newline (\u000a) inside JSON string.
    unicode_escaped = '{"file": "[db]\\u000apassword \\u003d ' + _SENTINEL + '\\u000ahost = h"}'
    out_uni, fired_uni = scrub_content({"note": unicode_escaped})
    assert fired_uni is True
    assert _SENTINEL not in repr(out_uni)
    assert json.loads(out_uni["note"]) == {"file": f"[db]\npassword = {_M}\nhost = h"}

    # JSON string inside a YAML scalar and YAML inside a JSON string.
    yaml_in_json = {
        "note": json.dumps({"cfg": f"data:\n  app.ini: |\n    password = {_SENTINEL}\n"})
    }
    out_yj, fired_yj = scrub_content(yaml_in_json)
    assert fired_yj is True
    assert _SENTINEL not in repr(out_yj)

    json_in_yaml = {"note": f"data:\n  blob: {json.dumps(json.dumps({'file': ini}))}\n"}
    out_jy, fired_jy = scrub_content(json_in_yaml)
    assert fired_jy is True
    assert _TAIL not in repr(out_jy)
    assert _SENTINEL not in repr(out_jy)
    assert "/abc" not in repr(out_jy)

    # Truncated JSON string inside a vendor error message.
    truncated = {"error": f'failed parsing: {{"file": "[db]\\nAPI Key = {_SENTINEL}'}
    out_trunc, fired_trunc = scrub_content(truncated)
    assert fired_trunc is True
    assert _SENTINEL not in repr(out_trunc)
    assert f"API Key = {_M}" in out_trunc["error"]


def test_deeply_nested_json_encoded_ini_fails_closed() -> None:
    payload_str = f"[db]\npassword = {_SENTINEL}"
    for _ in range(6):
        payload_str = json.dumps({"wrap": payload_str})

    scrubbed, fired = scrub_content({"note": payload_str})

    assert fired is True
    assert _SENTINEL not in repr(scrubbed)
    assert _M in scrubbed["note"]
    # Second pass is stable.
    twice, fired_twice = scrub_content(scrubbed)
    assert twice == scrubbed
    assert fired_twice is False


@pytest.mark.parametrize(
    "payload",
    [
        {"note": json.dumps({"file": "[db]\nhost = db.example.com\nport = 5432\nuser = svc"})},
        {"note": json.dumps({"msg": "a = b and c = d"})},
        {"note": json.dumps({"code": "if password == other:\n    pass"})},
        {
            "note": json.dumps(
                {"file": f"[db]\npassword = \ntoken = true\nsecret = null\napi_key = {_M}"}
            )
        },
        {"note": json.dumps({"env": "OLDPWD=/home/svc\nHOME=/home/svc"})},
        {"note": 'ordinary "quoted = text" with no secret key'},
        {"note": json.dumps({"a": 'plain "quoted" value', "b": "host = db.example.com"})},
    ],
    ids=[
        "plain-ini-in-json",
        "plain-sentence-in-json",
        "equality-comparison-in-json",
        "kept-values-in-json",
        "shell-working-folders-in-json",
        "ordinary-quoted-text",
        "escaped-quotes-plain-in-json",
    ],
)
def test_scrub_content_keeps_ordinary_non_secret_json_text_unchanged(
    payload: dict[str, Any],
) -> None:
    scrubbed, fired = scrub_content(payload)

    assert fired is False
    assert scrubbed == payload


def test_assignment_step_keeps_shell_working_folders_inside_json_unchanged() -> None:
    encoded = json.dumps({"env": "PWD=/srv/app\nOLDPWD=/home/svc\nHOME=/home/svc"})
    assert hide_secret_assignments(encoded) == encoded


def test_redact_span_and_redact_body_hide_json_ini_and_lowercase_pwd() -> None:
    ini = f"[db]\npassword = first\n  {_TAIL}\nAPI Key = {_SENTINEL}\npwd = /abc\nhost = h"
    expected_ini = f"[db]\npassword = {_M}\nAPI Key = {_M}\npwd = {_M}\nhost = h"
    body = {"note": json.dumps({"file": ini}), "err": "pwd=/abc"}

    body_out = redact_body(body, content_type="application/json")
    assert body_out.uncertain is False
    assert _TAIL not in repr(body_out.value)
    assert _SENTINEL not in repr(body_out.value)
    assert "/abc" not in repr(body_out.value)
    assert json.loads(body_out.value["note"]) == {"file": expected_ini}

    span_out = redact_span(
        op_id="svc.configs.get",
        method="POST",
        request_body=body,
        response_body={"error": json.dumps({"detail": ini})},
        request_content_type="application/json",
        response_content_type="application/json",
    )
    assert span_out.body_recorded is True
    assert span_out.uncertain is False
    assert _TAIL not in repr(span_out)
    assert _SENTINEL not in repr(span_out)
    assert "/abc" not in repr(span_out)
    assert json.loads(span_out.request_body["note"]) == {"file": expected_ini}
    assert json.loads(span_out.response_body["error"]) == {"detail": expected_ini}


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (
            f'failed parsing: {{"file": "[db]\\npassword = {_SENTINEL}\\nname = caf\\u00',
            _SENTINEL,
        ),
        (
            f'failed parsing: {{"file": "[db]\\nre = \\d+\\npassword = {_SENTINEL}\\n"}}',
            _SENTINEL,
        ),
        (
            f'["[db]\\nAPI Key = {_SENTINEL}\\nhost\t= h"]',
            _SENTINEL,
        ),
        (
            f'failed parsing: {{"file": "dbPassword = {_SENTINEL}',
            _SENTINEL,
        ),
        (
            f'failed parsing: {{"file": "API Key = {_SENTINEL}',
            _SENTINEL,
        ),
        (
            f'failed parsing: {{"file": "jwtSecret = {_SENTINEL}',
            _SENTINEL,
        ),
        (
            f'failed parsing: {{"file": "encryptionKey = {_SENTINEL}',
            _SENTINEL,
        ),
        (
            f'mount 5" ok; got ["[db]\\npassword = {_SENTINEL}\\nhost = h"]',
            _SENTINEL,
        ),
        (
            f'...me": "x", "file": "[db]\\npassword = {_SENTINEL}\\nhost = h"}}',
            _SENTINEL,
        ),
        (
            f'body: {{\\"file\\": \\"[db]\\\\npassword = {_SENTINEL}\\"}}',
            _SENTINEL,
        ),
        (
            f'{{"file": "API Key = ab\\q{_SENTINEL}',
            _SENTINEL,
        ),
    ],
    ids=[
        "truncated-inside-unicode-escape",
        "invalid-json-escape-with-secret",
        "raw-tab-in-json-array",
        "truncated-no-escape-db-password",
        "truncated-no-escape-api-key",
        "truncated-no-escape-jwt-secret",
        "truncated-no-escape-encryption-key",
        "stray-quote-earlier-on-line",
        "truncated-prefix-unpaired-quote",
        "escaped-json-object-in-plain-log",
        "unclosed-invalid-escape-no-line-hint",
    ],
)
def test_undecodable_or_raw_tab_json_strings_fail_closed_through_scrub_and_span(
    text: str, secret: str
) -> None:
    scrubbed, fired = scrub_content({"note": text})
    assert fired is True
    assert secret not in repr(scrubbed)
    assert _M in scrubbed["note"]
    # Second pass is idempotent.
    twice, fired_twice = scrub_content(scrubbed)
    assert twice == scrubbed
    assert fired_twice is False

    span_out = redact_span(
        op_id="svc.configs.get",
        method="POST",
        request_body={"note": text},
        response_body={"error": text},
        request_content_type="application/json",
        response_content_type="application/json",
    )
    assert span_out.body_recorded is True
    assert span_out.uncertain is False
    assert secret not in repr(span_out)
    assert _M in span_out.request_body["note"]
    assert _M in span_out.response_body["error"]


def test_raw_tab_in_json_array_preserves_plain_fields_while_hiding_secret() -> None:
    text = f'["[db]\\nAPI Key = {_SENTINEL}\\nhost\t= h"]'
    scrubbed, fired = scrub_content({"note": text})

    assert fired is True
    assert _SENTINEL not in repr(scrubbed)
    assert json.loads(scrubbed["note"]) == [f"[db]\nAPI Key = {_M}\nhost\t= h"]


@pytest.mark.slow_runner_tolerant
def test_json_string_assignment_scrubbing_is_linear_in_input_size() -> None:
    def _best(text: str) -> float:
        best = float("inf")
        for _ in range(3):
            started = time.perf_counter()
            hide_secret_assignments(text)
            best = min(best, time.perf_counter() - started)
        return best

    # 1. Unclosed quote followed by many escaped quotes and '=' (exercises _JSON_STRING).
    unclosed_small = '"' + '\\"' * 2_000 + "a=b"
    unclosed_large = '"' + '\\"' * 16_000 + "a=b"
    assert hide_secret_assignments(unclosed_large) == unclosed_large
    check_time_limit(
        _best(unclosed_large) / max(_best(unclosed_small), 1e-6),
        24,
        "unclosed quote with escaped quotes",
    )

    # 2. Alternating quote-backslash input with '=' (exercises _JSON_STRING and fails closed).
    alt_small = '"\\' * 2_500 + "a=b"
    alt_large = '"\\' * 20_000 + "a=b"
    alt_out = hide_secret_assignments(alt_large)
    assert alt_out == f'"{_M}'
    assert hide_secret_assignments(alt_out) == alt_out
    check_time_limit(
        _best(alt_large) / max(_best(alt_small), 1e-6),
        24,
        "alternating quote-backslash",
    )

    # 3. Large JSON-encoded INI with many lines and secret at end.
    ini_small = json.dumps({"file": ("host = db.example.com\n" * 500) + f"password = {_SENTINEL}"})
    ini_large = json.dumps(
        {"file": ("host = db.example.com\n" * 4_000) + f"password = {_SENTINEL}"}
    )
    assert _SENTINEL not in hide_secret_assignments(ini_large)
    check_time_limit(
        _best(ini_large) / max(_best(ini_small), 1e-6),
        24,
        "large JSON-encoded INI",
    )

    # 4. Many JSON string tokens containing '='.
    many_small = json.dumps([f"host=db{i}" for i in range(500)] + [f"pwd=/{_TAIL[:5]}"])
    many_large = json.dumps([f"host=db{i}" for i in range(4_000)] + [f"pwd=/{_TAIL[:5]}"])
    assert _TAIL[:5] not in hide_secret_assignments(many_large)
    check_time_limit(
        _best(many_large) / max(_best(many_small), 1e-6),
        24,
        "many JSON string tokens",
    )


# --------------------------------------------------------------------------
# SECRET_FAMILY_PATTERNS: any case
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "op_id",
    [
        "POST:/api/Session",
        "POST:/rest/com/vmware/cis/SESSION",
        "GET:/v1/Tokens/self",
        "POST:/api/Credentials",
        "POST:/SessionManager/Login",
        "PUT:/users/{id}/Password",
        "POST:/v1/OAuth/exchange",
        "Vault.Sys.Auth.Enable",
        "GET:/certs/server.PEM",
        "post:/v1/domains",
        "POST:/v1/Domains/Validations",
        "Get:/v1/sddcs/{id}/Spec",
    ],
)
def test_secret_family_patterns_match_in_any_case(op_id: str) -> None:
    result = classify_body_exclusion(op_id, delete_shaped_patterns=())

    assert result.excluded is True
    assert result.family == "secret-bearing"
    assert result.uncertain is False


@pytest.mark.parametrize("op_id", ["GET:/api/Nodes", "GET:/v1/Clusters/{id}", "Svc.Nodes.Get"])
def test_plain_op_in_upper_case_still_records_its_body(op_id: str) -> None:
    result = classify_body_exclusion(op_id, delete_shaped_patterns=())

    assert result.excluded is False


# --------------------------------------------------------------------------
# Through the vendor-call seam, for two tenants
# --------------------------------------------------------------------------


class _HttpConnector(HttpConnector):
    product = "test-http"

    async def auth_headers(self, target: Any, operator: Operator) -> dict[str, str]:
        return {}

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
        raise NotImplementedError


async def _seed_tenant() -> UUID:
    tenant_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            Tenant(
                id=tenant_id,
                slug=f"fr-text-{tenant_id.hex[:8]}",
                name="Trace text scrub tenant",
                flight_recorder_enabled=True,
            )
        )
        await session.commit()
    return tenant_id


async def _record_call(tenant_id: UUID, answer: dict[str, Any]) -> UUID:
    operator = Operator(
        sub=f"op-{tenant_id.hex[:8]}",
        name=None,
        email=None,
        raw_jwt="made-up-token",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    target = SimpleNamespace(
        name="test-target",
        host="vendor.example.com",
        port=443,
        id=str(uuid.uuid4()),
        tenant_id=str(tenant_id),
        auth_model="impersonation",
        verify_tls=True,
        tls_ca_pin=None,
        tls_server_name=None,
        extras={},
    )
    conn = _HttpConnector()
    audit_id = uuid.uuid4()
    handle = await capture.begin_dispatch_capture(
        audit_id=audit_id,
        operator=operator,
        target=target,
        descriptor=SimpleNamespace(op_id="svc.configs.get", tags=[], source_kind="ingested"),
        connector_id="test-http-1.x",
    )
    try:
        async with respx.mock(base_url=_BASE_URL) as mock:
            mock.get("/api/configs/1").respond(200, json=answer)
            result = await conn._get_json(target, "/api/configs/1", operator=operator)
    finally:
        await capture.end_dispatch_capture(handle)
        await conn.aclose()
    # The connector result itself is untouched; only the trace is scrubbed.
    assert result == answer
    return audit_id


async def _stored_trace(audit_id: UUID) -> tuple[DispatchTrace, list[DispatchTraceSpan]]:
    async with get_sessionmaker()() as session:
        header = (
            await session.execute(select(DispatchTrace).where(DispatchTrace.audit_id == audit_id))
        ).scalar_one()
        spans = (
            (
                await session.execute(
                    select(DispatchTraceSpan).where(DispatchTraceSpan.trace_id == header.id)
                )
            )
            .scalars()
            .all()
        )
        return header, list(spans)


@pytest.mark.asyncio
async def test_text_secrets_do_not_reach_the_stored_trace_of_either_tenant() -> None:
    answer = {
        "name": "app",
        "files": {
            "a.yaml": _YAML_TEXT,
            "b.xml": _XML_TEXT,
            "c.ini": _INI_TEXT,
            "d.ini": "[aws]\naws_secret_access_key = " + _SENTINEL[:6] + "\n",
            "e.json": json.dumps(
                {
                    "file": (
                        "[db]\n"
                        "host = db.example.com\n"
                        f"password = first\n  {_TAIL}\n"
                        f"API Key = {_SENTINEL}\n"
                        "pwd = /abc\n"
                        f"# token = first\n#   {_TAIL}\n"
                    )
                }
            ),
        },
        "error": "pwd=/abc",
    }
    first_tenant = await _seed_tenant()
    second_tenant = await _seed_tenant()

    first_audit = await _record_call(first_tenant, answer)
    second_audit = await _record_call(second_tenant, answer)

    for tenant_id, audit_id in ((first_tenant, first_audit), (second_tenant, second_audit)):
        header, spans = await _stored_trace(audit_id)
        assert header.tenant_id == tenant_id
        assert len(spans) == 1
        assert _SENTINEL not in repr(spans[0].attributes)
        assert _SENTINEL[:6] not in repr(spans[0].attributes)
        assert _TAIL not in repr(spans[0].attributes)
        assert "/abc" not in repr(spans[0].attributes)
        assert spans[0].attributes["response_body"]["name"] == "app"
        assert "host = db.example.com" in spans[0].attributes["response_body"]["files"]["e.json"]
