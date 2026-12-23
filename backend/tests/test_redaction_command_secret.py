# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A password that stands as one plain word on a command line is hidden in output text.

Log text, journal text and process lists show commands as they were
typed. The answer policy and the trace policy hide the value in each form
of the ``command_line_secret`` rule and keep the option names and the
other words readable. A harmless look-alike stays as it is.
"""

from __future__ import annotations

import itertools
from typing import Final

import pytest

from meho_backplane.redaction.command_secret import COMMAND_SECRET
from meho_backplane.redaction.engine import redact
from meho_backplane.redaction.flight_recorder._content import _CONTENT_POLICY, scrub_content
from meho_backplane.redaction.policy import RedactionPolicy
from meho_backplane.redaction.resolver import get_default_policy

PW: Final = "made-up-pw-4711"
#: Built from pieces, so secret scanners do not flag the lines that use them.
_USER_PW: Final = "bob" + ":" + PW
_PASSWORD_IS: Final = "pass" + "word="
_PUBLIC_KEY_ID: Final = "0x" + "1234ABCD" + "5678EF90"
_READER: Final = "reader" + ":"

_MARK: Final = "[REDACTED:command_line_secret]"
_KEY_MARK: Final = "[REDACTED:api_key]"


def _policies() -> tuple[RedactionPolicy, RedactionPolicy]:
    """The answer policy and the trace policy."""
    return get_default_policy(), _CONTENT_POLICY


def without_command_rule(policy: RedactionPolicy) -> RedactionPolicy:
    """*policy* as it is on main: without this rule."""
    rules = tuple(rule for rule in policy.rules if rule.pattern != "command_line_secret")
    assert len(rules) == len(policy.rules) - 1
    return policy.model_copy(update={"rules": rules})


def _answers(text: str) -> list[str]:
    """What the answer and the trace show of *text*."""
    return [redact(text, policy).redacted for policy in _policies()]


#: (line, text that must be gone, text that must stay)
HIDDEN: Final[list[tuple[str, str, str]]] = [
    (f"run --password {PW} --user a", PW, "--password"),
    (f"run --passwd={PW} next", PW, "run --"),
    (f"run --pass {PW} --pwd {PW}", PW, "--pwd"),
    (f"run --token {PW} --secret {PW}", PW, "--secret"),
    (f"run --api-key {PW} --client-secret={PW}", PW, "--api-key "),
    (f"run --db-password {PW} tail", PW, "tail"),
    (f"sshpass -p {PW} ssh -p 22 host", PW, "ssh -p 22 host"),
    (f"sshpass -p{PW} ssh host", PW, "ssh host"),
    (f"mysql -u root -p{PW} appdb", PW, "appdb"),
    (f"mariadb --host h -p{PW}", PW, "--host h"),
    (f"sqlcmd -S srv -U sa -P {PW} -Q x", PW, "-S srv"),
    (f"bcp db.t out f -U sa -P {PW}", PW, "db.t out f"),
    (f"osql -P {PW} -S srv", PW, "-S srv"),
    (f"nsrsqlsv -P {PW} -s backupsrv", PW, "-s backupsrv"),
    (f"ldapsearch -x -D cn=admin -w {PW} -b dc=x", PW, "-D cn=admin"),
    (f"ldapmodify -w{PW} -f f.ldif", PW, "-f f.ldif"),
    (f"curl -u {_USER_PW} https://h/x", PW, "bob:"),
    (f"curl -u{_USER_PW} https://h/x", PW, "https://h/x"),
    (f"curl --user {_USER_PW} https://h/x", PW, "--user bob:"),
    (f"smbclient //h/share -U bob%{PW} -c ls", PW, "bob%"),
    (f"DB_PASSWORD={PW} run", PW, " run"),
    (f"APP_PASS={PW} APP_PWD={PW} APP_SECRET={PW}", PW, "APP_PASS="),
    (f"API_TOKEN={PW} SIGNING_KEY={PW}", PW, "SIGNING_KEY="),
    (f"AWS_SECRET_ACCESS_KEY={PW} SECRET_KEY={PW}", PW, "AWS_SECRET_ACCESS_KEY="),
    # Every ``_KEY`` name is hidden, except a short list of names that hold no secret.
    *[
        (f"{name}_KEY={PW} run", PW, f"{name}_KEY=")
        for name in (
            "APP",
            "JWT",
            "AES",
            "ENC",
            "TLS",
            "SSL",
            "RSA",
            "KMS",
            "DB",
            "ROOT",
            "COOKIE",
            "WEBHOOK",
            "HASH",
            "ROUTING",
            "A",
        )
    ],
    (f"run --session-token {PW} --page-size 50", PW, "--page-size 50"),
    # A ``;`` inside a quoted or escaped argument does not end the command.
    (f'curl -H "Type: text; charset=utf-8" -u {_USER_PW} h', PW, "charset"),
    (f"curl -H 'a; b' -H a\\;b --user {_USER_PW} https://h/x", PW, "'a; b'"),
    # A quoted argument with a space is one word, also before the option.
    (f"sshpass -P 'Enter password:' -p {PW} ssh host", PW, "ssh host"),
]

#: Harmless text that looks like one of the forms.
KEPT: Final[list[str]] = [
    "ssh -p 22 host",
    "mkdir -p /tmp/x/y",
    "ls -p 8080",
    "mysql -P 3306 -h db",
    "mysql -p -h db",
    "sshpass -f /etc/pw ssh -p 22 host",
    "sqlcmd -S srv -p -Q x",
    "curl -s https://h/x",
    "curl -u bob https://h/x",
    "ldapsearch -x -W -b dc=x",
    "docker login --password-stdin",
    "run --token-file /etc/token --secret-name app",
    "run --no-password",
    "run --password --verbose",
    "PWD=/home/user",
    "SORT_ORDER=asc",
    "registry.example.com/app@sha256:0123456789abcdef",
    "uses: actions/checkout@v4",
    "images/logo@2x.png",
    "Server=db;Database=d",
    "pw=a b",
    "the password prompt was shown",
    # Names that look like a secret but hold none: a paging token, a ``_KEY``
    # name that does not name a secret key, a compiler option, a folder.
    "aws s3api list-objects-v2 --bucket b --next-token eyJNYXJrZXIiOiBudWxsfQ==",
    "list --continuation-token 1x2y3z --page-token p2",
    "NEXT_TOKEN=page-2 ./list.sh",
    "S3_KEY=path/to/object.tar.gz aws s3 cp",
    "PARTITION_KEY=tenant-1 SORT_KEY=created_at",
    "GPG_KEY=" + _PUBLIC_KEY_ID + " gpg --recv-keys",
    "PRIMARY_KEY=id FOREIGN_KEY=user_id CACHE_KEY=user:42",
    "SSH_PUBLIC_KEY=ssh-ed25519 PGP_KEY=" + _PUBLIC_KEY_ID,
    "mysql -pthread",
    "gcc $(mysql_config --cflags) main.c -pthread",
    "cd /srv; pwd=/tmp",
    "pwd=/tmp",
    "echo pwd=/srv/app; ls",
    "export PWD=/tmp; ls",
]


@pytest.mark.parametrize(("line", "gone", "kept"), HIDDEN)
def test_hidden_forms_lose_the_value_and_keep_the_words(line: str, gone: str, kept: str) -> None:
    for out in _answers(line):
        assert gone not in out
        assert kept in out
        assert "[REDACTED:" in out


@pytest.mark.parametrize("name", ["HASH_KEY", "ROUTING_KEY"])
def test_a_hash_or_routing_key_is_hidden_in_the_answer_and_the_trace(name: str) -> None:
    line = f"{name}={PW} run"
    trace, _fired = scrub_content(line)
    for out in (*_answers(line), trace):
        assert out == f"{name}={_MARK} run"


@pytest.mark.parametrize("line", KEPT)
def test_harmless_look_alikes_stay_as_they_are(line: str) -> None:
    assert COMMAND_SECRET.secret_spans(line) == []
    for out in _answers(line):
        assert _MARK not in out


#: Shorter than eight characters, so the api_key rule never hides it first.
SHORT: Final = "pw-4711"
_USER_SHORT: Final = "bob" + ":" + SHORT
#: (form, a line where it hides the value, a line of the same form that stays).
_EACH_FORM: Final[list[tuple[str, str, str]]] = [
    ("long option with a space", f"run --password {SHORT} -v", "run --password -v"),
    ("long option with =", f"run --client-secret={SHORT} -v", "run --client-secret= -v"),
    ("long option api-key", f"run --api-key {SHORT}", "run --api-keys-file k.txt"),
    ("sshpass -p", f"sshpass -p {SHORT} ssh host", "sshpass -f /etc/pw ssh -p 22 host"),
    ("mysql -p glued", f"mysql -u root -p{SHORT} db", "mysql -u root -p db"),
    ("mysqldump -p glued", f"mysqldump -p{SHORT} db", "mysqldump -P 3306 db"),
    ("mariadb -p glued", f"mariadb -p{SHORT} db", "mariadb -pthread db"),
    ("sqlcmd -P", f"sqlcmd -S srv -P {SHORT}", "sqlcmd -S srv -p 1433"),
    ("bcp -P", f"bcp t out f -P {SHORT}", "bcp t out f -p 1433"),
    ("osql -P", f"osql -S srv -P {SHORT}", "osql -S srv -E"),
    ("nsrsqlsv -P", f"nsrsqlsv -s srv -P {SHORT}", "nsrsqlsv -s srv -P -v"),
    ("ldapsearch -w", f"ldapsearch -x -w {SHORT} -b dc=x", "ldapsearch -x -W -b dc=x"),
    ("ldapmodify -w", f"ldapmodify -w {SHORT} -f f.ldif", "ldapmodify -W -f f.ldif"),
    ("curl -u", f"curl -u {_USER_SHORT} https://h/x", "curl -u bob https://h/x"),
    ("curl --user", f"curl --user {_USER_SHORT} https://h/x", "curl --user bob https://h/x"),
    ("smbclient -U", f"smbclient //h/s -U bob%{SHORT} -c ls", "smbclient //h/s -U bob -c ls"),
    ("environment _PASS", f"APP_PASS={SHORT} run", "APP_PASS= run"),
    ("environment _PWD", f"APP_PWD={SHORT} run", "PWD=/tmp run"),
    ("environment _PASSWORD", f"MYSQL_PASSWORD={SHORT} run", "MYSQL_PASSWORD= run"),
    ("environment _SECRET", f"APP_SECRET={SHORT} run", "APP_SECRET= run"),
    ("environment _TOKEN", f"CI_TOKEN={SHORT} run", "NEXT_TOKEN=page-2 run"),
    ("environment _KEY", f"SIGNING_KEY={SHORT} run", "PARTITION_KEY=tenant-1 run"),
    ("a port after -p", f"sshpass -p {SHORT} ssh host", "ssh -p 22 host"),
    ("a folder after -p", f"mysql -p{SHORT}", "mkdir -p a/b"),
    ("a paging token option", f"run --token {SHORT}", "run --next-token page-2"),
    ("an option that starts with ask", f"run --pass {SHORT}", "run --ask-pass x"),
    ("an option that starts with no", f"run --pass {SHORT}", "run --no-pass x"),
    ("an option that starts with skip", f"run --password {SHORT}", "run --skip-password x"),
    ("a shell variable", f"run --token {SHORT}", "run --token $CI_TOKEN"),
    ("a value hidden before", f"run --token {SHORT}", "run --token **** --token ***REDACTED***"),
]


@pytest.mark.parametrize(("form", "hidden", "kept"), _EACH_FORM, ids=[f for f, _, _ in _EACH_FORM])
def test_each_form_hides_one_case_and_keeps_another(form: str, hidden: str, kept: str) -> None:
    assert form
    for out in _answers(hidden):
        assert out == hidden.replace(SHORT, _MARK, 1)
    for out, on_main in zip(_answers(kept), _main_answers(kept), strict=True):
        assert out == on_main


def _main_answers(text: str) -> list[str]:
    return [redact(text, without_command_rule(policy)).redacted for policy in _policies()]


def test_a_quoted_operator_before_a_tool_name_hides_nothing() -> None:
    line = f"echo ';' mysql -p{PW} db"
    assert COMMAND_SECRET.secret_spans(line) == []
    assert _answers(line) == _main_answers(line)


def test_a_word_after_a_value_the_api_key_rule_hid_stays() -> None:
    line = f"run --secret token={PW} --user alice"
    expected = f"run --secret {_KEY_MARK} --user alice"
    assert _answers(line) == [expected, expected]
    assert _answers(line) == _main_answers(line)


@pytest.mark.parametrize("end", ["{} +", "\\;"])
def test_a_word_after_the_end_of_find_exec_is_not_an_option_of_the_tool(end: str) -> None:
    line = f"find . -exec mysql --version {end} -print"
    assert COMMAND_SECRET.secret_spans(line) == []
    assert _answers(line) == [line, line]


def test_the_value_is_hidden_on_every_line_of_a_log() -> None:
    log = f"start\nmysql -p{PW} db\nmiddle\nrun --token {PW}\nend"
    for out in _answers(log):
        assert out == f"start\nmysql -p{_MARK} db\nmiddle\nrun --token {_MARK}\nend"


def test_a_value_that_is_a_placeholder_is_left_alone() -> None:
    for line in (
        "--token=[REDACTED:api_key] x",
        "run --password [REDACTED] x",
        "run --token •••• x",
        "curl -u admin:***REDACTED*** https://example.invalid",
        "AWS_SECRET_ACCESS_KEY=***REDACTED*** app",
    ):
        assert COMMAND_SECRET.secret_spans(line) == []


def test_spans_never_overlap_and_are_left_to_right() -> None:
    text = (
        f"mysql -p{PW} --password {PW} DB_PASSWORD={PW}; --password=DB_PASS={PW} x\n"
        f"curl -u {_USER_PW} --user={_USER_PW} && APP_PASS={PW}"
    )
    spans = COMMAND_SECRET.secret_spans(text)
    assert len(spans) == 7
    assert spans == sorted(spans)
    assert all(a[1] <= b[0] for a, b in itertools.pairwise(spans))
    assert all(text[a:b].endswith(PW) for a, b in spans)


#: (line, the whole filter output): only the value goes, every other word stays.
_WHOLE_OUTPUT: Final[list[tuple[str, str]]] = [
    (
        f"run --{_PASSWORD_IS}{PW} --user alice --verbose",
        f"run --{_KEY_MARK} --user alice --verbose",
    ),
    (f"run --{_PASSWORD_IS}ab12cd --user alice", f"run --password={_MARK} --user alice"),
    (f"run -{_PASSWORD_IS}{PW} --user alice", f"run -{_KEY_MARK} --user alice"),
    (f"login {_PASSWORD_IS}{PW} user=alice; echo ok", f"login {_KEY_MARK} user=alice; echo ok"),
    (
        f"run --{_PASSWORD_IS}{PW} --user alice; mode=fast",
        f"run --{_KEY_MARK} --user alice; mode=fast",
    ),
    (
        f"sshpass -P 'Enter password:' -p {PW} ssh host",
        f"sshpass -P 'Enter password:' -p {_MARK} ssh host",
    ),
    (f"run --password {PW}; echo ok", f"run --password {_MARK}; echo ok"),
    (f"mysql -p{PW} db | tee log", f"mysql -p{_MARK} db | tee log"),
    ("DB_PASSWORD=ab12cd next", f"DB_PASSWORD={_MARK} next"),
    ("DB_PASSWORD=ab12cd; echo ok", f"DB_PASSWORD={_MARK}; echo ok"),
]


@pytest.mark.parametrize(("line", "expected"), _WHOLE_OUTPUT)
def test_only_the_value_is_replaced(line: str, expected: str) -> None:
    assert _answers(line) == [expected, expected]


def test_the_trace_scrub_hides_what_the_answer_hides() -> None:
    line = f"exec mysql -u root -p{PW} appdb; run --token {PW} x; DB_PASS={PW}"
    answer = redact(line, get_default_policy()).redacted
    trace, fired = scrub_content(line)
    assert fired is True
    assert PW not in answer
    assert trace == answer


#: (line, the text before the value): a URL or a share path that ends in a
#: program name. ``curl`` and ``smbclient`` stay the program.
_PATH_ENDS_IN_A_PROGRAM: Final[list[tuple[str, str]]] = [
    (
        f"curl https://example.test/login -u reader:{PW}",
        "curl https://example.test/login -u reader:",
    ),
    (f"curl example.test/mysql -u reader:{PW}", "curl example.test/mysql -u reader:"),
    (f"smbclient //files/login -U bob%{PW}", "smbclient //files/login -U bob%"),
    (
        f"curl --data -- https://example.test/login -u reader:{PW}",
        "curl --data -- https://example.test/login -u reader:",
    ),
    (
        f"kubectl exec pod/web -- curl --data -- https://example.test/login -u reader:{PW}",
        "kubectl exec pod/web -- curl --data -- https://example.test/login -u reader:",
    ),
]


@pytest.mark.parametrize(("line", "kept"), _PATH_ENDS_IN_A_PROGRAM)
def test_curl_and_smbclient_stay_the_program_after_a_path_that_ends_in_a_program(
    line: str, kept: str
) -> None:
    assert _answers(line) == [kept + _MARK, kept + _MARK]


#: (line, its secret value): a tool that is the program that runs, after a
#: command that runs it, after a variable or ``--``, or from any folder.
TOOLS_THAT_RUN: Final[list[tuple[str, str]]] = [
    (f"{before}mysql -p{PW} appdb{after}", PW)
    for before, after in (
        ("sudo -n ", ""),
        ("/opt/tools/", ""),
        ("sudo -u root -H ", ""),
        ("nice -n 5 ", ""),
        ("env LANG=C ", ""),
        ("LANG=C ", ""),
        ("kubectl exec db-0 -- ", ""),
        ("if true; then ", "; fi"),
        ("docker exec db ", ""),
        ("root 1234 0.0 0.1 12345 678 ? S 10:00 0:00 /opt/tools/", ""),
        (f"sshpass -p {PW} /opt/tools/", ""),
        ("sudo ", ""),
        ("sudo -E ", ""),
        ("timeout 5 ", ""),
        ("chroot /x ", ""),
        ("nohup ", " &"),
        ("xargs -I{} ", " {}"),
        ("kubectl exec pod -- ", ""),
        ("docker exec ctr ", ""),
        ("docker exec -i mysql ", ""),
        ("./", ""),
        ("Nov 15 agent[41]: exec ", ""),
        ("kubectl exec -n default pod/curl -- ", ""),
        ("kubectl exec -n default curl -- ", ""),
    )
]


@pytest.mark.parametrize(("line", "secret"), TOOLS_THAT_RUN)
def test_a_tool_that_runs_after_a_command_or_from_any_folder_is_read(
    line: str, secret: str
) -> None:
    """``sudo -n mysql``, ``/opt/tools/mysql`` and the like: only the password is replaced."""
    expected = line.replace(secret, _MARK)
    assert _answers(line) == [expected, expected]


#: A line where more than one tool starts as a program: each keeps its
#: options to the end of the command.
_EVERY_TOOL_KEEPS_ITS_OPTIONS: Final[list[str]] = [
    # A container tool runs curl or smbclient with no ``--`` before it.
    f"docker exec app curl --data -- https://example.test/login -u reader:{PW}",
    f"kubectl exec web curl -- https://example.test/login -u reader:{PW}",
    f"podman exec web smbclient -- //h/mysql -U user%{PW}",
    # A container tool after a log or prompt prefix.
    f"+ kubectl exec -n default pod/curl -- mysql -p{PW}",
    f"Nov 15 agent[41]: kubectl exec -n default curl -- mysql -p{PW}",
    f"$ kubectl exec -n default smbclient -- curl https://example.test/api -u reader:{PW}",
]


@pytest.mark.parametrize("line", _EVERY_TOOL_KEEPS_ITS_OPTIONS)
def test_every_tool_that_starts_keeps_its_options_to_the_end_of_the_command(line: str) -> None:
    expected = line.replace(PW, _MARK)
    assert _answers(line) == [expected, expected]


#: Harmless commands after a wrapper, or with an option that takes no
#: value or an empty value.
_AFTER_WRAPPERS: Final[list[str]] = [
    "sudo find mysql -print",
    "sudo find /opt/tools/mysql -print",
    'find "some folder" mysql -print',
    "sudo -u root find mysql -prune",
    "sudo -E find mysql -print",
    "nice -n 5 find mysql -perm 644",
    "ionice -c3 find mysql -print",
    "xargs find mysql -print",
    "env LANG=C find mysql -print",
    "time find mysql -print",
    "timeout 5 find mysql -print",
    "chroot /x find mysql -print",
    "nohup find mysql -print",
    "command find mysql -print",
    "exec find mysql -print",
    "doas find mysql -print",
    "stdbuf -oL find mysql -print",
    "if true; then find mysql -print; fi",
    "sudo find mysql -print; echo ok",
    "sudo find mysql -perm -4000",
    "sudo du mysql -ph",
    "sudo tail mysql -pretty",
    "ansible-playbook --ask-pass site.yml",
    "ansible-playbook --ask-become-pass site.yml",
    "ansible-playbook --ask-vault-pass site.yml",
    "mysql --skip-password -h db",
    'run --password="" -v',
    "DB_PASSWORD='' run",
    "ps -p 123",
    "ssh -p 22 host",
    "mkdir -p a/b",
    "cp -p a b",
    "tar -pcf a.tar dir",
    "curl -u name https://x",
    "mysql -P 3306 -h db",
    "gcc -pthread x.c",
]
#: Ordinary command lines with no secret in them.
ORDINARY: Final[list[str]] = [
    *KEPT,
    *_AFTER_WRAPPERS,
    "kubectl get pods -n kube-system -o wide",
    "systemctl restart nginx.service && journalctl -u nginx -n 50",
    "tar -czf /tmp/backup.tgz /etc/nginx; ls -la /tmp",
    "psql -h db -U app -d appdb -c 'select 1'",
    "mysql -u root -h db -P 3306 appdb",
    "ssh -i ~/.ssh/id_ed25519 -p 2222 admin@host uptime",
    "curl -sS -H 'Accept: application/json' https://example.invalid/api/v1/x",
    'sh -c "echo hello; date"',
    "find / -name '*.log' -mtime +7 -print",
    "Server=db;Database=d;User ID=app;Encrypt=true",
    "rsync -avz --delete src/ dest/\nrsync done",
    "docker run --rm -e LOG_LEVEL=debug -p 8080:80 nginx:1.27",
    # A tool name that ends a path of a file, or that is the value of an
    # option, a container name or an argument of a command that takes files.
    "find /tmp/mysql -print",
    "ls -d /var/lib/mysql -print",
    "docker run --name mysql -p3306:3306 mysql",
    "docker run --hostname curl -u1000:1000 -p8080:80 nginx",
    "kubectl -n mysql get pods -owide -p1",
    "docker run --name=mysql -p3306:3306 mysql",
    "docker exec -it mysql psql -p5432",
    "sudo -u mysql -p3306",
    "find mysql -print",
]


@pytest.mark.parametrize("line", ORDINARY)
def test_a_line_without_a_secret_is_the_same_as_on_main(line: str) -> None:
    """The answer and the trace are byte for byte what main makes of the line."""
    assert _answers(line) == _main_answers(line)


@pytest.mark.parametrize("brk", ["\n", "\r\n", "\n\n", " \n\t"])
def test_a_working_folder_after_a_command_on_the_line_above_stays(brk: str) -> None:
    text = f"cd /srv;{brk}PWD=/tmp\nnext line"
    trace, _fired = scrub_content(text)
    for out in (*_answers(text), trace):
        assert out == text

    lower_text = f"cd /srv;{brk}pwd=/tmp\nnext line"
    lower_trace, lower_fired = scrub_content(lower_text)
    assert lower_fired is True
    assert "/tmp" not in lower_trace


#: (line, the whole answer and trace): a word starts a program only in
#: program position. The option of a wrapper and its value go to the
#: wrapper; a glued option value, a URL or a host path starts no program.
_PROGRAM_POSITION: Final[list[tuple[str, str]]] = [
    (
        f"kubectl exec -n default pod/curl -- sudo -u root mysql -p{PW}",
        f"kubectl exec -n default pod/curl -- sudo -u root mysql -p{_MARK}",
    ),
    # A folder whose name starts with a dot is not a host.
    (f".local/bin/mysql -p{PW}", f".local/bin/mysql -p{_MARK}"),
    # curl runs no other program: its own ``-u`` holds the password.
    (
        f"curl -s https://example.test/a sudo -u {_READER}{PW} sqlcmd -P eth0",
        f"curl -s https://example.test/a sudo -u {_READER}{_MARK} sqlcmd -P eth0",
    ),
    (f"curl -u{_READER}{PW}/login $URL", f"curl -u{_READER}{_MARK} $URL"),
    (f"curl -o out.txt -u{_READER}{PW}/ldapsearch", f"curl -o out.txt -u{_READER}{_MARK}"),
    (f"smbclient //h/s -Uuser%{PW}/mongosh", f"smbclient //h/s -Uuser%{_MARK}"),
]
#: Lines where a URL, a host path or a file name ends in a tool name.
_NO_PROGRAM_HERE: Final[list[str]] = [
    "curl ${BASE_URL}/ldapsearch -w %{http_code}",
    "curl https://example.test/mysql -o out.txt -pfoo",
    "wget https://example.test/sqlcmd -P /tmp/downloads",
    "+ find mysql -print",
    # curl runs no other program, so these options stay with curl.
    "curl -s https://example.test/a sqlcmd -P eth0",
    "curl https://example.test/a ldapsearch -w %{http_code}",
]


@pytest.mark.parametrize(("line", "expected"), _PROGRAM_POSITION)
def test_only_a_word_in_program_position_starts_a_program(line: str, expected: str) -> None:
    trace, _fired = scrub_content(line)
    assert [*_answers(line), trace] == [expected, expected, expected]


@pytest.mark.parametrize("line", _NO_PROGRAM_HERE)
def test_a_url_a_host_path_or_a_file_name_starts_no_program(line: str) -> None:
    trace, _fired = scrub_content(line)
    on_main = _main_answers(line)
    assert _answers(line) == on_main
    assert trace == on_main[1] == line
