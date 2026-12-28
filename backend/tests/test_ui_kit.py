# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``ui/formatters.py`` and the macros of ``_ui_kit.html``.

The macros are rendered with the console's own Jinja environment, so autoescape,
``StrictUndefined`` and the filters are the real ones. How they look is tested in
a real browser: ``tests/browser/ui_kit_browser.py``.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from enum import Enum, StrEnum
from html.parser import HTMLParser

import pytest
from jinja2 import UndefinedError
from markupsafe import Markup

from meho_backplane.ui.formatters import (
    copyable,
    display_value,
    format_ago,
    format_utc,
    humanize_relative,
    short_id,
    utc_iso,
)
from meho_backplane.ui.paths import static_src_dir, templates_dir
from meho_backplane.ui.templating import get_jinja_env

_AT = datetime(2026, 12, 22, 14, 45, 26, 844448, tzinfo=UTC)
_VIENNA = timezone(timedelta(hours=1))
_EVIL = "\"><script>alert(1)</script>' onmouseover='alert(2)"
_ID = uuid.UUID("a1b2c3d4-0000-4000-8000-000000000001")

#: Not a point in time, in many shapes. Each must read "unknown".
_NOT_A_TIME = [
    "soon",
    "2026-12-22",
    "2026-13-45T14:45:00Z",
    "14:45:00",
    date(2026, 12, 22),
    1798037126,
    0,
    True,
    False,
    [],
    datetime.min.replace(tzinfo=_VIENNA),
]


class _Colour(Enum):
    RED = "red"
    NONE = None
    YES = True


class _State(StrEnum):
    DONE = "done"


# ---------------------------------------------------------------- formatters


@pytest.mark.parametrize(
    "value",
    [
        _AT,
        _AT.replace(tzinfo=None),
        _AT.astimezone(_VIENNA),
        "2026-12-22T14:45:26.844448Z",
        "2026-12-22 14:45:26.844448",
        " 2026-12-22T15:45:26.844448123+01:00 ",
    ],
    ids=["utc", "no-zone", "other-zone", "text", "text-no-zone", "text-other-zone"],
)
def test_a_time_is_shown_in_utc(value: object) -> None:
    assert format_utc(value) == "2026-12-22 14:45 UTC"
    assert format_utc(value, seconds=True) == "2026-12-22 14:45:26 UTC"
    assert utc_iso(value) == "2026-12-22T14:45:26.844448+00:00"


def test_an_other_zone_can_change_the_day() -> None:
    assert format_utc("2026-12-23T00:30:00+01:00") == "2026-12-22 23:30 UTC"


@pytest.mark.parametrize("value", [None, "", "  \n"])
def test_no_time_is_a_dash(value: object) -> None:
    assert (format_utc(value), format_ago(value), utc_iso(value)) == ("—", "—", "")


@pytest.mark.parametrize("value", _NOT_A_TIME, ids=repr)
def test_what_is_no_time_is_unknown_and_no_error(value: object) -> None:
    assert (format_utc(value), format_ago(value), utc_iso(value)) == ("unknown", "unknown", "")


def test_ago_counts_from_now_and_takes_a_time_without_a_zone() -> None:
    now = _AT.replace(tzinfo=None)
    assert format_ago(_AT - timedelta(minutes=3), now=now) == "3 min ago"
    assert format_ago(now - timedelta(hours=2), now=_AT) == "2 h ago"
    # A clock that is a few seconds off is not the future; a planned run is.
    assert format_ago(_AT + timedelta(seconds=5), now=_AT) == "just now"
    assert format_ago(_AT + timedelta(hours=2), now=_AT) == "2026-12-22 16:45 UTC"


def test_an_old_time_from_another_zone_shows_the_utc_day() -> None:
    then = datetime(2026, 11, 1, 0, 30, tzinfo=_VIENNA)
    assert humanize_relative(then, now=_AT) == "2026-10-31"


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (None, "—"),
        (" ", "—"),
        (True, "true"),
        (False, "false"),
        (0, "0"),
        ("None", "None"),
        (_AT, "2026-12-22 14:45 UTC"),
        (_Colour.RED, "red"),
        (_State.DONE, "done"),
        (_ID, str(_ID)),
        ([None, True, "ä", _AT], '[null, true, "ä", "2026-12-22 14:45 UTC"]'),
        ({"fast": False}, '{"fast": false}'),
        ([], "[]"),
        (
            {_ID: 1, None: 2, True: 3, 4: 5, "": 6, _State.DONE: 7},
            f'{{"{_ID}": 1, "null": 2, "true": 3, "4": 5, "": 6, "done": 7}}',
        ),
        ({("a", 1): "b"}, '{"[\\"a\\", 1]": "b"}'),
        ({_AT: _AT}, '{"2026-12-22 14:45 UTC": "2026-12-22 14:45 UTC"}'),
        ({1: "a", "1": "b"}, '{"1": "a", "1": "b"}'),
        ({"b", "a", "c"}, '["a", "b", "c"]'),
        ([frozenset(), _Colour.RED, {"on": [_ID]}], f'[[], "red", {{"on": ["{_ID}"]}}]'),
    ],
)
def test_a_value_is_never_shown_as_python_writes_it(value: object, shown: str) -> None:
    assert display_value(value) == shown


def test_an_id_is_cut_only_when_it_is_longer() -> None:
    digest = "9f86d081884c7d65" * 4
    assert short_id(digest) == "9f86d081884c…"
    assert short_id(f"sha256:{digest}") == "sha256:9f86d081884c…"
    assert short_id(_ID, 8) == "a1b2c3d4…"
    assert short_id("abcdefghijkl") == "abcdefghijkl"
    assert short_id("sha1:" + digest) == "sha1:9f86d081884c…"
    # No hash has this name, so it does not make the shown part longer.
    assert short_id("sha99999999999999:" + digest) == "sha999999999…"


@pytest.mark.parametrize("keep", [0, -5])
def test_a_shortened_id_keeps_one_character(keep: int) -> None:
    assert short_id("abcdef", keep) == "a…"
    assert short_id("sha256:abcdef", keep) == "sha256:a…"


@pytest.mark.parametrize("keep", [12, 0, -5])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_a_missing_id_is_a_dash(value: object, keep: int) -> None:
    assert short_id(value, keep) == "—"


@pytest.mark.parametrize("value", [None, "", " ", True, False, _Colour.NONE, _Colour.YES])
def test_what_is_no_id_cannot_be_copied(value: object) -> None:
    assert copyable(value) == ""


def test_the_value_of_an_enum_is_copied() -> None:
    assert (copyable(_Colour.RED), copyable(_State.DONE)) == ("red", "done")


# ------------------------------------------------------------------- macros


class _Tags(HTMLParser):
    """The tags of a piece of HTML, as a browser reads them."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.text = ""
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        self.text += data

    def one(self, tag: str) -> dict[str, str | None]:
        (found,) = [attrs for name, attrs in self.tags if name == tag]
        return found


def _render(call: str, **context: object) -> str:
    names = "copy_id, drawer, empty_state, facts, notice, page_header, timestamp, value"
    source = f'{{% from "_ui_kit.html" import {names} %}}{call}'
    return get_jinja_env().from_string(source).render(**context).strip()


def test_the_timestamp_keeps_the_exact_time_for_machines() -> None:
    page = _Tags(_render("{{ timestamp(at) }}", at=_AT.replace(tzinfo=None)))
    time = page.one("time")
    assert time["datetime"] == _AT.isoformat()
    assert time["title"] == "2026-12-22 14:45:26 UTC"
    assert page.text == "2026-12-22 14:45 UTC"


def test_a_relative_timestamp_has_the_time_in_its_hint() -> None:
    at = datetime.now(UTC) - timedelta(minutes=3, seconds=5)
    page = _Tags(_render("{{ timestamp(at, relative=true) }}", at=at))
    assert page.text == "3 min ago"
    assert page.one("time")["title"] == format_utc(at, seconds=True)


@pytest.mark.parametrize(("at", "shown"), [(None, "—"), (_EVIL, "unknown"), (True, "unknown")])
def test_a_timestamp_without_a_time_has_no_time_tag(at: object, shown: str) -> None:
    page = _Tags(_render("{{ timestamp(at) }}", at=at))
    assert [tag for tag, _ in page.tags] == ["span"]
    assert page.text == shown


def test_the_copy_button_has_the_whole_id_and_a_name() -> None:
    page = _Tags(_render('{{ copy_id(id, name="request id") }}', id=_ID))
    button = page.one("button")
    assert button["data-meho-copy"] == str(_ID)
    assert (button["type"], button["aria-label"]) == ("button", "Copy request id")
    assert page.one("code")["title"] == str(_ID)
    assert page.text.split() == ["a1b2c3d4-000…"]


@pytest.mark.parametrize(("id_", "shown"), [(None, "—"), ("", "—"), (False, "false")])
def test_without_an_id_there_is_no_copy_button(id_: object, shown: str) -> None:
    assert _render("{{ copy_id(id) }}", id=id_) == shown


def test_a_hidden_character_is_seen_but_copied_as_it_is() -> None:
    page = _Tags(_render("{{ copy_id(id, keep=none) }}", id="ab\u202ecd"))
    assert page.text.strip() == "ab\\u202ecd"
    assert page.one("button")["data-meho-copy"] == "ab\u202ecd"


#: Each macro with the hostile text in every parameter that takes text.
_CALLS = {
    "value": "{{ value(x) }}",
    "value-list": "{{ value([x]) }}",
    "timestamp": "{{ timestamp(x, class=x) }}{{ timestamp(at, class=x) }}",
    "copy_id": "{{ copy_id(x, name=x) }}{{ copy_id(x, keep=none) }}",
    "notice": "{{ notice(x, title=x) }}",
    "empty_state": "{{ empty_state(x, body=x, action=x) }}",
    "facts": "{{ facts([(x, x), (x, copy_id(x))]) }}",
    "drawer": "{% call drawer(x, x, actions=x) %}{{ x }}{% endcall %}",
    "page_header": "{% call page_header(x, intro=x, badge=x) %}{{ x }}{% endcall %}",
}


@pytest.mark.parametrize("call", _CALLS.values(), ids=_CALLS.keys())
def test_text_from_outside_cannot_become_markup(call: str) -> None:
    hostile = _Tags(_render(call, x=_EVIL, at=_AT))
    harmless = _Tags(_render(call, x="a-harmless-text", at=_AT))

    # The same tags with the same attributes: the text added neither.
    def shape(page: _Tags) -> list[tuple[str, list[str]]]:
        return [(tag, list(attrs)) for tag, attrs in page.tags]

    assert shape(hostile) == shape(harmless)
    assert not [tag for tag, _ in hostile.tags if tag == "script"]


def test_a_value_marked_as_safe_is_still_escaped() -> None:
    assert _render("{{ value(x) }}", x=Markup("<b>x</b>")) == "&lt;b&gt;x&lt;/b&gt;"


def test_facts_take_other_macros_and_plain_values() -> None:
    html = _render('{{ facts([("At", timestamp(at)), ("Fast", none), ("On", true)]) }}', at=_AT)
    page = _Tags(html)
    assert page.text.split() == ["At", "2026-12-22", "14:45", "UTC", "Fast", "—", "On", "true"]
    assert page.one("time")


@pytest.mark.parametrize(
    ("tone", "role"),
    [("info", "status"), ("success", "status"), ("warning", "alert"), ("error", "alert")],
)
def test_a_notice_speaks_up_only_for_trouble(tone: str, role: str) -> None:
    page = _Tags(_render("{{ notice('x', tone=tone) }}", tone=tone))
    outer = page.tags[0][1]
    assert outer["role"] == role
    assert f"alert-soft alert-{tone}" in (outer["class"] or "")


@pytest.mark.parametrize(
    "call",
    [
        "{{ timestamp(typo) }}",
        "{{ copy_id(typo) }}",
        "{{ value(typo) }}",
        "{{ typo | short_id }}",
        "{{ typo | format_ago }}",
        "{{ notice('x', tone='purple') }}",
    ],
)
def test_a_wrong_name_in_a_template_raises(call: str) -> None:
    with pytest.raises(UndefinedError):
        _render(call)


def test_the_kit_runs_no_script_from_the_markup() -> None:
    source = (templates_dir() / "_ui_kit.html").read_text(encoding="utf-8")
    assert not re.search(r"<script|<style|\son\w+=|\sx-|\s@\w|\sstyle=|javascript:", source)
    script = (static_src_dir() / "app" / "ui-kit.js").read_text(encoding="utf-8")
    assert not re.search(r"\beval\(|new Function|innerHTML|insertAdjacentHTML", script)
    head = (templates_dir() / "_head_assets.html").read_text(encoding="utf-8")
    assert '<script src="/ui/static/src/app/ui-kit.js" defer></script>' in head
