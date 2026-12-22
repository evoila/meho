# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The shared command-line hider reads ``-p`` per caller.

* Without ``p_programs`` (the ``k8s.job.create`` command line), ``-p`` is a
  secret flag after any program.
* ``hide_shell_script`` (the ``linux.script.run`` script) treats ``-p`` as a
  secret flag only for ``sshpass``, ``mysql*``, ``mariadb*``, ``mongo*``
  and a command with the word ``login``, also with the value glued to it,
  and a new line ends the command. It also hides a password glued to
  ``-u`` (``curl -uuser:password``).
* ``read_programs`` names the program of each command on a command line.
"""

from __future__ import annotations

import time

import pytest

from meho_backplane.redaction.command_line import (
    HIDDEN,
    hide_command_text,
    hide_in_text,
    hide_shell_script,
)
from meho_backplane.redaction.command_program import read_programs
from meho_backplane.redaction.shell_words import SHELL_TOKEN
from tests._time_limits import wallclock_limit

_FAKE = "made-up-value-not-real-4471"
_USER = "admin"


def test_command_line_reads_dash_p_as_a_secret_flag_after_any_program() -> None:
    text, pending = hide_command_text(f"mytool -p {_FAKE}; id", None, shell=True)
    assert text == f"mytool -p {HIDDEN}; id"
    assert pending is None


def test_command_line_keeps_a_flag_waiting_across_a_new_line() -> None:
    text, _ = hide_command_text(f"mytool --password\n{_FAKE}", None, shell=True)
    assert _FAKE not in text


def test_shell_script_reads_dash_p_only_for_password_programs() -> None:
    script = f"mkdir -p /tmp/x\nsudo sshpass -p {_FAKE} ssh deploy@host id\nmariadb -p{_FAKE}\n"
    assert hide_shell_script(script) == (
        f"mkdir -p /tmp/x\nsudo sshpass -p {HIDDEN} ssh deploy@host id\nmariadb -p{HIDDEN}\n"
    )


def test_shell_script_ends_a_waiting_flag_at_a_new_line() -> None:
    script = "mytool --password\nid\n"
    assert hide_shell_script(script) == script


def test_shell_script_reads_dash_p_inside_a_bash_c_string() -> None:
    script = f"bash -c 'mkdir -p /tmp/x; mysql -p{_FAKE} -e \"select 1\"'\n"
    shown = hide_shell_script(script)
    assert _FAKE not in shown
    assert "mkdir -p /tmp/x" in shown


def test_shell_script_reads_dash_p_for_mongo_tools_and_login_commands() -> None:
    script = (
        f"mongosh -u admin -p {_FAKE}\n"
        f"docker login -u bot -p{_FAKE} registry.example.invalid\n"
        f"helm registry login registry.example.invalid -u bot -p {_FAKE}\n"
        "docker run -d -p 8080:80 nginx\n"
    )
    assert hide_shell_script(script) == (
        f"mongosh -u admin -p {HIDDEN}\n"
        f"docker login -u bot -p{HIDDEN} registry.example.invalid\n"
        f"helm registry login registry.example.invalid -u bot -p {HIDDEN}\n"
        "docker run -d -p 8080:80 nginx\n"
    )


def test_shell_script_hides_a_password_glued_to_dash_u() -> None:
    script = f"curl -u{_USER}:{_FAKE} https://example.invalid/api\ncurl -uadmin https://example.invalid\n"
    assert hide_shell_script(script) == (
        f"curl -u{_USER}:{HIDDEN} https://example.invalid/api\ncurl -uadmin https://example.invalid\n"
    )


def test_a_flag_waits_for_its_value_across_a_line_continuation() -> None:
    text, pending = hide_command_text(f"curl -u \\\n  {_USER}:{_FAKE} -k", None, shell=True)
    assert text == f"curl -u \\\n  {_USER}:{HIDDEN} -k"
    assert pending is None
    script = f"mysql \\\n  -p \\\n  {_FAKE} appdb\nmkdir -p \\\n  /tmp/x\n"
    assert hide_shell_script(script) == (
        f"mysql \\\n  -p \\\n  {HIDDEN} appdb\nmkdir -p \\\n  /tmp/x\n"
    )


_ONE_MIB = 1 << 20
_TIME_LIMIT_SECONDS = 2.0


@pytest.mark.parametrize("unit", ["x", "-x", "a://", "1+"])
def test_shell_script_with_one_very_long_line_is_hidden_within_the_time_bound(unit: str) -> None:
    script = unit * (_ONE_MIB // len(unit))
    started = time.perf_counter()
    shown = hide_shell_script(script)
    assert time.perf_counter() - started < wallclock_limit(_TIME_LIMIT_SECONDS)
    assert shown == script


_HALF_MIB = 1 << 19


def test_quoted_part_with_many_words_is_hidden_within_the_time_bound() -> None:
    words = "w " * (_HALF_MIB // 2)
    script = f'echo "{words}" --password {_FAKE}\n'
    started = time.perf_counter()
    shown = hide_shell_script(script)
    assert time.perf_counter() - started < wallclock_limit(_TIME_LIMIT_SECONDS)
    assert shown == f'echo "{words}" --password {HIDDEN}\n'


def test_url_password_is_still_hidden_inside_a_long_line() -> None:
    script = "x" * _ONE_MIB + f" curl https://{_USER}:{_FAKE}@host.example.invalid/\n"
    started = time.perf_counter()
    shown = hide_shell_script(script)
    assert time.perf_counter() - started < wallclock_limit(_TIME_LIMIT_SECONDS)
    assert _FAKE not in shown
    assert f"https://{_USER}:{HIDDEN}@host.example.invalid/" in shown


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"https://{_USER}:{_FAKE}@h/", f"https://{_USER}:{HIDDEN}@h/"),
        (f"1abc://{_USER}:{_FAKE}@h", f"1abc://{_USER}:{HIDDEN}@h"),
        (f"+a.b-c://{_USER}:{_FAKE}@h", f"+a.b-c://{_USER}:{HIDDEN}@h"),
        (f"x=postgres://{_USER}:{_FAKE}@h:5432/db", f"x=postgres://{_USER}:{HIDDEN}@h:5432/db"),
        (f"1://{_USER}:{_FAKE}@h", f"1://{_USER}:{_FAKE}@h"),
        (f"://{_USER}:{_FAKE}@h", f"://{_USER}:{_FAKE}@h"),
        (f"https://{_USER}@h/:{_FAKE}@", f"https://{_USER}@h/:{_FAKE}@"),
    ],
)
def test_url_password_cases_keep_their_hidden_text(text: str, expected: str) -> None:
    assert hide_in_text(text) == expected


@pytest.mark.parametrize(
    ("command", "programs"),
    [
        ("snmpwalk -v2c -c v h", ["snmpwalk"]),
        ("/usr/bin/snmpget -c v h", ["/usr/bin/snmpget"]),
        ("env LC_ALL=C snmpwalk -v2c -c v h", ["snmpwalk"]),
        ("env -u HOME -i snmpwalk -c v h", ["snmpwalk"]),
        ("LC_ALL=C snmpwalk -c 'v' \"$target\"", ["snmpwalk"]),
        ("2>/dev/null snmpwalk -c 'v' \"$target\"", ["snmpwalk"]),
        ("> out.txt snmpwalk -c v h", ["snmpwalk"]),
        ("sudo snmpwalk -c v h", ["snmpwalk"]),
        ("sudo -u root -- snmpwalk -c v h", ["snmpwalk"]),
        ("sudo --user=root snmpwalk -c v h", ["snmpwalk"]),
        ("sudo -u root LANG=C snmpwalk -c v h", ["snmpwalk"]),
        ('sudo "-u" root "LANG=C" snmpwalk -c v h', ["snmpwalk"]),
        ("env 'LANG=C' snmpwalk -c v h", ["snmpwalk"]),
        ('"LANG=C" snmpwalk -c v h', ['"LANG=C"']),
        ('sudo -u"$run_as" snmpwalk -c v h', ["snmpwalk"]),
        ("true |\\\nsnmpwalk -c v h", ["true", "snmpwalk"]),
        ("timeout 5 snmpwalk -c v h", ["snmpwalk"]),
        ("timeout -s KILL 5 nice -n 5 nohup snmpwalk -c v h", ["snmpwalk"]),
        ("nice -n5 snmpwalk -c v h", ["snmpwalk"]),
        ("kubectl exec poller -- snmpwalk -c v h", ["kubectl", "snmpwalk"]),
        ("kubectl -n ops exec -it poller -c tools -- snmpwalk -c v h", ["kubectl", "snmpwalk"]),
        ("docker exec poller -- snmpwalk -c v h", ["docker", "snmpwalk"]),
        ("ssh poller snmpwalk -c v h", ["ssh", "snmpwalk"]),
        ("ssh -p 22 -i id_ops -c aes256-ctr ops@poller snmpwalk -c v h", ["ssh", "snmpwalk"]),
        ("echo start; snmpwalk -c v h && id | wc -l", ["echo", "snmpwalk", "id", "wc"]),
        ("echo start\nsnmpwalk -c v h", ["echo", "snmpwalk"]),
        ("for h in a b; do snmpwalk -c v $h; done", ["for", "snmpwalk", "done"]),
        ('kubectl exec snmpwalk -- sh -c "id"', ["kubectl", "sh"]),
        ("docker exec snmpwalk sh -c whoami", ["docker", "sh"]),
        ("docker exec -u ops -w /tmp box snmpget -c v h", ["docker", "snmpget"]),
        ("docker exec box -- snmpget -c v h", ["docker", "snmpget"]),
        ("grep snmpwalk -c /var/log/messages", ["grep"]),
        ("kubectl run snmpwalk -- snmpwalk -c v h", ["kubectl"]),
    ],
)
def test_read_programs_names_the_program_of_each_shell_command(
    command: str, programs: list[str]
) -> None:
    words = SHELL_TOKEN.findall(command)
    found = read_programs(words, shell=True)
    assert [words[i] for i in found.programs] == programs


@pytest.mark.parametrize(
    ("items", "programs", "scripts"),
    [
        (["snmpwalk", "-v2c", "-c", "v", "h"], ["snmpwalk"], []),
        (["env", "LC_ALL=C", "snmpwalk", "-c", "v"], ["snmpwalk"], []),
        (["kubectl", "exec", "poller", "--", "snmpwalk", "-c", "v"], ["kubectl", "snmpwalk"], []),
        (["sh", "-c", "snmpwalk -c v h"], ["sh"], ["snmpwalk -c v h"]),
        (["bash", "-lc", "snmpwalk -c v h"], ["bash"], ["snmpwalk -c v h"]),
        (["ssh", "poller", "snmpwalk -c v h"], ["ssh"], ["snmpwalk -c v h"]),
        (["kubectl", "exec", "snmpwalk", "--", "sh", "-c", "id"], ["kubectl", "sh"], ["id"]),
        (["grep", "snmpwalk", "-c", "/var/log/messages"], ["grep"], []),
        (["myapp", "-c", "snmpwalk -c v h"], ["myapp"], []),
    ],
)
def test_read_programs_names_the_program_and_the_scripts_of_a_command_list(
    items: list[str], programs: list[str], scripts: list[str]
) -> None:
    found = read_programs(items, shell=False)
    assert [items[i] for i in found.programs] == programs
    assert [items[i] for i in sorted(found.scripts)] == scripts


def test_read_programs_finds_no_program_in_one_argument() -> None:
    words = ["snmpwalk", " ", "-c", " ", "v", " ", "h"]
    assert read_programs(words, shell=False, at_start=False).programs == []


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("snmpwalk -v2c -c v1 h", f"snmpwalk -v2c -c {HIDDEN} h"),
        ("snmpwalk -cv1 h", f"snmpwalk -c{HIDDEN} h"),
    ],
)
def test_the_community_preview_hides_the_value_and_no_more(command: str, expected: str) -> None:
    assert hide_shell_script(command) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('snmpwalk -c\\" h', f"snmpwalk -c{HIDDEN} {HIDDEN}"),
        ('snmpwalk "-c\\\n" v1 h', f"snmpwalk -c{HIDDEN} {HIDDEN} h"),
        ("snmpwalk -c$community v1 h", f"snmpwalk -c{HIDDEN} {HIDDEN} h"),
        ("snmpwalk -c$community; echo v1", f"snmpwalk -c{HIDDEN}; echo v1"),
    ],
)
def test_an_unsure_flag_hides_the_next_word_unless_a_shell_operator_ends_the_word(
    command: str, expected: str
) -> None:
    assert hide_shell_script(command) == expected
