# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Rule ``command_line_secret``: a password that stands as one plain word on a command line.

Log text, journal text and process lists show commands as they were typed.
This finder reports only the value of a password, so the option name and
the other words stay readable. It reads the text line by line, splits each
line into shell words with the one shell word reader
(:mod:`.shell_words`), and splits the words into commands at the shell
operators (``;``, ``&&``, ``|``).

Hidden is a value that is one plain shell word (no quote, no ``\\``):

* after a long option whose last name word is ``password``, ``passwd``,
  ``pass``, ``pwd``, ``passphrase``, ``token`` or ``secret``, or whose name
  ends in ``api-key``, with a space or ``=`` before the value
  (``--password VALUE``, ``--client-secret=VALUE``);
* after a short option of a known tool in the same command:
  ``sshpass -p VALUE``; ``-pVALUE`` of the programs that take a password
  after ``-p`` (``mysql``, ``mysqldump``, ``mariadb``); ``-P VALUE`` of
  ``sqlcmd``, ``bcp``, ``osql`` and ``nsrsqlsv``; ``-w VALUE`` of
  ``ldapsearch`` and ``ldapmodify``; the SNMP community after ``-c`` of
  the Net-SNMP commands (``snmpwalk``, ``snmpget``); the part after the first ``:`` of
  ``curl -u`` or ``--user``; the part after the first ``%`` of
  ``smbclient -U``. A short option may also carry its value glued to it
  (``-wVALUE``);
* after an environment-style name that ends in ``_PASS``, ``_PWD``,
  ``_PASSWORD``, ``_SECRET``, ``_TOKEN`` or ``_KEY`` and ``=``.

A word starts a program only in program position: at the start of a
command, after a command that runs the next one (``sudo -u root``,
``nice -n 5``, ``timeout 5``, ``env LANG=C``), after ``--``, or after the
words of a log line or a process list. A word does not start a program
when it is a file or a name of another command (``find mysql -print``),
the value of an option, glued to it or not (``docker run --name mysql``,
``curl -ureader:VALUE/login``), a container name (``docker exec mysql``),
or a URL or a host path (``https://h/login``, ``${BASE_URL}/ldapsearch``,
``example.test/mysql``, ``//h/mysql``). A path such as ``/bin/login``,
``./mysql``, ``.local/bin/mysql`` or ``pod/curl`` names a program by its
last part: a first part that starts with a dot is a folder, not a host.

Every tool that starts as a program keeps its options to the end of the
command. A later program does not end them: in ``kubectl exec pod/curl --
mysql -p...`` the ``-p`` of ``mysql`` counts. ``curl`` and ``smbclient``
run no other program: a later word of their command starts no program,
except right after ``--``. The options of the tools
read so far also count while a wrapper waits for its program, except on
the options of that wrapper and their values (``sudo -u root``).

These stay: a port or a folder after ``-p`` (``ssh -p 22``, ``mkdir -p``),
``-pthread``, paging tokens (``--next-token``, ``NEXT_TOKEN``), option
names that start with ``no``, ``ask`` or ``skip``, ``_KEY`` names that hold
no secret (``S3_KEY``, ``PARTITION_KEY``), an empty value, a value that
starts with ``-``, a shell variable (``$DB_PASS``), and a value that an
earlier rule hid (a ``[REDACTED...]`` mark, ``***REDACTED***``, or only
mask characters).

Each line is read once, word by word, and each word gets a fixed number of
checks, however many tools start. So the time grows in step with the
length of the text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

from meho_backplane.redaction.shell_words import (
    OPERATOR_CHARS,
    SHELL_TOKEN,
    SNMP_COMMUNITY_PROGRAMS,
    takes_password_after_p,
)

__all__ = ["COMMAND_SECRET", "MASK_CHARS"]

#: The characters a tool prints in place of a typed password: ``*``, the
#: bullets ``•`` and ``●``, and the middle dot ``·``. A value
#: made only of them is not a secret. Safe inside a regex ``[...]`` class.
MASK_CHARS: Final[str] = "*•●·"

_LINE: Final = re.compile(r"[^\r\n]+")
#: A plain shell word: no quote, no backslash, no operator.
_PLAIN_WORD: Final = re.compile(r"[^\s'\"\\" + OPERATOR_CHARS + "]+")
_LONG_OPTION: Final = re.compile(r"--(?P<name>[A-Za-z][A-Za-z0-9_.-]*)(?P<eq>=?)")
_NAME_SPLIT: Final = re.compile(r"[^a-z0-9]+")
_CAMEL: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_ENV_NAME: Final = re.compile(
    r"(?<![A-Za-z0-9_])(?P<name>[A-Z][A-Z0-9_]*)_(?P<kind>PASS|PWD|PASSWORD|SECRET|TOKEN|KEY)="
)
#: A variable set for one command (``LANG=C mysql``).
_ASSIGNMENT: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")

_SECRET_LAST_WORDS: Final = frozenset(
    {"password", "passwd", "pass", "pwd", "passphrase", "token", "secret"}
)
#: An option that starts with one of these words takes no secret (``--ask-pass``).
_NOT_SECRET_FIRST_WORDS: Final = frozenset({"no", "ask", "skip"})
#: The word before ``token`` in the name of a paging token. Such a token
#: names the next page of a list, so it stays.
_PAGING_WORDS: Final = frozenset(
    {"next", "continuation", "page", "pagination", "starting", "start", "resume", "cursor"}
)
#: The word before ``_KEY`` in a name that holds no secret: a path, a
#: column, a cache entry or a public key id.
_PLAIN_KEY_WORDS: Final = frozenset(
    {
        "S3",
        "OBJECT",
        "PARTITION",
        "SORT",
        "PRIMARY",
        "FOREIGN",
        "UNIQUE",
        "ROW",
        "RANGE",
        "CACHE",
        "IDEMPOTENCY",
        "GPG",
        "PGP",
        "PUBLIC",
    }
)

#: The short options of a tool whose value is a password, and the mark
#: after which the password starts in the value (``""``: the whole value).
_TOOL_OPTIONS: Final[dict[str, dict[str, str]]] = {
    **{tool: {"-P": ""} for tool in ("sqlcmd", "bcp", "osql", "nsrsqlsv")},
    **{tool: {"-w": ""} for tool in ("ldapsearch", "ldapmodify")},
    "curl": {"-u": ":", "--user": ":"},
    "smbclient": {"-U": "%"},
    **{tool: {"-c": ""} for tool in SNMP_COMMUNITY_PROGRAMS},
}
#: The options of ``sshpass`` that take the next word, and the one of them
#: whose value is the password.
_SSHPASS: Final = "sshpass"
_SSHPASS_VALUE_OPTIONS: Final = frozenset({"-f", "-d", "-P", "-p"})

#: Commands that run the command after them, each with its options that
#: take the next word as their value (``sudo -u root mysql``). Shell words
#: that start a command (``then``, ``do``) are here too.
_WRAPPERS: Final[dict[str, frozenset[str]]] = {
    "sudo": frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T"}),
    "doas": frozenset({"-u", "-C"}),
    "env": frozenset({"-u", "-C", "-S"}),
    "nice": frozenset({"-n"}),
    "ionice": frozenset({"-c", "-n", "-p"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "time": frozenset({"-f", "-o"}),
    "xargs": frozenset({"-a", "-d", "-E", "-e", "-I", "-L", "-l", "-n", "-P", "-s"}),
    "timeout": frozenset({"-s", "-k"}),
    "chroot": frozenset(),
    "nohup": frozenset(),
    "exec": frozenset({"-a"}),
    "command": frozenset(),
    "setsid": frozenset(),
    "if": frozenset(),
    "then": frozenset(),
    "do": frozenset(),
    "else": frozenset(),
    "while": frozenset(),
    "until": frozenset(),
}
#: Wrappers that take fixed words before the command they run: the time of
#: ``timeout`` and the folder of ``chroot``.
_WRAPPER_WORDS: Final[dict[str, int]] = {"timeout": 1, "chroot": 1}
#: Container tools: the word after their ``exec`` or ``run`` is a container
#: or an image, not a program.
_CONTAINER_TOOLS: Final = frozenset({"docker", "podman", "nerdctl", "kubectl", "oc", "crictl"})
#: Tools that run no other program: a later word of their command is an
#: argument, unless it comes right after ``--``.
_RUNS_NO_PROGRAM: Final = frozenset({"curl", "smbclient"})
#: Commands whose plain words are files, folders or names, not a program
#: to run (``find mysql -print``).
_ARGUMENT_COMMANDS: Final = frozenset(
    {"find", "ls", "cat", "cd", "rm", "cp", "mv", "ln", "du", "df", "stat", "file"}
    | {"tail", "head", "less", "more", "grep", "egrep", "fgrep", "echo", "printf"}
    | {"chown", "chmod", "chgrp", "mkdir", "rmdir", "touch", "tar", "zip", "unzip"}
    | {"rsync", "scp", "ping", "which", "whereis", "type", "man", "kill", "pkill"}
    | {"pgrep", "killall", "pidof", "locate", "wc", "sort", "diff", "readlink"}
    | {"realpath", "basename", "dirname", "tree", "systemctl", "service"}
)


def _name_words(name: str) -> list[str]:
    return [word for word in _NAME_SPLIT.split(_CAMEL.sub("_", name).lower()) if word]


def _is_secret_option(name: str) -> bool:
    """True for a long option name whose value is a secret (``db-password``, ``api-key``)."""
    words = _name_words(name)
    if not words or words[0] in _NOT_SECRET_FIRST_WORDS:
        return False
    if len(words) > 1 and words[-1] == "token" and words[-2] in _PAGING_WORDS:
        return False
    return words[-1] in _SECRET_LAST_WORDS or words[-2:] == ["api", "key"]


def _is_secret_env_name(match: re.Match[str]) -> bool:
    last = match["name"].rsplit("_", 1)[-1]
    if match["kind"] == "KEY":
        return last not in _PLAIN_KEY_WORDS
    return not (match["kind"] == "TOKEN" and last.lower() in _PAGING_WORDS)


def _not_a_password(value: str) -> bool:
    """True for a value that an earlier step hid, or that a shell variable gives.

    A mark or only mask characters is a hidden value. A value that starts
    with ``$`` names where the password comes from (``$DB_PASS``,
    ``$(cat file)``), not the password itself.
    """
    if value.startswith("$") or "[REDACTED" in value or "***REDACTED***" in value:
        return True
    return all(char in MASK_CHARS for char in value)


def _program_name(word: str) -> str:
    """The program a plain word names (a path by its last part), or ``""``.

    An option (``-u...``), a URL (``https://h/login``), a word with a shell
    variable (``${BASE_URL}/ldapsearch``) and a host path (``//h/mysql``,
    ``example.test/mysql``) name no program.
    """
    if "=" in word or not _PLAIN_WORD.fullmatch(word) or word.startswith(("-", "//")):
        return ""
    if ":" in word or "$" in word:
        return ""
    head, slash, _rest = word.partition("/")
    if slash and "." in head and not head.startswith("."):
        return ""
    return word.rsplit("/", 1)[-1]


def _is_tool(name: str) -> bool:
    return name in _TOOL_OPTIONS or takes_password_after_p(name)


@dataclass
class _Command:
    """One command, read word by word. ``spans`` collects the password values."""

    spans: list[tuple[int, int]] = field(default_factory=list)
    #: The next word is the program, after the words of a wrapper.
    want: bool = True
    wrapper: str = ""
    skip_value: bool = False
    fixed_words: int = 0
    last_program: str = ""
    #: A program that takes a password after ``-p`` started in this command.
    glued_p: bool = False
    #: Every tool with its own options that started in this command, once each, in order.
    tools: list[str] = field(default_factory=list)
    #: A secret option waits for its value: the mark after which it starts.
    pending: str | None = None
    prev: str = ""
    prev2: str = ""

    def read(self, start: int, word: str) -> None:
        if self.pending is not None:
            mark, self.pending = self.pending, None
            if not word.startswith("-"):
                self._value(start, word, 0, mark)
                self._shift(word)
                return
        if not self._labelled(start, word):
            if self.want:
                if not self._wrapper_word(word):
                    self._tool_options(start, word)
                self._program_word(start, word)
            else:
                self._argument_word(start, word)
        self._shift(word)

    def _wrapper_word(self, word: str) -> bool:
        """True for an option of the waiting wrapper (any option of ``sshpass``), or its value."""
        if self.skip_value or self.wrapper == _SSHPASS:
            return self.skip_value or word.startswith("-")
        return word in _WRAPPERS.get(self.wrapper, frozenset())

    def _shift(self, word: str) -> None:
        self.prev2, self.prev = self.prev, word

    def _value(self, start: int, word: str, offset: int, mark: str = "") -> None:
        """Report the value that starts at *offset* in *word*: all of it, or what follows *mark*."""
        if not _PLAIN_WORD.fullmatch(word):
            return
        if mark:
            found = word.find(mark, offset)
            if found == -1:
                return
            offset = found + 1
        value = word[offset:]
        if value and not _not_a_password(value):
            self.spans.append((start + offset, start + len(word)))

    def _labelled(self, start: int, word: str) -> bool:
        """A long option or an environment-style name; True when *word* is one with a secret."""
        option = _LONG_OPTION.match(word)
        if option is not None and _is_secret_option(option["name"]):
            if option["eq"]:
                self._value(start, word, option.end())
            elif option.end() == len(word):
                self.pending = ""
            return True
        env = _ENV_NAME.search(word)
        if env is not None and _is_secret_env_name(env):
            self._value(start, word, env.end())
            return True
        return False

    def _program_word(self, start: int, word: str) -> None:
        """A word while the program of the command is still to come."""
        if self.skip_value:
            self.skip_value = False
            return
        if word.startswith("-"):
            self._wrapper_option(start, word)
            return
        if self.fixed_words:
            self.fixed_words -= 1
            return
        if _ASSIGNMENT.match(word):
            return
        self._start(_program_name(word))

    def _wrapper_option(self, start: int, word: str) -> None:
        if self.wrapper == _SSHPASS:
            if word == "-p":
                self.pending = ""
            elif word.startswith("-p"):
                self._value(start, word, 2)
            else:
                self.skip_value = word in _SSHPASS_VALUE_OPTIONS
            return
        self.skip_value = word in _WRAPPERS.get(self.wrapper, frozenset())

    def _start(self, name: str) -> None:
        """*name* runs here: a wrapper waits for its program, any other name is the program."""
        if name in _WRAPPERS or name == _SSHPASS:
            self.want, self.wrapper = True, name
            self.fixed_words = _WRAPPER_WORDS.get(name, 0)
            return
        self.want, self.wrapper = False, ""
        self.last_program = name
        if takes_password_after_p(name):
            self.glued_p = True
        if name in _TOOL_OPTIONS and name not in self.tools:
            self.tools.append(name)

    def _argument_word(self, start: int, word: str) -> None:
        name = _program_name(word)
        starts = _is_tool(name) or name in _WRAPPERS or name in _ARGUMENT_COMMANDS
        if (starts or name == _SSHPASS) and self._runs_here(name):
            self._start(name)
            return
        self._tool_options(start, word)

    def _tool_options(self, start: int, word: str) -> None:
        if self.glued_p and word.startswith("-p") and word != "-pthread":
            self._value(start, word, 2)
        for tool in self.tools:
            self._tool_option(tool, start, word)

    def _runs_here(self, name: str) -> bool:
        """True when the tool or wrapper *name* after the words read so far is a program."""
        if self.prev == "--":
            return True
        if self.last_program in _RUNS_NO_PROGRAM:
            return False
        if self.prev.startswith("-"):
            return False
        if self.prev in ("exec", "run") and _program_name(self.prev2) in _CONTAINER_TOOLS:
            return False
        if name in ("exec", "run") and _program_name(self.prev) in _CONTAINER_TOOLS:
            return False
        if _ASSIGNMENT.match(self.prev) and self.prev2.startswith("-"):
            return False
        return self.last_program not in _ARGUMENT_COMMANDS

    def _tool_option(self, tool: str, start: int, word: str) -> None:
        for option, mark in _TOOL_OPTIONS.get(tool, {}).items():
            if word == option:
                self.pending = mark
            elif option.startswith("--") and word.startswith(option + "="):
                self._value(start, word, len(option) + 1, mark)
            elif not option.startswith("--") and word.startswith(option):
                self._value(start, word, len(option), mark)
            else:
                continue
            return


class _CommandSecret:
    """Rule ``command_line_secret``: the password values on the command lines of a text."""

    def secret_spans(self, text: str) -> list[tuple[int, int]]:
        """Return ``(start, end)`` of each password value, left to right, never overlapping."""
        spans: list[tuple[int, int]] = []
        for line in _LINE.finditer(text):
            command = _Command()
            for token in SHELL_TOKEN.finditer(line.group()):
                word = token.group()
                if word.isspace():
                    continue
                if word[0] in OPERATOR_CHARS:
                    spans += command.spans
                    command = _Command()
                    continue
                command.read(line.start() + token.start(), word)
            spans += command.spans
        return _joined(spans)


def _joined(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """*spans* left to right, with the spans that overlap joined into one."""
    joined: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if joined and start < joined[-1][1]:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return joined


COMMAND_SECRET: Final = _CommandSecret()
