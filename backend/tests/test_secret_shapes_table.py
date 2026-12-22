# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One table: each secret shape against each place that hides or refuses it.

Shapes go down, places go across:

* ``free_text``: the free-text check (:func:`contains_secret`);
* ``card``: the parameters shown on an approval card
  (:func:`_redact_echoed_params`);
* ``stored``: the stored result of a call
  (:func:`apply_connector_boundary_redaction`);
* ``command``: the command preview of an approval card
  (:func:`hide_shell_script`);
* ``knowledge``: the check of a knowledge page from outside
  (:func:`find_secret`), which refuses the page;
* ``session``: the check of an uploaded session file
  (:func:`check_part`), which replaces the value.

Each shape is checked alone, inside a sentence, and after a secret-like
label (``api_key=``). The settings check gives the free-text answer for
each row. Every value comes from a random source with a fixed seed, set
again before each test, so every run checks the same values. A new shape is
added in one place: the named patterns of
:mod:`meho_backplane.redaction.patterns`, and one row here.
"""

from __future__ import annotations

import base64
import json
import random
import re
import shlex
import string
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from meho_backplane.connectors.kubernetes.op_classes import (
    hide_command_secrets,
    manifest_holds_credential,
)
from meho_backplane.connectors.linux.script_preview import shown_script
from meho_backplane.instance_settings.schema import (
    contains_secret,
    find_secret_shaped_values,
    parse_settings_file,
)
from meho_backplane.kb.secret_check import find_secret
from meho_backplane.operations._preview import _redact_echoed_params
from meho_backplane.redaction import apply_connector_boundary_redaction, get_default_policy
from meho_backplane.redaction.command_line import HIDDEN, hide_shell_script
from meho_backplane.redaction.secret_shapes import SHAPE_WORDS
from meho_backplane.session_store.secret_check import check_part

_UPPER_DIGITS = string.ascii_uppercase + string.digits
_ALNUM = string.ascii_letters + string.digits
# Built from parts, so no line of this file holds a whole key line.
_KEY_LINE = "PRIVATE " + "KEY-----"
#: The made-up values come from here. The seed is fixed, so a value never
#: meets the rule of another row by chance.
_SEED = 7471
_RNG = random.Random(_SEED)


@pytest.fixture(autouse=True)
def _same_values_on_every_run() -> None:
    _RNG.seed(_SEED)


def _word(length: int, alphabet: str = _ALNUM) -> str:
    return "".join(_RNG.choice(alphabet) for _ in range(length))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _signed_token(indent: int | None = None) -> str:
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps({"sub": _word(12)}, indent=indent).encode())
    return f"{header}.{payload}.{_word(43)}"


def _key_base64() -> str:
    while True:
        text = base64.b64encode(_RNG.randbytes(32)).decode()
        kinds = (str.isupper, str.islower, str.isdigit)
        if all(any(kind(c) for c in text) for kind in kinds):
            return text


@dataclass(frozen=True)
class Place:
    """Where a text goes, and what is left of it afterwards."""

    name: str
    run: Callable[[str], str]


def _free_text(text: str) -> str:
    return "" if contains_secret(text) else text


def _card(text: str) -> str:
    echoed = _redact_echoed_params(
        {"note": text}, connector_id="made-up", tenant=None, op_id="made-up.op"
    )
    return str(echoed["note"])


def _stored(text: str) -> str:
    stored = apply_connector_boundary_redaction(
        {"message": text}, connector_id="made-up", tenant=None, op="made-up.op"
    )
    return str(stored.redacted["message"])


def _command(text: str) -> str:
    return hide_shell_script(text)


def _knowledge(text: str) -> str:
    return "" if find_secret(text) else text


def _session(text: str) -> str:
    return check_part(text.encode()).content.decode()


PLACES = (
    Place("free_text", _free_text),
    Place("card", _card),
    Place("stored", _stored),
    Place("command", _command),
    Place("knowledge", _knowledge),
    Place("session", _session),
)

#: The places that read the one list on their own terms.
_OTHERS = frozenset({"command", "knowledge", "session"})
#: The places that refuse the whole text. The others hide the value and
#: keep the text around it.
_REFUSING = frozenset({"free_text", "knowledge"})
#: What a hiding place puts in place of a vendor token.
_TOKEN_MARKERS = {
    "card": "[REDACTED:vendor_token]",
    "stored": "[REDACTED:vendor_token]",
    "session": "[REDACTED:vendor_token]",
    "command": HIDDEN,
}


@dataclass(frozen=True)
class Shape:
    """One row: how to make the value, which rule it belongs to, and its two answers.

    ``hidden``: the approval card and the stored result hide the value.
    ``refused``: the free-text check and the settings check refuse it. Both
    answers hold alone and inside a sentence. After a secret-like label
    the approval card and the stored result hide every value. ``pattern`` names the default policy
    rule of the row (``None`` for a decode rule or a text of no rule).
    ``others`` names the places of :data:`_OTHERS` that catch the value: the
    command preview hides it, the knowledge page check refuses it, the
    session upload check replaces it.
    """

    name: str
    make: Callable[[], str]
    hidden: bool
    refused: bool
    pattern: str | None = None
    others: frozenset[str] = frozenset()

    @property
    def from_the_start(self) -> frozenset[str]:
        """The places that hide this shape together with all text before it."""
        if self.pattern != "pem_private_key_tail":
            return frozenset()
        return self.caught - _REFUSING

    @property
    def caught(self) -> frozenset[str]:
        places = {"card", "stored"} if self.hidden else set()
        return frozenset(places | ({"free_text"} if self.refused else set()) | self.others)


def _key_block(label: str = "", body_length: int = 64) -> str:
    return f"-----BEGIN {label}{_KEY_LINE}\n{_word(body_length)}\n-----END {label}{_KEY_LINE}"


def _slack_digits(*lengths: int) -> str:
    return "-".join(_word(length, string.digits) for length in lengths)


def _cookie_part() -> str:
    # A fixed digit, so the row never depends on chance.
    return _word(19) + _RNG.choice(string.digits)


#: The HMAC algorithms of a BIND key (``tsig-keygen -a``).
_BIND_ALGORITHMS = (
    "hmac-md5",
    "hmac-sha1",
    "hmac-sha224",
    "hmac-sha256",
    "hmac-sha384",
    "hmac-sha512",
)
#: Made-up BIND key values, by their ``=`` padding: valid base64 of a key
#: size of BIND (20 and 16 bytes) that holds a secret word (``key``, ``pWD``).
_BIND_VALUES = {"=": "keyQDwKWoxbmpQATtEAJLTNHxkU=", "==": "pWDqDwKWoxbmpQATtEAJLg=="}
#: Made-up BIND keys for the script forms: a 32-byte key that holds ``Pwd``,
#: a 16-byte key that holds ``key``, and a 32-byte key with no such word.
_SCRIPT_KEYS = {
    "Pwd": "xQzmPwdTqrLkavNbusYzbaHcgeFgjJoauWiwpDqRtcA=",
    "key": "aBcmkeyTqrLkVvNbusYzTg==",
    "plain": "aBcmRxtLzQkavNbusYzbaHcgeFgjJoauWiwpDqRtXyk=",
}
#: Script forms that write a BIND key; ``{v}`` is the key.
_BIND_SCRIPT_FORMS = {
    "echo with escaped quotes": (
        'echo "key \\"k\\" {{ algorithm hmac-sha256; secret \\"{v}\\"; }};" > rndc.key'
    ),
    "a lone secret line": 'sed -i \'s/secret ".*";/secret "{v}";/\' /etc/bind/rndc.key',
    "a block comment before the brace": (
        'key "k" /* c */ {{ algorithm hmac-sha256; secret "{v}"; }};'
    ),
    "a line comment before the brace": 'key "k" // c\n{{ algorithm hmac-sha256; secret "{v}"; }};',
    "a hash comment before the brace": 'key "k" # c\n{{ algorithm hmac-sha256; secret "{v}"; }};',
    "a comment after cookie-secret": 'options {{ cookie-secret /* c */ "{v}"; }};',
}

#: Made-up Ceph keys (28 bytes, valid base64) that hold a secret word.
#: Built from parts, so no line of this file holds a whole key.
_CEPH_KEYS = {
    "pwd": "AQ" + "gfyZUfMFzJgVKEyIRwWLnFupwdbwNWykWjCg==",
    "key": "AQ" + "DkeyjwPmhJGRAAtYzWnqvXbCkf5xG2oL3uTg==",
}


def _bind_script(form: str, value: str) -> str:
    return _BIND_SCRIPT_FORMS[form].format(v=value)


def _bind_key(algorithm: str, value: str) -> str:
    return f'key "rndc-key" {{ algorithm {algorithm}; secret "{value}"; }};'


_SURE = {"hidden": True, "refused": True}
_HIDDEN_ONLY = {"hidden": True, "refused": False}
_SHOWN = {"hidden": False, "refused": False}
#: A vendor token: hidden and refused, and caught in every other place.
_TOKEN = {**_SURE, "others": _OTHERS}
#: Caught by the knowledge page check and the session upload check.
_PAGE_AND_SESSION = frozenset({"knowledge", "session"})

SHAPES = (
    # Vendor tokens with a clear prefix: hidden and refused, and caught in
    # every other place.
    *(
        Shape(f"github {p}", lambda p=p: p + _word(36), **_TOKEN, pattern="vendor_token")
        for p in ("gh" + "p_", "gh" + "o_", "gh" + "u_", "gh" + "s_", "gh" + "r_")
    ),
    Shape("github short form", lambda: "gh" + "p_" + _word(20), **_TOKEN),
    Shape(
        "github fine-grained",
        lambda: "github_" + f"pat_{_word(22)}_{_word(59)}",
        **_TOKEN,
    ),
    Shape("gitlab personal token", lambda: "gl" + "pat-" + _word(20), **_TOKEN),
    Shape("cloud key id AKIA", lambda: "AK" + "IA" + _word(16, _UPPER_DIGITS), **_TOKEN),
    Shape("cloud key id ASIA", lambda: "AS" + "IA" + _word(16, _UPPER_DIGITS), **_TOKEN),
    Shape("chat xoxb", lambda: "xo" + f"xb-{_slack_digits(12, 13)}-{_word(24)}", **_TOKEN),
    Shape(
        "chat xoxp",
        lambda: "xo" + f"xp-{_slack_digits(12, 12, 13)}-{_RNG.randbytes(16).hex()}",
        **_TOKEN,
    ),
    Shape("chat xoxe refresh", lambda: "xo" + "xe-1-" + _word(140, _UPPER_DIGITS), **_TOKEN),
    Shape(
        "chat xoxe.xoxp rotating",
        lambda: "xo" + "xe." + "xo" + "xp-1-" + _word(160, _UPPER_DIGITS),
        **_TOKEN,
    ),
    Shape(
        "chat xoxc client",
        lambda: "xo" + f"xc-{_slack_digits(12, 12, 13)}-{_RNG.randbytes(32).hex()}",
        **_TOKEN,
    ),
    Shape(
        "chat xoxd cookie",
        lambda: "xo" + f"xd-{_cookie_part()}%2F{_word(20)}%3D",
        **_TOKEN,
    ),
    Shape("payment sk_live_", lambda: "sk_" + "live_" + _word(24), **_TOKEN),
    Shape("payment rk_live_", lambda: "rk_" + "live_" + _word(24), **_TOKEN),
    Shape("not a token: xoxo- and letters", lambda: "xoxo-" + "hugs-and-kisses", **_SHOWN),
    Shape("not a token: xoxo- and a release name", lambda: "xoxo-" + "release-2026", **_SHOWN),
    Shape("not a token: xoxa- and a short name", lambda: "xoxa-" + "build-7", **_SHOWN),
    Shape(
        "chat xoxb short team number",
        lambda: "xo" + f"xb-{_slack_digits(3)}-{_word(24)}",
        **_TOKEN,
    ),
    Shape(
        "chat xoxb older bot form", lambda: "xo" + f"xb-{_slack_digits(8)}-{_word(19)}", **_TOKEN
    ),
    Shape("chat xoxd cookie, letters and digits", lambda: "xo" + "xd-" + _word(60), **_TOKEN),
    Shape(
        "not a token: xoxd- and a short file name", lambda: "xoxd-" + "release%20notes", **_SHOWN
    ),
    # A name of the shape of a chat token is hidden and refused like one.
    *(
        Shape(f"a name like a token: {text[:5]} ({index})", lambda text=text: text, **_TOKEN)
        for index, text in enumerate(
            (
                "xoxb-" + "1-" + "configurationsnapshot2026",
                "xoxp-" + "12-" + "integrationtestresults",
                "xoxd-" + "a" * 45,
                "xoxa-" + "2026-11-28-" + "nightlybuildartifacts01",
                "xoxe." + "xoxp-" + "1-" + "rotationschedulereadme",
                "xoxo-" + "2026-" + "NovemberMaintenanceRelease",
                "xoxs-" + "7-" + "SupportTicketAttachment01",
            )
        )
    ),
    Shape(
        "not a token: github_pat_ and a setting name",
        lambda: "github_pat_" + "expiry_notification_days",
        **_SHOWN,
    ),
    # A letter, a digit or ``_`` before the prefix makes it part of a name.
    Shape("not a token: a prefix inside a name", lambda: "x_" + "gh" + "p_" + _word(36), **_SHOWN),
    Shape(
        "not a token: a prefix between underscores",
        lambda: "_" + "gh" + "p_" + _word(36) + "_",
        **_SHOWN,
    ),
    # The sure rules of the free-text check that a regex of the list cannot do.
    Shape("full key block", _key_block, **_SURE, others=_OTHERS, pattern="pem_private_key"),
    Shape(
        "key block with a lower-case label",
        lambda: _key_block().lower(),
        **_SHOWN,
    ),
    # A body line that does not decode to a key, so the row checks the key
    # block rule and not the decode rule.
    Shape(
        "full key block, two spaces in the label",
        lambda: _key_block("RSA  ", 63),
        **_SURE,
        others=_OTHERS,
    ),
    Shape("signed token decoded", _signed_token, **_SURE, others=_OTHERS),
    Shape(
        "signed token, pretty-printed payload",
        lambda: _signed_token(indent=2),
        **_SURE,
        others=_OTHERS,
    ),
    Shape("32-byte base64 key decoded", _key_base64, hidden=False, refused=True),
    Shape(
        "link with a user and a password",
        lambda: f"postgresql://app:{_word(16)}@db.example.invalid:5432/app",
        **_SURE,
        others=_OTHERS,
        pattern="url_secret",
    ),
    # Hidden only: each needs a label or a key name to be a secret.
    # The rest of a key whose BEGIN line is before the text: hidden from
    # the start of the text, so the words before it go too. A body of 63
    # characters does not decode to a key, so the free-text check passes it.
    Shape(
        "key body and end line",
        lambda: f"{_word(63)}\n-----END RSA {_KEY_LINE}",
        **_HIDDEN_ONLY,
        others=frozenset({"knowledge", "session"}),
        pattern="pem_private_key_tail",
    ),
    Shape(
        "key begin line alone",
        lambda: f"-----BEGIN RSA {_KEY_LINE}",
        **_HIDDEN_ONLY,
        others=_OTHERS,
    ),
    Shape(
        "signed token form, parts not JSON",
        lambda: f"eyJ{_word(20)}.eyJ{_word(30)}.{_word(30)}",
        **_HIDDEN_ONLY,
        others=_OTHERS,
        pattern="jwt",
    ),
    Shape(
        "link with a user only",
        lambda: "https://" + "deploy@git.example.invalid/r.git",
        **_HIDDEN_ONLY,
        others=_PAGE_AND_SESSION,
    ),
    Shape(
        "link with a password query value",
        lambda: "https://example.invalid/x?pass" + f"word={_word(16)}",
        **_HIDDEN_ONLY,
        others=_OTHERS,
    ),
    # 30 letters: a word of 32 would decode to a 24-byte key by chance.
    Shape(
        "authorization header",
        lambda: "Authorization: " + "Bearer " + _word(30, string.ascii_letters),
        **_HIDDEN_ONLY,
        others=_PAGE_AND_SESSION,
        pattern="authorization_header",
    ),
    Shape(
        "bearer and a token",
        lambda: "Bearer " + _word(30, string.ascii_letters),
        **_HIDDEN_ONLY,
        others=_PAGE_AND_SESSION,
        pattern="bearer_token",
    ),
    Shape(
        "bearer and a normal word",
        lambda: "Bearer " + "authentication",
        **_HIDDEN_ONLY,
        others=_PAGE_AND_SESSION,
    ),
    Shape(
        "word=value",
        lambda: "pass" + "word=" + _word(12, string.ascii_letters),
        **_HIDDEN_ONLY,
        others=_OTHERS,
        pattern="api_key",
    ),
    # The short password word: as a label, and as the last word of a name.
    Shape(
        "pw: value",
        lambda: "pw: " + _word(12, string.ascii_letters),
        **_HIDDEN_ONLY,
        others=_PAGE_AND_SESSION,
        pattern="api_key",
    ),
    Shape(
        "NAME_PW=value",
        lambda: "DB_PW=" + _word(12, string.ascii_letters),
        **_HIDDEN_ONLY,
        others=_OTHERS,
        pattern="api_key",
    ),
    Shape(
        "placeholder after a label",
        lambda: "pass" + "word: <from-openbao>",
        **_HIDDEN_ONLY,
        others=frozenset({"session"}),
    ),
    Shape(
        "kubeconfig",
        lambda: "apiVersion: v1\n" + "kind: Config\nclusters: []\n",
        **_HIDDEN_ONLY,
        pattern="kubeconfig",
    ),
    Shape(
        "password hash",
        lambda: "$" + "6$saltsalt$" + _word(43, _ALNUM + "./"),
        **_HIDDEN_ONLY,
        others=_OTHERS,
        pattern="password_hash",
    ),
    Shape(
        "Ceph key",
        lambda: "key = " + "AQ" + _word(36, string.ascii_letters) + "==",
        **_HIDDEN_ONLY,
        others=_OTHERS,
        pattern="ceph_key",
    ),
    Shape(
        "BIND key",
        lambda: (
            'key "rndc-key" { algorithm hmac-sha256; secret "'
            + _word(21, string.ascii_letters)
            + _RNG.choice("AQgw")
            + '=="; };'
        ),
        **_HIDDEN_ONLY,
        others=_OTHERS,
        pattern="bind_key_secret",
    ),
    # Fixed BIND key commands. Each value holds a secret word right before
    # its ``=`` padding, so the whole value must be hidden, not only the
    # part after the first ``=``.
    *(
        Shape(
            f"BIND key {algorithm} ends in {padding}",
            lambda text=text: text,
            **_HIDDEN_ONLY,
            others=_OTHERS,
        )
        for algorithm in _BIND_ALGORITHMS
        for padding, value in _BIND_VALUES.items()
        for text in (_bind_key(algorithm, value),)
    ),
    # Fixed script forms that write a BIND key, with each made-up key.
    *(
        Shape(
            f"BIND key in a script, {form}, {word}",
            lambda text=text: text,
            **_HIDDEN_ONLY,
            others=_OTHERS,
        )
        for form in _BIND_SCRIPT_FORMS
        for word, value in _SCRIPT_KEYS.items()
        for text in (_bind_script(form, value),)
    ),
    # Fixed Ceph keys that hold a secret word.
    *(
        Shape(
            f"Ceph key that holds {word}",
            lambda text=text: text,
            **_HIDDEN_ONLY,
            others=_OTHERS,
        )
        for word, text in (
            ("pwd", "key = " + _CEPH_KEYS["pwd"]),
            ("key", "key: " + _CEPH_KEYS["key"]),
        )
    ),
    # A password as one plain word after a short option of a known tool. The
    # command preview has its own rule for options and leaves this one out;
    # a knowledge page and a session file show example commands.
    Shape(
        "password on a command line",
        lambda: "ldapsearch -x -w " + _word(12, string.ascii_letters),
        **_HIDDEN_ONLY,
        pattern="command_line_secret",
    ),
    # No clear prefix: shown unless a label stands in front of it.
    Shape("three random parts", lambda: f"{_word(20)}.{_word(30)}.{_word(30)}", **_SHOWN),
    Shape("checksum (64 hex)", lambda: _RNG.randbytes(32).hex(), **_SHOWN),
    Shape("commit id (40 hex)", lambda: _RNG.randbytes(20).hex(), **_SHOWN),
)


def _sentence(value: str) -> str:
    return f"the run on Monday used {value} at noon"


def _cases() -> list[object]:
    return [
        pytest.param(shape, place, id=f"{shape.name}-{place.name}")
        for shape in SHAPES
        for place in PLACES
    ]


@pytest.mark.parametrize(("shape", "place"), _cases())
def test_a_shape_alone(shape: Shape, place: Place) -> None:
    value = shape.make()
    assert (value in place.run(value)) is (place.name not in shape.caught)


@pytest.mark.parametrize(("shape", "place"), _cases())
def test_a_shape_in_a_sentence(shape: Shape, place: Place) -> None:
    value = shape.make()
    sentence = _sentence(value)
    left = place.run(sentence)
    assert (value in left) is (place.name not in shape.caught)
    if place.name not in _REFUSING and place.name not in shape.from_the_start:
        assert left.startswith("the run on Monday used ")


@pytest.mark.parametrize(
    ("shape", "place"),
    [
        pytest.param(shape, place, id=f"{shape.name}-{place.name}")
        for shape in SHAPES
        for place in PLACES
        if shape.name.startswith("chat ") and place.name in _TOKEN_MARKERS
    ],
)
def test_a_chat_token_is_hidden_whole(shape: Shape, place: Place) -> None:
    left = place.run(_sentence(shape.make()))
    assert left == _sentence(_TOKEN_MARKERS[place.name])


#: What a hiding place puts in place of a BIND key value.
_BIND_MARKERS = {
    "card": "[REDACTED:bind_key_secret]",
    "stored": "[REDACTED:bind_key_secret]",
    "session": "[REDACTED:bind_key_secret]",
    "command": HIDDEN,
}


@pytest.mark.parametrize(
    ("algorithm", "padding", "place"),
    [
        pytest.param(algorithm, padding, place, id=f"{algorithm}-{padding}-{place.name}")
        for algorithm in _BIND_ALGORITHMS
        for padding in _BIND_VALUES
        for place in PLACES
        if place.name in _BIND_MARKERS
    ],
)
def test_a_bind_key_is_hidden_whole(algorithm: str, padding: str, place: Place) -> None:
    value = _BIND_VALUES[padding]
    left = place.run(_sentence(_bind_key(algorithm, value)))
    hidden = _bind_key(algorithm, value).replace(f'"{value}"', _BIND_MARKERS[place.name])
    assert left == _sentence(hidden)


@pytest.mark.parametrize(
    "command",
    [
        'kubectl delete secret "obsolete";',
        "sh -c 'kubectl delete secret \"obsolete\";'",
    ],
)
def test_the_command_preview_keeps_the_name_of_a_secret_object(command: str) -> None:
    assert _command(command) == command


#: A made-up BIND key value for the row with a closed key block.
_BIND_VALUE_IN_SCRIPT = "pWDqDwKWoxbmpQATtEAJLg=="


def test_the_command_preview_after_a_closed_key_block() -> None:
    script = (
        f'key "rndc-key" {{ algorithm hmac-sha256; secret "{_BIND_VALUE_IN_SCRIPT}"; }};\n'
        'kubectl delete secret "obsolete";'
    )
    left = _command(script)
    assert left == script.replace(f'"{_BIND_VALUE_IN_SCRIPT}"', HIDDEN)
    assert left.count(HIDDEN) == 1
    assert 'kubectl delete secret "obsolete";' in left


#: An old BIND key kept in a comment between the keyword and the value. The
#: values are made-up keys of BIND key sizes (20 and 32 bytes).
_OLD_BIND_KEY = "keyQDwKWoxbmpQATtEAJLTNHxkU="
_NEW_BIND_KEY = _SCRIPT_KEYS["plain"]
_BIND_COMMENT_FORMS = {
    "secret, block comment": 'secret /* old: {old} */ "{new}";',
    "secret, line comment": 'secret // old {old}\n "{new}";',
    "cookie-secret, block comment": 'cookie-secret /* {old} */ "{new}";',
    "cookie-secret, line comment": 'cookie-secret // was {old}\n"{new}";',
    "secret, line comment with no space": 'secret //{old}\n "{new}";',
    "secret, hash comment with no space": 'secret #{old}\n"{new}";',
    "secret, block comment with no space": 'secret /*{old}*/ "{new}";',
    "secret in a key block, block comment": (
        'key "k" {{ algorithm hmac-sha256; secret /* old {old} */ {new}; }};'
    ),
}
#: The places that hide both keys of every form. The session upload check
#: reads a text line by line, so it hides both only when the comment and
#: the value are on one line, and the old key in every form.
_BOTH_KEYS_HIDDEN = frozenset({"card", "stored", "command"})


@pytest.mark.parametrize(
    ("form", "place"),
    [
        pytest.param(form, place, id=f"{form}-{place.name}")
        for form in _BIND_COMMENT_FORMS
        for place in PLACES
        if place.name in _BIND_MARKERS
    ],
)
def test_an_old_bind_key_in_a_comment_before_the_value_is_hidden(form: str, place: Place) -> None:
    text = _BIND_COMMENT_FORMS[form].format(old=_OLD_BIND_KEY, new=_NEW_BIND_KEY)
    left = place.run(_sentence(text))
    assert _OLD_BIND_KEY not in left
    if place.name in _BOTH_KEYS_HIDDEN or "\n" not in text:
        assert _NEW_BIND_KEY not in left
    assert left.startswith("the run on Monday used ")


@pytest.mark.parametrize(
    ("comment", "place"),
    [
        pytest.param(comment, place, id=f"{comment}-{place.name}")
        for comment in ("/* rotated monthly */", "/* see change ABC-1234 */", "// kept in vault\n")
        for place in PLACES
        if place.name in _BIND_MARKERS
    ],
)
def test_a_normal_comment_before_a_bind_value_stays_readable(comment: str, place: Place) -> None:
    text = f'key "k" {{ algorithm hmac-sha256; secret {comment} "{_NEW_BIND_KEY}"; }};'
    left = place.run(text)
    assert comment.strip() in left
    assert _NEW_BIND_KEY not in left or place.name == "session"


@pytest.mark.parametrize(
    ("shape", "place"),
    [
        pytest.param(shape, place, id=f"{shape.name}-{place.name}")
        for shape in SHAPES
        for place in PLACES
        if place.name != "free_text"
    ],
)
def test_a_shape_after_a_label(shape: Shape, place: Place) -> None:
    value = shape.make()
    assert value not in place.run("api_key=" + value)


@pytest.mark.parametrize("shape", SHAPES, ids=lambda s: s.name)
def test_the_settings_check_gives_the_free_text_answer(shape: Shape) -> None:
    value = shape.make()
    mistakes = find_secret_shaped_values({"notes": value})
    assert len(mistakes) == (1 if shape.refused else 0)
    assert all(value not in mistake for mistake in mistakes)


@pytest.mark.parametrize("shape", [s for s in SHAPES if s.refused], ids=lambda s: s.name)
def test_the_settings_import_refuses_a_shape(shape: Shape) -> None:
    value = shape.make()
    assert len(find_secret_shaped_values({"notes": value})) == 1
    content = (
        "apiVersion: meho.evoila.com/v1\nkind: Settings\nspec:\n  tenants:\n"
        "    - targets:\n        - name: t\n          product: ssh\n          host: h\n"
        f"          notes: {json.dumps(value)}\n"
    ).encode()
    parsed = parse_settings_file(content)
    assert parsed.model is None
    assert any("notes" in mistake for mistake in parsed.mistakes)
    assert all(value not in mistake for mistake in parsed.mistakes)


def test_every_rule_of_the_default_policy_has_words_and_a_row() -> None:
    rules = {rule.pattern for rule in get_default_policy().rules}
    assert rules <= set(SHAPE_WORDS)
    assert rules <= {shape.pattern for shape in SHAPES}


#: A "BIND key" value from a failed run of the table. Its secret holds
#: ``Pwd`` (in ``MPwdc``), a word that a rule of the command preview hides.
_BIND_KEY_WITH_A_HIDDEN_WORD = (
    'key "rndc-key" { algorithm hmac-sha256; secret "' + "ltDUPXQfIxMPwdcBCRSysA" + '=="; };'
)


def test_a_bind_key_whose_secret_holds_a_word_another_rule_hides() -> None:
    value = _BIND_KEY_WITH_A_HIDDEN_WORD
    # The command preview hides the whole secret with one marker.
    assert _command(value) == value.replace('"ltDUPXQfIxMPwdcBCRSysA=="', HIDDEN)
    bind_key = next(shape for shape in SHAPES if shape.name == "BIND key")
    for place in PLACES:
        if place.name != "command":
            assert (value in place.run(value)) is (place.name not in bind_key.caught)


def _approval(text: str) -> str:
    return "".join(shown_script(text).pages or ())


#: The places that show a script form with its BIND key hidden, and the
#: marker each puts in place of the key: the command preview, the approval
#: page of a script, the approval card, the stored result, the session file.
_SCRIPT_PLACES = {
    "command": (_command, HIDDEN),
    "approval": (_approval, HIDDEN),
    "card": (_card, "[REDACTED:bind_key_secret]"),
    "stored": (_stored, "[REDACTED:bind_key_secret]"),
    "session": (_session, "[REDACTED:bind_key_secret]"),
}


def _quoted_key(form: str, value: str) -> str:
    """The key as the form writes it: in quotes, escaped in an ``echo`` string."""
    return f'\\"{value}\\"' if form == "echo with escaped quotes" else f'"{value}"'


@pytest.mark.parametrize(
    ("form", "word", "place"),
    [
        pytest.param(form, word, place, id=f"{form}-{word}-{place}")
        for form in _BIND_SCRIPT_FORMS
        for word in _SCRIPT_KEYS
        for place in _SCRIPT_PLACES
    ],
)
def test_a_bind_key_in_a_script_form_is_one_marker(form: str, word: str, place: str) -> None:
    value = _SCRIPT_KEYS[word]
    script = _bind_script(form, value)
    run, marker = _SCRIPT_PLACES[place]
    assert run(script) == script.replace(_quoted_key(form, value), marker)


@pytest.mark.parametrize("form", list(_BIND_SCRIPT_FORMS))
def test_the_knowledge_check_refuses_a_bind_key_in_a_script_form(form: str) -> None:
    for value in _SCRIPT_KEYS.values():
        assert find_secret(_bind_script(form, value)) is not None


@pytest.mark.parametrize("place", ["command", "approval"])
@pytest.mark.parametrize("word", list(_CEPH_KEYS))
def test_the_command_preview_hides_a_whole_ceph_key(word: str, place: str) -> None:
    value = _CEPH_KEYS[word]
    run, _marker = _SCRIPT_PLACES[place]
    for line in (f"key = {value}", f"key: {value}", f'"key": "{value}"'):
        assert run(line) == line.replace(value, HIDDEN)


def test_the_command_preview_hides_a_cookie_secret() -> None:
    value = "0123456789abcdef0123456789abcdef"
    script = f'options {{ cookie-secret "{value}"; }};'
    assert _command(script) == script.replace(f'"{value}"', HIDDEN)


#: A made-up value of 24 bytes in base64: no key size of BIND, so only the
#: place of the value (its key block or ``cookie-secret``) decides.
_VALUE_OF_ANOTHER_SIZE = "xQzmRxtLzQkavNbusYzbaHcgeFgjJoau"
#: A made-up hex cookie secret: no base64 of a key size of BIND either.
_HEX_COOKIE = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    "script",
    [
        pytest.param(f'options {{ cookie-secret /* c */ "{_HEX_COOKIE}"; }};', id="cookie-block"),
        pytest.param(f'options {{ cookie-secret // c\n"{_HEX_COOKIE}"; }};', id="cookie-line"),
        pytest.param(f'options {{ cookie-secret # c\n"{_HEX_COOKIE}"; }};', id="cookie-hash"),
        pytest.param(f'key "k" /* c */ {{ secret "{_VALUE_OF_ANOTHER_SIZE}"; }};', id="key-block"),
        pytest.param(f'key "k" // c\n{{ secret "{_VALUE_OF_ANOTHER_SIZE}"; }};', id="key-line"),
        pytest.param(f'key "k" # c\n{{ secret "{_VALUE_OF_ANOTHER_SIZE}"; }};', id="key-hash"),
        pytest.param(f'key a/b {{ secret "{_VALUE_OF_ANOTHER_SIZE}"; }};', id="name-with-slash"),
        pytest.param(f'key a#b {{ secret "{_VALUE_OF_ANOTHER_SIZE}"; }};', id="name-with-hash"),
    ],
)
def test_the_command_preview_finds_the_place_of_a_value_of_another_size(script: str) -> None:
    value = _HEX_COOKIE if "cookie-secret" in script else _VALUE_OF_ANOTHER_SIZE
    assert _command(script) == script.replace(f'"{value}"', HIDDEN)


#: The docs page that names examples of the table, one per line:
#: ``* `<example>`: row `<row name>`;``, with ``<key>`` for the made-up key.
_DOCS_PAGE = Path(__file__).resolve().parents[2] / "docs" / "codebase" / "redaction.md"
_DOCS_EXAMPLE = re.compile(r"\s*\* `(?P<text>.+)`: row `(?P<row>[^`]+)`[;.]")
_MADE_UP_KEYS = (*_BIND_VALUES.values(), *_SCRIPT_KEYS.values(), *_CEPH_KEYS.values())


def test_every_example_on_the_docs_page_is_a_row_of_the_table() -> None:
    lines = [
        line for line in _DOCS_PAGE.read_text(encoding="utf-8").splitlines() if ": row `" in line
    ]
    assert lines
    rows = {shape.name: shape for shape in SHAPES}
    for line in lines:
        example = _DOCS_EXAMPLE.fullmatch(line)
        assert example is not None, line
        assert example["row"] in rows, line
        made = rows[example["row"]].make()
        assert any(example["text"].replace("<key>", key) == made for key in _MADE_UP_KEYS), line


def test_the_command_preview_hides_a_bind_key_in_a_kubernetes_command() -> None:
    value = _SCRIPT_KEYS["Pwd"]
    script = (
        "kubectl exec -n dns deploy/bind -- sh -c "
        f'\'printf "%s\\n" "key \\"rndc-key\\" {{ secret \\"{value}\\"; }};" '
        "> /etc/bind/rndc.key'"
    )
    left = _command(script)
    assert value not in left
    assert left.count(HIDDEN) == 1
    assert left.startswith("kubectl exec -n dns deploy/bind -- sh -c ")


@pytest.mark.parametrize(
    "command",
    [
        'for n in a b; do { kubectl delete secret "obsolete"; }; done',
        'echo "kubectl delete secret \\"obsolete\\";"',
        'kubectl delete secret "aBcmkeyTqrLkVvNbusYzTg";',
    ],
)
def test_the_command_preview_keeps_the_name_of_a_secret_object_in_every_new_form(
    command: str,
) -> None:
    assert _command(command) == command


@dataclass(frozen=True)
class CommandRow:
    """One SNMP command: its text (``{v}`` is the made-up community) and its answer.

    ``hidden``: the places of :data:`_SNMP_PLACES` hide the community. The
    other places show the text as it is, and so does every place for a row
    that is not ``hidden``. ``shell_only``: the text is no container command
    list (a redirect, a shell operator, or quotes that only a shell reads), so
    the list places run it as ``sh -c TEXT``. ``value``: a fixed community in
    place of a made-up one.
    """

    name: str
    template: str
    hidden: bool
    shell_only: bool = False
    value: str = ""


COMMAND_ROWS = (
    CommandRow("after -c", "snmpwalk -v2c -c {v} agent.example.test", hidden=True),
    CommandRow("glued to -c", "snmpgetnext -v1 -c{v} agent.example.test sysDescr", hidden=True),
    CommandRow(
        "of a tool by its path",
        "/usr/bin/snmpbulkwalk -v 2c -c {v} agent.example.test",
        hidden=True,
    ),
    CommandRow(
        "after env and a variable",
        "env LC_ALL=C snmpwalk -v2c -c {v} agent.example.test",
        hidden=True,
    ),
    CommandRow("after a variable, quoted", "LC_ALL=C snmpwalk -c '{v}' \"$target\"", hidden=True),
    CommandRow(
        "after a redirect, quoted",
        "2>/dev/null snmpwalk -c '{v}' \"$target\"",
        hidden=True,
        shell_only=True,
    ),
    CommandRow("double-quoted", 'snmpget -c "{v}" agent.example.test sysDescr.0', hidden=True),
    CommandRow("after sudo", "sudo snmpwalk -c {v} agent.example.test", hidden=True),
    CommandRow(
        "after sudo and its user", "sudo -u ops snmpwalk -c {v} agent.example.test", hidden=True
    ),
    CommandRow(
        "after sudo and a variable",
        "sudo LANG=C snmpwalk -c {v} agent.example.test",
        hidden=True,
    ),
    CommandRow("a quoted -c", 'snmpwalk -v2c "-c" {v} agent.example.test', hidden=True),
    CommandRow(
        "after sudo and a quoted variable",
        'sudo "LANG=C" snmpwalk -c {v} agent.example.test',
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "after env and a quoted variable",
        "env 'LANG=C' snmpwalk -c {v} agent.example.test",
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "after sudo and a quoted option",
        'sudo "-u" ops snmpwalk -c {v} agent.example.test',
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "an escaped quote glued to -c",
        "snmpwalk -c\\{v} agent.example.test",
        hidden=True,
        shell_only=True,
        value='"',
    ),
    CommandRow(
        "a variable glued to -c",
        "snmpwalk -c$community {v} agent.example.test",
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "a quoted -c in a double-quoted sh -c string",
        'sh -c "snmpwalk \\"-c\\" {v} agent.example.test"',
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "a variable glued to a sudo option",
        'sudo -u"$run_as" snmpwalk -c {v} agent.example.test',
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "after sudo and a quoted variable with an expansion",
        'sudo "LANG=$lang" snmpwalk -c {v} agent.example.test',
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "a line continuation in a sudo option in the command string of ssh",
        "ssh poller.example.test 'sudo -u\\\nops snmpwalk -c {v} agent.example.test'",
        hidden=True,
    ),
    CommandRow(
        "a line continuation in a quoted -c",
        'snmpwalk "-c\\\n" {v} agent.example.test',
        hidden=True,
        shell_only=True,
    ),
    CommandRow("after timeout", "timeout 5 snmpwalk -c {v} agent.example.test", hidden=True),
    CommandRow(
        "after nice and nohup", "nice -n 5 nohup snmpwalk -c {v} agent.example.test", hidden=True
    ),
    CommandRow(
        "after kubectl exec",
        "kubectl exec poller -- snmpwalk -c {v} agent.example.test",
        hidden=True,
    ),
    CommandRow(
        "after the host of ssh",
        "ssh poller.example.test snmpwalk -c {v} agent.example.test",
        hidden=True,
    ),
    CommandRow(
        "in the command string of ssh",
        "ssh poller.example.test 'snmpwalk -c {v} agent.example.test'",
        hidden=True,
    ),
    CommandRow("in a sh -c string", "sh -c 'snmpset -c {v} agent.example.test'", hidden=True),
    CommandRow(
        "after a shell operator",
        "echo start; snmpwalk -c {v} agent.example.test",
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "after a line continuation",
        "echo start |\\\nsnmpwalk -c {v} agent.example.test",
        hidden=True,
        shell_only=True,
    ),
    CommandRow("a line continuation after a pipe", "true |\\\ncat", hidden=False, shell_only=True),
    CommandRow(
        "a pod with the name of a tool", 'kubectl exec snmpwalk -- sh -c "id"', hidden=False
    ),
    CommandRow(
        "a container with the name of a tool", "docker exec snmpwalk sh -c whoami", hidden=False
    ),
    CommandRow(
        "docker exec without --",
        "docker exec poller snmpwalk -v2c -c {v} agent.example.test",
        hidden=True,
    ),
    CommandRow(
        "docker exec with options and their values",
        "docker exec -it -u ops -e LANG=C -w /tmp poller snmpwalk -c {v} agent.example.test",
        hidden=True,
    ),
    CommandRow(
        "docker exec into a container with the name of a tool",
        "docker exec snmpwalk snmpget -c {v} agent.example.test sysDescr.0",
        hidden=True,
    ),
    CommandRow(
        "docker exec with a tool name as an option value",
        "docker exec -w snmpwalk poller id -c {v}",
        hidden=False,
    ),
    CommandRow(
        "a second command in the ssh string",
        "ssh poller.example.test 'cd /tmp; snmpwalk -c {v} agent.example.test'",
        hidden=True,
    ),
    CommandRow(
        "after && in the ssh string",
        "ssh poller.example.test 'id && snmpbulkwalk -c {v} agent.example.test'",
        hidden=True,
    ),
    CommandRow(
        "a second line in the ssh string",
        "ssh poller.example.test 'cd /tmp\nsnmpwalk -c {v} agent.example.test'",
        hidden=True,
    ),
    *(
        CommandRow(
            f"after {operator} with no space in the ssh string",
            f"ssh poller.example.test 'id{operator}snmpwalk -c {{v}} agent.example.test'",
            hidden=True,
        )
        for operator in (";", "&&", "||", "|", "&")
    ),
    CommandRow(
        "a redirect to the error stream in the ssh string",
        "ssh poller.example.test 'snmpwalk 2>&1 -c {v} agent.example.test'",
        hidden=True,
    ),
    CommandRow(
        "a line continuation in the ssh string",
        "ssh poller.example.test 'grep \\\nsnmpwalk -c /var/log/messages'",
        hidden=False,
    ),
    CommandRow(
        "a community that starts with a dash",
        "snmpwalk -v2c -c -{v} agent.example.test",
        hidden=True,
    ),
    CommandRow(
        "a redirect between -c and the community",
        "snmpwalk -v2c -c 2>/dev/null {v} agent.example.test",
        hidden=True,
        shell_only=True,
    ),
    CommandRow(
        "a redirect with no stream number between -c and the community",
        "snmpwalk -c >/tmp/walk.txt {v} agent.example.test",
        hidden=True,
        shell_only=True,
    ),
    CommandRow("a search word", "grep snmpwalk -c /var/log/messages", hidden=False),
    CommandRow("the SNMP agent", "snmpd -c /etc/snmp/snmpd.conf", hidden=False),
)


def _command_list(row: CommandRow, text: str) -> list[str]:
    return ["sh", "-c", text] if row.shell_only else shlex.split(text)


def _container_list(row: CommandRow, text: str) -> str:
    """The list with its values hidden, joined; *text* when nothing is hidden."""
    items = _command_list(row, text)
    hidden = hide_command_secrets(items)
    return text if hidden == items else shlex.join(hidden)


def _container_script(_row: CommandRow, text: str) -> str:
    return hide_command_secrets(["sh", "-c", text])[2]


def _manifest(row: CommandRow, text: str) -> str:
    command = json.dumps(_command_list(row, text))
    manifest = (
        "apiVersion: v1\nkind: Pod\nmetadata: {name: poller}\nspec:\n  containers:\n"
        f"    - name: tools\n      image: tools\n      command: {command}\n"
    )
    return "" if manifest_holds_credential({"manifest": manifest}) else text


#: Each place an SNMP command row runs through. The rows that hide the
#: community hide it in the places of :data:`_SNMP_PLACES`: the command
#: preview of a script and its approval page, a container command list,
#: the shell string of a container (``sh -c``), and the check that keeps a
#: manifest only in the encrypted hand-off.
_COMMAND_PLACES: dict[str, Callable[[CommandRow, str], str]] = {
    **{place.name: (lambda _row, text, run=place.run: run(text)) for place in PLACES},
    "approval": lambda _row, text: _approval(text),
    "container list": _container_list,
    "container script": _container_script,
    "manifest": _manifest,
}
_SNMP_PLACES = frozenset({"command", "approval", "container list", "container script", "manifest"})


@pytest.mark.parametrize(
    ("row", "place"),
    [
        pytest.param(row, place, id=f"{row.name}-{place}")
        for row in COMMAND_ROWS
        for place in _COMMAND_PLACES
    ],
)
def test_an_snmp_command_row(row: CommandRow, place: str) -> None:
    value = row.value or _word(12, string.ascii_letters)
    text = row.template.format(v=value)
    left = _COMMAND_PLACES[place](row, text)
    if row.hidden and place in _SNMP_PLACES:
        assert value not in left
        if place != "manifest":
            assert HIDDEN in left
    else:
        assert left == text


#: An SNMP command row named on the docs page:
#: ``* `<example>`: command row `<row name>`;``, with ``<community>`` for the value.
_DOCS_COMMAND_EXAMPLE = re.compile(r"\s*\* `(?P<text>.+)`: command row `(?P<row>[^`]+)`[;.]")


def test_every_snmp_command_on_the_docs_page_is_a_row_of_the_table() -> None:
    lines = [
        line
        for line in _DOCS_PAGE.read_text(encoding="utf-8").splitlines()
        if ": command row `" in line
    ]
    assert lines
    rows = {row.name: row for row in COMMAND_ROWS}
    for line in lines:
        example = _DOCS_COMMAND_EXAMPLE.fullmatch(line)
        assert example is not None, line
        assert example["row"] in rows, line
        assert example["text"].replace("<community>", "{v}") == rows[example["row"]].template, line


#: Other secret flags with a value that starts with a dash or after a redirect.
_FLAG_VALUE_FORMS = (
    "mysql --password -{v} db",
    "deploy --api-token -{v}",
    "mysql --password 2>/dev/null {v} db",
    "deploy --api-token >/tmp/out {v}",
)


@pytest.mark.parametrize("template", _FLAG_VALUE_FORMS)
def test_the_value_of_any_secret_flag_is_hidden_after_a_dash_or_a_redirect(template: str) -> None:
    value = _word(12, string.ascii_letters)
    text = template.format(v=value)
    for left in (
        _command(text),
        _approval(text),
        _container_script(CommandRow("", "", True), text),
    ):
        assert value not in left
        assert HIDDEN in left


def test_two_dashes_alone_after_a_secret_flag_stay_with_the_program_after_them() -> None:
    items = ["nsenter", "-t", "1", "-m", "-p", "--", "uptime"]
    assert hide_command_secrets(items) == items
    text = "deploy --api-token -- uptime"
    assert hide_command_secrets(["deploy", "--api-token", "--", "uptime"])[2:] == ["--", "uptime"]
    assert _command(text) == text
    assert _container_script(CommandRow("", "", True), text) == text


def test_a_dash_item_after_a_secret_flag_in_a_container_list_is_its_value() -> None:
    value = _word(12, string.ascii_letters)
    shown = hide_command_secrets(["deploy", "--api-token", f"-{value}", "--verbose"])
    assert shown == ["deploy", "--api-token", HIDDEN, "--verbose"]
