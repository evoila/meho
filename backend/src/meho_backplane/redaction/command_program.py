# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find the program of each command on a command line.

MEHO has one answer to "which word is the program of this command?".
:func:`read_programs` gives it for the words of a shell command string and
for a container's command list. The approval previews use it
(:mod:`.command_line` and the Kubernetes command line): a rule that holds
only for one program, such as the SNMP community after ``-c`` of a
Net-SNMP tool, asks it first.

The program is the first word of a command that is none of these:

* a variable assignment (``LC_ALL=C``);
* a redirect and its destination (``2>/dev/null``, ``> out``), in a shell
  string only;
* a shell keyword that comes before a command (``do``, ``then``, ``!``);
* a wrapper with its own options and their values: ``env`` and ``sudo``
  (and their assignments, ``sudo -u root LANG=C``), ``timeout`` (and its duration),
  ``nice`` (``-n 5``) and ``nohup``.

A new command starts:

* at the start of the text;
* after a shell operator (``;``, ``&&``, ``|``) and after a new line, in a
  shell string only;
* after ``--`` in a command of ``kubectl exec`` or ``docker exec``;
* after the container of ``docker exec`` (after its own options and their
  values), also without ``--``: a container named like a tool is still
  the container;
* after the host of ``ssh`` (after its own options and their values);
* inside the shell string after ``-c`` of ``sh`` or ``bash`` (also
  ``-ec``, ``-lc``). That word is a *script*: the caller reads it as a
  command line of its own, which starts with a program. The command of
  ``ssh`` is a script too when it is one word with spaces in it
  (``ssh host 'snmpwalk -c VALUE h'``).
* inside such a script read as one argument (*operators* of
  :func:`read_programs`), after a word of shell operators (``;``, ``&&``,
  ``|``) or a word that ends with one (``/tmp;``), after a new line
  that does not follow a ``\\``, and in the middle of a word after its
  last shell operator (``id;snmpwalk``, ``id&&snmpwalk``). The ``&`` of a
  redirect (``2>&1``, ``&>``) and the ``|`` of ``>|`` are no operators.

This module imports nothing of the redaction package except the shell
word reader, so any rule can use it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from meho_backplane.redaction.shell_words import OPERATOR_CHARS, SHELL_SPACE, unquote

__all__ = [
    "SNMP_COMMUNITY_PROGRAMS",
    "CommandPrograms",
    "program_name",
    "read_programs",
    "read_snmp_words",
    "takes_community_after_c",
]

#: The Net-SNMP commands that take the SNMP community string after ``-c``
#: (``snmpwalk -v2c -c VALUE host``), also glued to it (``-cVALUE``). The
#: agent ``snmpd`` and ``snmptrapd`` are not here: their ``-c`` names a
#: configuration file.
SNMP_COMMUNITY_PROGRAMS: Final[frozenset[str]] = frozenset(
    {
        "snmpbulkget",
        "snmpbulkwalk",
        "snmpdelta",
        "snmpdf",
        "snmpget",
        "snmpgetnext",
        "snmpinform",
        "snmpnetstat",
        "snmpset",
        "snmpstatus",
        "snmptable",
        "snmptest",
        "snmptrap",
        "snmpusm",
        "snmpwalk",
    }
)


@dataclass(frozen=True)
class _Options:
    """The options of a wrapper or of ``ssh`` that take the next word as their value."""

    short: str = ""
    long: frozenset[str] = frozenset()


#: The wrappers that run the next program, with the options that take a
#: value (from ``env --help``, ``timeout --help``, ``nice --help``,
#: ``nohup --help`` and ``man sudo``).
_WRAPPERS: Final[dict[str, _Options]] = {
    "env": _Options("uCS", frozenset({"--unset", "--chdir", "--split-string"})),
    "sudo": _Options(
        "CDghpRrtTUu",
        frozenset(
            {
                "--close-from",
                "--chdir",
                "--group",
                "--host",
                "--prompt",
                "--chroot",
                "--role",
                "--type",
                "--other-user",
                "--command-timeout",
                "--user",
            }
        ),
    ),
    "timeout": _Options("ks", frozenset({"--kill-after", "--signal"})),
    "nice": _Options("n", frozenset({"--adjustment"})),
    "nohup": _Options(),
}
#: The wrappers whose first plain word is not the program: the duration of
#: ``timeout``.
_WRAPPERS_WITH_AN_ARGUMENT: Final[frozenset[str]] = frozenset({"timeout"})

#: The options of ``ssh`` that take a value (``ssh`` usage text, OpenSSH 9.6).
_SSH_OPTIONS: Final[_Options] = _Options("BbcDEeFIiJLlmOoPpQRSWw")

#: The programs whose ``exec`` runs a command after ``--``.
_EXEC_TOOLS: Final[frozenset[str]] = frozenset({"kubectl", "docker"})

#: The options of ``docker exec`` that take a value (``docker exec --help``,
#: Docker CLI reference of ``docker container exec``).
_DOCKER_EXEC_OPTIONS: Final[_Options] = _Options(
    "euw", frozenset({"--detach-keys", "--env", "--env-file", "--user", "--workdir"})
)

#: The shell operators that end a command (redirects do not).
_COMMAND_END = re.compile(r"(?:;|&&?|\|\|?)$")

#: A shell operator inside a word of a script read as one argument. The
#: ``&`` of ``2>&1`` and ``&>`` and the ``|`` of ``>|`` belong to a redirect.
_OPERATOR_IN_WORD = re.compile(r";|&&|(?<!>)\|\|?|(?<![<>])&(?![<>])")

#: The shells whose ``-c`` takes a shell string.
_SHELLS: Final[frozenset[str]] = frozenset({"sh", "bash"})

#: The ``-c`` of a shell, alone or in a short option group (``-ec``, ``-lc``).
_SHELL_SCRIPT_OPTION = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")

#: Shell keywords that come before a command: the next word is its program.
_KEYWORDS: Final[frozenset[str]] = frozenset(
    {"!", "{", "if", "then", "else", "elif", "while", "until", "do", "time"}
)

#: A variable assignment at the start of a command: ``NAME=value``.
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: A redirect operator: ``>``, ``>>``, ``<``, ``<<``, ``&>``, ``>&``, ``>|``.
_REDIRECT = re.compile(r"^&?[<>]+[&|]?$")

#: Space between shell words, with line continuations (``\\`` and a new line).
_SPACE = re.compile(SHELL_SPACE)

#: The characters a program name loses: quotes and backslash escapes.
_QUOTING = re.compile(r"""['"\\]""")


def program_name(word: str) -> str:
    """The program a word names: without quotes, and a path by its last part."""
    return _QUOTING.sub("", word).rsplit("/", 1)[-1]


def takes_community_after_c(word: str) -> bool:
    """Whether the program *word* takes the SNMP community after ``-c``."""
    return program_name(word) in SNMP_COMMUNITY_PROGRAMS


@dataclass(frozen=True)
class CommandPrograms:
    """What :func:`read_programs` found in a list of words.

    ``program_of`` holds, for each word, the index of the program of its
    command, or ``None`` before the program and for a word that is no
    shell word (space or an operator). ``scripts`` holds the indexes of the
    words that are a command line of their own.
    """

    program_of: tuple[int | None, ...]
    scripts: frozenset[int]

    @property
    def programs(self) -> list[int]:
        """The indexes of the program words, in order."""
        return [i for i, owner in enumerate(self.program_of) if owner == i]


@dataclass
class _Command:
    """The reader's state inside one command."""

    #: The index of the program, once it is found.
    program: int | None = None
    #: The words of this command are arguments only: no program comes.
    no_program: bool = False
    #: The wrapper whose options are read now.
    wrapper: str = ""
    #: The next word is the value of an option, or a redirect destination.
    skip_next: bool = False
    #: The next plain word is the argument of the wrapper (``timeout 5``).
    wrapper_argument: bool = False
    #: The program is ``ssh`` and its host is still to come.
    ssh_host_next: bool = False
    #: The next word follows the host of ``ssh``.
    after_ssh: bool = False
    #: The word ``exec`` came after the program ``kubectl`` or ``docker``.
    exec_seen: bool = False
    #: Where ``docker exec`` is: ``"options"``, ``"container"`` (after its
    #: ``--``) or ``"program"`` (after the container).
    docker_exec: str = ""
    #: The next word is the shell string of ``sh -c``.
    script_next: bool = False


def _option_takes_value(word: str, options: _Options) -> bool:
    """Whether the option *word* takes the next word as its value."""
    if word.startswith("--"):
        return "=" not in word and word in options.long
    for position, letter in enumerate(word[1:], start=1):
        if letter in options.short:
            return position == len(word) - 1
    return False


def _is_option(word: str) -> bool:
    return word.startswith("-") and len(word) > 1 and word != "--"


def _after_last_operator(word: str) -> str | None:
    """The part of *word* after its last shell operator; ``None`` without one."""
    end = None
    for found in _OPERATOR_IN_WORD.finditer(word):
        end = found.end()
    return None if end is None else word[end:]


def _program_word(word: str, operators: bool) -> str:
    """The word that names a program: with *operators*, the part after the last operator."""
    tail = _after_last_operator(word) if operators else None
    return word if tail is None else tail


class _Reader:
    """Reads the words one by one and marks the program of each command."""

    def __init__(
        self,
        words: Sequence[str],
        *,
        shell: bool,
        at_start: bool,
        sure_only: bool,
        operators: bool = False,
    ) -> None:
        self.words = words
        self.shell = shell
        self.operators = operators
        self.sure_only = sure_only
        self.command = _Command(no_program=not at_start)
        self.program_of: list[int | None] = []
        self.scripts: set[int] = set()

    def read(self, index: int, word: str) -> None:
        """Read the word at *index*, after its line continuations are removed."""
        if self.shell and word[0] in OPERATOR_CHARS:
            if _REDIRECT.fullmatch(word):
                self.command.skip_next = True
            else:
                self.command = _Command()
            self.program_of.append(None)
            return
        if self.shell and _SPACE.fullmatch(word):
            if "\n" in word.replace("\\\n", ""):
                self.command = _Command()
            self.program_of.append(None)
            return
        if self.operators and not self.shell and _COMMAND_END.search(word):
            self.program_of.append(self.command.program)
            self.command = _Command()
            return
        tail = _after_last_operator(word) if self.operators and not self.shell else None
        if tail is not None:
            # The word ends the command before it and starts the next one.
            self.program_of.append(self.command.program)
            self.command = _Command()
            self._before_program(index, tail)
            return
        if self.command.program is None and not self.command.no_program:
            self._before_program(index, word)
        elif self.command.program is not None:
            self._after_program(index, word)
        self.program_of.append(self.command.program)

    def _skips(self, index: int, word: str) -> bool:
        """True for a word before the program that is no program: see the module docstring."""
        command = self.command
        if command.skip_next:
            command.skip_next = False
            return True
        next_word = self.words[index + 1] if index + 1 < len(self.words) else ""
        if self.shell and word.isdigit() and _REDIRECT.fullmatch(next_word):
            return True
        if command.wrapper:
            return self._wrapper_word(word)
        return _ASSIGNMENT.match(word) is not None or word in _KEYWORDS

    def _before_program(self, index: int, word: str) -> None:
        command = self.command
        if self._skips(index, word):
            return
        name = program_name(word)
        if name in _WRAPPERS:
            command.wrapper = name
            command.wrapper_argument = name in _WRAPPERS_WITH_AN_ARGUMENT
            return
        if command.after_ssh and any(char.isspace() for char in _QUOTING.sub("", word)):
            self.scripts.add(index)
            command.no_program = True
            return
        command.program = index
        command.ssh_host_next = name == "ssh"

    def _wrapper_word(self, word: str) -> bool:
        """Read a word of a wrapper; ``True`` when it is not the program.

        The word is read as the shell passes it (:func:`~.shell_words.unquote`).
        With *sure_only*, a word that ``unquote`` is not sure of is read as it is
        written: ``-u"$user"`` is an option with its value.
        """
        text, sure = unquote(word)
        command, word = self.command, text if sure or not self.sure_only else word
        if word == "--":
            return True
        if _is_option(word):
            command.skip_next = _option_takes_value(word, _WRAPPERS[command.wrapper])
            return True
        if command.wrapper in ("env", "sudo") and _ASSIGNMENT.match(word):
            return True
        if command.wrapper_argument:
            command.wrapper_argument = False
            return True
        command.wrapper = ""
        return False

    def _after_program(self, index: int, word: str) -> None:
        command = self.command
        if command.script_next:
            command.script_next = False
            self.scripts.add(index)
            return
        if command.skip_next:
            command.skip_next = False
            return
        name = program_name(self.words[command.program or 0])
        if command.docker_exec:
            self._docker_exec_word(index, word)
        elif command.ssh_host_next:
            if _is_option(word):
                command.skip_next = _option_takes_value(word, _SSH_OPTIONS)
            elif word != "--":
                self.command = _Command(after_ssh=True)
        elif name in _SHELLS and _SHELL_SCRIPT_OPTION.match(word):
            command.script_next = True
        elif name in _EXEC_TOOLS and word == "exec" and not command.exec_seen:
            command.exec_seen = True
            command.docker_exec = "options" if name == "docker" else ""
        elif command.exec_seen and word == "--":
            self.command = _Command()

    def _docker_exec_word(self, index: int, word: str) -> None:
        """A word after ``docker exec``: an option, the container, ``--`` or the program."""
        command = self.command
        if command.docker_exec == "options":
            if word == "--":
                command.docker_exec = "container"
            elif _is_option(word):
                command.skip_next = _option_takes_value(word, _DOCKER_EXEC_OPTIONS)
            else:
                command.docker_exec = "program"
        elif command.docker_exec == "container":
            command.docker_exec = "program"
        else:
            self.command = _Command()
            if word != "--":
                self._before_program(index, word)


def read_programs(
    words: Sequence[str],
    *,
    shell: bool,
    at_start: bool = True,
    sure_only: bool = True,
    operators: bool = False,
) -> CommandPrograms:
    """The program of each command in *words*, by the rules of the module docstring.

    With *shell* the words are the tokens of a shell command string
    (:data:`~.shell_words.SHELL_TOKEN`: space, operators and words), else
    the items of a command list or the words of one argument, where quotes
    and operators are plain text. *at_start* says that the first word is
    in program position: true for a whole command line and for a script,
    false for one argument of a program. *sure_only*: see ``_Reader._wrapper_word``.
    *operators* says that *words* (without *shell*) are the words of a script
    read as one argument: a shell operator at the end of a word still ends
    the command, for finding the program only.
    """
    reader = _Reader(
        words, shell=shell, at_start=at_start, sure_only=sure_only, operators=operators
    )
    for index, word in enumerate(words):
        if not word or (not shell and word.isspace()):
            if operators and "\n" in word and not (index and words[index - 1].endswith("\\")):
                reader.command = _Command()
            reader.program_of.append(reader.command.program)
            continue
        if shell and word[0] not in OPERATOR_CHARS and not _SPACE.fullmatch(word):
            word = word.replace("\\\n", "")
        reader.read(index, word)
    return CommandPrograms(tuple(reader.program_of), frozenset(reader.scripts))


def read_snmp_words(
    words: Sequence[str], *, shell: bool, at_start: bool = True, operators: bool = False
) -> tuple[frozenset[int], frozenset[int]]:
    """The words of a command whose program is a Net-SNMP tool, and the scripts.

    The words are read twice (:func:`read_programs` with and without
    *sure_only*); a word counts when either reading says so. *operators*:
    see :func:`read_programs`.
    """
    snmp: set[int] = set()
    scripts: set[int] = set()
    for sure_only in (True, False):
        found = read_programs(
            words, shell=shell, at_start=at_start, sure_only=sure_only, operators=operators
        )
        # A word that ends one command and starts the next (``id;snmpwalk``)
        # belongs to the command before it, so a program is read from every
        # word that a later word points to.
        programs = {
            i
            for i in set(found.program_of)
            if i is not None and takes_community_after_c(_program_word(words[i], operators))
        }
        snmp.update(i for i, program in enumerate(found.program_of) if program in programs)
        scripts.update(found.scripts)
    return frozenset(snmp), frozenset(scripts)
