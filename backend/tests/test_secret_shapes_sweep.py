# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Each place hides at least the vendor tokens that the v0.48.0 patterns hide.

The v0.48.0 patterns are kept here as fixed text:

* ``_OLD_SHARED``: the vendor token pattern of the redaction engine, which
  hides a token in the stored result of a call;
* ``_OLD_COMMAND``: the vendor token pattern of the command preview.

One sweep of made-up values, built at run time, goes through each place
that reads the one list: the stored result, the command preview, the
knowledge page check and the session upload check. A value that an old
pattern matches must be hidden (or refused) by the place at this head.

The command preview leaves out four forms of ``_OLD_COMMAND`` on purpose,
because they are not real token forms (see :data:`_LEFT_OUT_OF_THE_COMMAND`).
The command line client keeps its own v0.48.0 patterns word for word, and
``cli/internal/cmd/sessions/secretcheck_sweep_test.go`` runs the same sweep
in Go.
"""

from __future__ import annotations

import re
import secrets
import string
from collections.abc import Callable, Iterator

import pytest

from meho_backplane.redaction.patterns import VENDOR_TOKEN_SHAPES
from tests.test_secret_shapes_table import PLACES, Place

_OLD_SHARED = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"gh[pousr]_[A-Za-z0-9]{36,255}"
    r"|github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|(?:xoxe\.)?xox[a-z]-[0-9]{1,20}(?:-[0-9]{1,20}){0,3}-[A-Za-z0-9]{20,255}"
    r"|xoxd-(?:[A-Za-z0-9]|%[0-9A-Fa-f]{2}){40,1000}"
    r"|[rs]k_live_[A-Za-z0-9]{24,255}"
    r")(?![A-Za-z0-9_])"
)
_OLD_COMMAND = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"
)

#: The forms of ``_OLD_COMMAND`` that the command preview leaves out, with
#: the reason. Every other value it matched is hidden at this head.
_LEFT_OUT_OF_THE_COMMAND: dict[str, re.Pattern[str]] = {
    # The real fine-grained form is 22 and 59 letters or digits.
    "github_pat_ with another length than the real one": re.compile(
        r"github_pat_(?![A-Za-z0-9]{22}_[A-Za-z0-9]{59}$)"
    ),
    # A real chat token starts with a team number, or is the older bot form.
    "a chat prefix with no team number": re.compile(
        r"xox[abprs]-(?!(?:[0-9]{1,20}(?:-[0-9]{1,20}){0,3}-[A-Za-z0-9]{20,255}"
        r"|(?<=xoxb-)[0-9]{8,14}-[A-Za-z0-9]{18,26})$)"
    ),
    # The bound keeps the scan time in step with the length of the text.
    "glpat- after the length bound": re.compile(r"glpat-[A-Za-z0-9_-]{256}"),
    "ghp_ and the other GitHub prefixes after the length bound": re.compile(
        r"gh[pousr]_[A-Za-z0-9]{256}"
    ),
}

_ALNUM = string.ascii_letters + string.digits


def _word(length: int, alphabet: str = _ALNUM) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _digits(length: int) -> str:
    return _word(length, string.digits)


def _cookie(units: int, *, percent: bool) -> str:
    parts = [_word(1) for _ in range(units)]
    if percent:
        parts[::7] = ["%2F"] * len(parts[::7])
    return "xoxd-" + "".join(parts)


def sweep_values() -> Iterator[str]:
    """The made-up values of the sweep, one for each point of each dimension."""
    for letter in string.ascii_lowercase:
        for team in range(1, 22):
            yield f"xox{letter}-{_digits(team)}-{_word(20)}"
        yield f"xoxe.xox{letter}-1-{_word(20)}"
        yield f"xox{letter}-{_digits(12)}-{_digits(12)}-{_digits(13)}-{_digits(2)}-{_word(20)}"
        yield f"xox{letter}-{_word(12)}"
    for team in (7, 8, 14, 15):
        for tail in (17, 18, 19, 26, 27):
            yield f"xoxb-{_digits(team)}-{_word(tail)}"
    for units in (39, 40, 41, 400, 801, 1000, 1001):
        yield _cookie(units, percent=False)
        yield _cookie(units, percent=True)
    for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "glpat-", "sk_live_", "rk_live_"):
        for length in (19, 20, 23, 24, 35, 36, 255, 256, 300):
            yield prefix + _word(length)
    yield f"github_pat_{_word(22)}_{_word(59)}"
    yield f"github_pat_{_word(30)}"
    yield f"github_pat_{_word(22)}_{_word(60)}"
    for prefix in ("AKIA", "ASIA"):
        for length in (15, 16, 17):
            yield prefix + _word(length, string.ascii_uppercase + string.digits)


def _old_shared_hides(value: str) -> bool:
    return _OLD_SHARED.fullmatch(value) is not None


def _old_command_hides(value: str) -> bool:
    if _old_shared_hides(value):
        return True
    if _OLD_COMMAND.fullmatch(value) is None:
        return False
    return not any(form.match(value) for form in _LEFT_OUT_OF_THE_COMMAND.values())


#: What each place hid at v0.48.0, for the values of the sweep. The
#: knowledge page check and the session upload check had no vendor token
#: rule; they read the one list now, so they must hide what it hid.
_OLD: dict[str, Callable[[str], bool]] = {
    "stored": _old_shared_hides,
    "command": _old_command_hides,
    "knowledge": _old_shared_hides,
    "session": _old_shared_hides,
}


def _sentence(value: str) -> str:
    return f"the run on Monday used {value} at noon"


def misses(old: Callable[[str], bool], hides: Callable[[str], bool]) -> list[str]:
    """The values of the sweep that *old* hides and *hides* does not."""
    return [value for value in sweep_values() if old(value) and not hides(value)]


@pytest.mark.parametrize("place", [p for p in PLACES if p.name in _OLD], ids=lambda p: p.name)
def test_each_place_hides_what_it_hid_before(place: Place) -> None:
    missed = misses(_OLD[place.name], lambda value: value not in place.run(_sentence(value)))
    assert missed == []


def _list_hides(shapes: tuple[str, ...]) -> Callable[[str], bool]:
    pattern = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(shapes) + r")(?![A-Za-z0-9_])")
    return lambda value: pattern.search(_sentence(value)) is not None


def test_the_shared_list_hides_every_old_value() -> None:
    assert misses(_old_command_hides, _list_hides(VENDOR_TOKEN_SHAPES)) == []


def _narrower(shape: str) -> str:
    """*shape* with the lower bound of its first ranged repeat one higher.

    A form with no ranged repeat gets its first fixed repeat one longer.
    """
    for bound in (r"\{(\d+),", r"\{(\d+)\}"):
        narrower = re.sub(bound, lambda m: m[0].replace(m[1], str(int(m[1]) + 1)), shape, count=1)
        if narrower != shape:
            return narrower
    raise AssertionError(f"no repeat in {shape}")


@pytest.mark.parametrize("index", range(len(VENDOR_TOKEN_SHAPES)))
def test_a_narrower_form_is_found(index: int) -> None:
    shapes = list(VENDOR_TOKEN_SHAPES)
    shapes[index] = _narrower(shapes[index])
    assert shapes[index] != VENDOR_TOKEN_SHAPES[index]
    assert misses(_old_command_hides, _list_hides(tuple(shapes))) != []
