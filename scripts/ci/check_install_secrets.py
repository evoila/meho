#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Fail when an install command holds a secret as an argument.

The install guide (``docs-site/install/``) and the install notes
(``deploy/charts/meho/templates/NOTES.txt``) show commands that people copy.
A secret (a password, a token, a key) that is an argument of a program is
in the process list and in the shell history. So a secret must come from a
file or from standard input::

    printf '%s' "$PW" | kubectl create secret generic <name> --from-file=<key>=/dev/stdin

``read`` and ``printf`` are built into bash and zsh. They start no program,
so the value is in no process list.

The check reads the fenced blocks of the pages (bash, sh, zsh, shell, console,
sql and no language; see ``_markdown_blocks.py``). A block with no closing
fence is read to the end of the page.

In ``NOTES.txt`` it reads only the command lines. A command starts at a line
whose first word is a program of ``NOTES_PROGRAMS`` or a ``NAME=value``
assignment. A label before it is skipped (``macOS:  kubectl ...``). The
lines right after it that are indented at least as deep belong to the same
command block, up to a blank line. Prose lines are not read, so a sentence
that warns about ``--token=`` passes. ``{{ ... }}`` template text, in the
notes and in a page, counts as one plain word.

The check joins lines that end in a backslash, then fails on:

* ``--from-literal=<key>=`` or ``--from-literal <key>=`` when the key name
  holds ``password``, ``passwd``, ``secret``, ``token``, ``key`` or
  ``credential``, also when the whole argument is quoted
  (``--from-literal="password=..."``);
* ``--password``, ``--docker-password``, ``--token`` or ``--client-secret``
  with a value, after ``=`` or after a space;
* ``-H`` or ``--header`` with ``Authorization:`` in its value, or with a
  header name that holds a secret word (``X-Vault-Token:``, ``X-Api-Key:``),
  also when the value is attached to ``-H`` (``-H"Authorization: ..."``),
  and ``Bearer $`` or ``Bearer <`` anywhere;
* ``PASSWORD '`` in a SQL block;
* a shell variable with a secret name that is expanded as an argument of a
  program: ``$NAME``, ``${NAME}``, and ``${NAME`` with an operator after the
  name (``${NAME:?}``, ``${NAME:-<word>}``, ``${NAME%<word>}``). The name holds ``PASSWORD``,
  ``PASSWD``, ``SECRET``, ``TOKEN`` or ``CREDENTIAL`` (any case), or has
  ``KEY`` or ``PW`` as a whole part between underscores (``API_KEY``,
  ``TEMP_PW``, ``KEY``; not ``PWD``, not ``KEYCLOAK_URL``). Only the
  built-ins ``printf``, ``[`` and ``test`` may get such a variable. This
  covers ``echo "$PW" | ...`` (zsh's ``echo`` changes a backslash in the
  value) and ``... <<< "$PW"`` (a here-string adds a newline to the value);
* a secret field with a value. A secret field name holds ``password``,
  ``passwd``, ``secret``, ``token`` or ``credential``, or ends in ``key``.
  This is the last dotted part of a ``--set`` or ``--set-string`` key
  (``auth.clientSecret=...``; ``ingress.exposeAdmin=true`` passes), a field
  of ``curl -d`` or ``curl --data...`` (``password=...`` or
  ``{"password": ...}``), and a ``<name>=<value>`` argument of ``vault`` or
  ``bao`` (also ``jwt``) whose value is not ``-`` or ``@<file>``;
* ``curl -u <user>:<value>``;
* ``-p <value>`` after a ``login`` command (``docker login``, ``oc login``;
  ``mkdir -p`` passes);
* ``vault login <value>`` (``vault login -`` passes);
* an address with a password (``://<user>:<value>@``) in a command, except
  in the format text of ``printf``;
* a variable with a secret name set right before a command
  (``VAULT_TOKEN=<value> vault ...``).

In a block in which a ``read`` asks the person for a value, the check also
fails on:

* a ``read`` outside one ``{ ... }`` group, or a line after the ``}`` of that
  group. When a block is pasted, a ``read`` outside a group takes the next
  pasted line as the value. A ``read`` with a ``<`` input, or in a
  ``while ... done < <file>`` loop, does not ask the person;
* a ``#`` comment, when the ``read`` asks for a secret (``-s`` or a secret
  name). zsh does not read ``#`` as a comment when you paste a block.

Run ``python3 scripts/ci/check_install_secrets.py``. Exit code 1 lists each
line that breaks the rule.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterator
from pathlib import Path

# The shared Markdown block reader lives next to this script.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _markdown_blocks import fenced_blocks

REPO_ROOT = Path(__file__).resolve().parents[2]
PAGES_DIR = "docs-site/install"
NOTES_FILE = "deploy/charts/meho/templates/NOTES.txt"

_COMMAND_LANGUAGES = {"", "bash", "sh", "zsh", "shell", "console", "sql"}
_SECRET_KEY = re.compile(r"password|passwd|secret|token|key|credential", re.IGNORECASE)
_SECRET_FIELD = re.compile(r"password|passwd|secret|token|credential", re.IGNORECASE)

_FROM_LITERAL = re.compile(r"""--from-literal(?:=|\s+)['"]?([^=\s'"]+)=""")
_ADDRESS_WITH_PASSWORD = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_SECRET_FLAG = re.compile(
    r"(?<![\w-])--(?:docker-password|password|token|client-secret)(?:=|\s+(?=[^\s-]))"
)
_HEADER = re.compile(r"""(?<![\w-])(?:-H|--header)(?:\s+|=)?("[^"]*"|'[^']*'|\S+)""")
_BEARER = re.compile(r"Bearer\s+[$<]")
_SQL_PASSWORD = re.compile(r"\bPASSWORD\s+'", re.IGNORECASE)

_SECRET_NAME = re.compile(r"PASSWORD|PASSWD|SECRET|TOKEN|CREDENTIAL", re.IGNORECASE)
_SECRET_NAME_PARTS = {"KEY", "PW"}
# ``${NAME}``, ``${NAME<operator>...}`` (group 2 is ``}`` or empty) or ``$NAME``.
_VARIABLE = re.compile(
    r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(\}|(?=[-:=?+#%/^,@\[]))|([A-Za-z_][A-Za-z0-9_]*))"
)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_INPUT = re.compile(r"\d*<")
# Words that start a shell construct; the program of the command comes after them.
_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "time"}
# Built-ins that start no program, so their arguments are in no process list.
_BUILTINS_FOR_SECRETS = {"printf", "[", "test"}
_CURL_DATA = {"-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode"}

# The first words of a command line in the install notes.
NOTES_PROGRAMS = {
    "[", "base64", "bao", "cat", "crane", "curl", "docker", "echo", "export", "helm", "if",
    "jq", "kcadm.sh", "kubectl", "meho", "mysql", "oc", "openssl", "podman", "printf", "psql",
    "python", "python3", "read", "unset", "umask", "vault", "wget", "{",
}  # fmt: skip
_LABEL = re.compile(r"[A-Za-z][\w ()/.-]*:\s+")
_TEMPLATE = re.compile(r"\{\{.*?\}\}")


def _literal_reasons(line: str) -> list[str]:
    return [
        f"--from-literal holds a secret key '{key}': use --from-file=<key>=/dev/stdin"
        for key in _FROM_LITERAL.findall(line)
        if _SECRET_KEY.search(key)
    ]


def _header_reasons(line: str) -> list[str]:
    reasons: list[str] = []
    for match in _HEADER.finditer(line):
        value = match.group(1).strip("'\"")
        name = value.split(":", 1)[0] if ":" in value else ""
        if re.search("authorization", name, re.IGNORECASE) or is_secret_field(name):
            reasons.append(
                f"the header '{name}:' holds a secret as an argument: give it to curl with -H @-"
            )
    return reasons


def is_secret_name(name: str) -> bool:
    """Say whether a shell variable name names a secret."""
    if _SECRET_NAME.search(name):
        return True
    return any(part.upper() in _SECRET_NAME_PARTS for part in name.split("_"))


def is_secret_field(name: str) -> bool:
    """Say whether a field name (a key, a form field, a header) names a secret."""
    return bool(_SECRET_FIELD.search(name)) or name.lower().endswith("key")


class _Word:
    """One word of a simple command: its text and the variables it expands."""

    def __init__(self) -> None:
        self.text = ""
        self.variables: list[str] = []


# Items of a split line besides the commands: the ``{`` and the ``}`` of a group.
_OPEN = "{"
_CLOSE = "}"


class _Splitter:
    """Split a command line into simple commands, quote-aware.

    A ``$(...)`` starts its own command. Text in single quotes expands
    nothing. A ``#`` that starts a word starts a comment. The ``}`` that
    closes a ``${NAME<operator>...}`` is part of the word. A ``{`` or a ``}``
    at the start of a command opens or closes a group.
    """

    _SEPARATORS = "|;&(){}`"

    def __init__(self, line: str) -> None:
        self.line = line
        self.pos = 0
        self.done: list[list[_Word]] = []
        self.items: list[list[_Word] | str] = []
        self.stack: list[tuple[list[_Word], _Word, str]] = []
        self.command: list[_Word] = []
        self.word: _Word | None = None
        self.quote = ""
        self.braces = 0
        self.comment = False

    def _current(self) -> _Word:
        if self.word is None:
            self.word = _Word()
        return self.word

    def _end_word(self) -> None:
        if self.word is not None:
            self.command.append(self.word)
            self.word = None

    def _end_command(self) -> None:
        self._end_word()
        if self.command:
            self.done.append(self.command)
            self.items.append(self.command)
        self.command = []

    def _open_substitution(self) -> None:
        self.stack.append((self.command, self._current(), self.quote))
        self.command, self.word, self.quote = [], None, ""
        self.pos += 2

    def _separator(self, char: str) -> None:
        at_start = self.word is None and not self.command
        self._end_command()
        if char == ")" and self.stack:
            self.command, self.word, self.quote = self.stack.pop()
        elif char in "{}" and at_start:
            self.items.append(char)
        self.pos += 1

    def _variable(self) -> bool:
        match = _VARIABLE.match(self.line, self.pos)
        if not match:
            return False
        word = self._current()
        word.variables.append(match.group(1) or match.group(3))
        word.text += match.group(0)
        if match.group(1) and not match.group(2):
            self.braces += 1
        self.pos = match.end()
        return True

    def _add(self, text: str) -> None:
        self._current().text += text
        self.pos += len(text)

    def _step(self) -> bool:
        """Read one item at ``pos``. Return False at a comment."""
        line, char = self.line, self.line[self.pos]
        if self.quote == "'":
            if char == "'":
                self.quote = ""
                self.pos += 1
            else:
                self._add(char)
        elif char == "\\":
            self._add(line[self.pos : self.pos + 2])
        elif char == "}" and self.braces:
            self.braces -= 1
            self._add(char)
        elif line.startswith("$(", self.pos) and not line.startswith("$((", self.pos):
            self._open_substitution()
        elif char == "$" and self._variable():
            pass
        elif char in "\"'" and self.quote in ("", char):
            self.quote = "" if self.quote else char
            self._current()
            self.pos += 1
        else:
            return self._plain(char)
        return True

    def _plain(self, char: str) -> bool:
        """Read one character outside a quote start, a ``$`` and a backslash."""
        if self.quote == '"':
            self._add(char)
        elif char == "#" and self.word is None:
            self.comment = True
            return False
        elif char in self._SEPARATORS:
            self._separator(char)
        elif char.isspace():
            self._end_word()
            self.pos += 1
        else:
            self._add(char)
        return True

    def split(self) -> list[list[_Word]]:
        while self.pos < len(self.line) and self._step():
            pass
        self._end_command()
        while self.stack:
            outer, _, _ = self.stack.pop()
            if outer:
                self.done.append(outer)
                self.items.append(outer)
        return self.done


def _commands(line: str) -> list[list[_Word]]:
    """Split a command line into simple commands (see ``_Splitter``)."""
    return _Splitter(line).split()


def _program_index(command: list[_Word]) -> int | None:
    """Return the index of the program word, or None for a bare assignment."""
    for index, word in enumerate(command):
        if word.text in _KEYWORDS or _ASSIGNMENT.match(word.text):
            continue
        return index
    return None


def _program(command: list[_Word]) -> str | None:
    """Return the program name of a simple command, or None for a bare assignment."""
    index = _program_index(command)
    return None if index is None else command[index].text


def _variable_reasons(command: list[_Word], program: str) -> list[str]:
    reasons: list[str] = []
    previous = ""
    for word in command:
        names = [name for name in word.variables if is_secret_name(name)]
        if word.text == program and not word.variables:
            names = []
        for name in names:
            if previous == "<<<":
                why = "a here-string adds a newline to the value: give it with printf '%s' |"
            elif program == "echo":
                why = "zsh's echo changes a backslash in the value: give it with printf '%s' |"
            else:
                why = f"it is an argument of '{program}': give it on standard input with printf"
            reasons.append(f"the secret variable '{name}' is used wrongly: {why}")
        previous = word.text
    return reasons


def _prefix_reasons(words: list[str]) -> list[str]:
    reasons: list[str] = []
    for text in words:
        name, _, value = text.partition("=")
        if value and _ASSIGNMENT.match(text) and is_secret_name(name):
            reasons.append(
                f"the secret variable '{name}' is set right before a command: "
                "read it from a file or standard input"
            )
    return reasons


def _flag_value(args: list[str], index: int, flags: set[str]) -> str | None:
    """Return the value of a flag at ``index``: ``--flag v``, ``--flag=v`` or ``-fv``."""
    arg = args[index]
    following = args[index + 1] if index + 1 < len(args) else None
    for flag in flags:
        if arg == flag:
            return following
        if flag.startswith("--") and arg.startswith(flag + "="):
            return arg[len(flag) + 1 :]
        if len(flag) == 2 and arg.startswith(flag) and not arg.startswith("--"):
            return arg[2:]
    return None


def _set_reasons(args: list[str]) -> list[str]:
    reasons: list[str] = []
    for index in range(len(args)):
        value = _flag_value(args, index, {"--set", "--set-string"})
        for pair in (value or "").split(","):
            key, equals, _ = pair.partition("=")
            if equals and is_secret_field(key.rsplit(".", 1)[-1]):
                reasons.append(
                    f"--set holds a secret key '{key}': put it in a values file or a Secret"
                )
    return reasons


def _data_names(data: str) -> list[str]:
    return re.findall(r"(?:^|&)([^=&]+)=", data) + re.findall(r'"([^"]+)"\s*:', data)


def _curl_reasons(args: list[str]) -> list[str]:
    reasons: list[str] = []
    for index in range(len(args)):
        user = _flag_value(args, index, {"-u", "--user"})
        if user and user.partition(":")[2]:
            reasons.append("curl -u holds a password: give it in a file with --netrc-file")
        data = _flag_value(args, index, _CURL_DATA)
        if data and not data.startswith("@") and any(map(is_secret_field, _data_names(data))):
            reasons.append("curl data holds a secret field: give it with -d @- on standard input")
    return reasons


def _login_reasons(texts: list[str]) -> list[str]:
    if "login" not in texts:
        return []
    args = texts[texts.index("login") + 1 :]
    if any(_flag_value(args, index, {"-p"}) for index in range(len(args))):
        return ["a login command holds a password after -p: use --password-stdin"]
    return []


def _vault_reasons(texts: list[str]) -> list[str]:
    starts = [i for i, text in enumerate(texts) if text.rsplit("/", 1)[-1] in ("vault", "bao")]
    if not starts:
        return []
    args = texts[starts[-1] + 1 :]
    reasons: list[str] = []
    positional = [arg for arg in args if not arg.startswith("-") and "=" not in arg]
    if positional[:1] == ["login"] and any(arg != "-" for arg in positional[1:]):
        reasons.append("vault login holds a token: use 'vault login -' on standard input")
    for arg in args:
        name, equals, value = arg.partition("=")
        if arg.startswith("-") or not equals:
            continue
        if (name == "jwt" or is_secret_field(name)) and value != "-" and not value.startswith("@"):
            reasons.append(f"vault argument '{name}=' holds a value: use '{name}=-'")
    return reasons


def _address_reasons(program: str, args: list[str]) -> list[str]:
    format_index = None
    if program == "printf":
        format_index = 2 if args[:1] == ["-v"] else 0
    return [
        "an address with a password is an argument: build it with printf and use standard input"
        for index, arg in enumerate(args)
        if index != format_index and _ADDRESS_WITH_PASSWORD.search(arg)
    ]


def _command_reasons(command: list[_Word]) -> list[str]:
    """Return the reasons why one simple command breaks the rule."""
    index = _program_index(command)
    if index is None:
        return []
    texts = [word.text for word in command]
    program, args = texts[index], texts[index + 1 :]
    reasons = _prefix_reasons(texts[:index])
    if program not in _BUILTINS_FOR_SECRETS:
        reasons += _variable_reasons(command, program)
    if program.rsplit("/", 1)[-1] == "curl" or "curl" in args:
        reasons += _curl_reasons(args)
    return (
        reasons
        + _set_reasons(args)
        + _login_reasons(texts)
        + _vault_reasons(texts)
        + _address_reasons(program, args)
    )


def check_line(line: str, *, sql: bool = False) -> list[str]:
    """Return the reasons why one (joined) command line breaks the rule."""
    reasons = _literal_reasons(line) + _header_reasons(line)
    for command in _commands(line):
        reasons += _command_reasons(command)
    if _SECRET_FLAG.search(line):
        reasons.append("a secret is the value of a flag: read it from a file or standard input")
    if _BEARER.search(line):
        reasons.append("a bearer token is on the command line: give the header to curl with -H @-")
    if sql and _SQL_PASSWORD.search(line):
        reasons.append("a password is in SQL text: set it with \\password in psql")
    return reasons


def _is_secret_read(texts: list[str]) -> bool:
    options = "".join(text[1:] for text in texts[1:] if text.startswith("-"))
    names = [text for text in texts[1:] if not text.startswith("-")]
    return "s" in options or any(map(is_secret_name, names))


class _ReadState:
    """Track where the ``read`` commands of a block stand (see ``_read_reasons``)."""

    def __init__(self) -> None:
        self.depth = 0
        self.group_has_read = False
        self.closed_at = 0
        self.reads: list[tuple[int, int]] = []
        self.loops: list[list[tuple[int, int]]] = []
        self.after: list[int] = []
        self.secret = False

    def _add_reads(self, reads: list[tuple[int, int]]) -> None:
        if self.loops:
            self.loops[-1].extend(reads)
            return
        self.reads.extend(reads)
        if any(depth for _, depth in reads):
            self.group_has_read = True

    def item(self, number: int, item: list[_Word] | str) -> None:
        if self.closed_at and self.depth == 0:
            self.after.append(number)
        if item == _OPEN:
            self.depth += 1
        elif item == _CLOSE:
            self.depth = max(self.depth - 1, 0)
            if self.depth == 0 and self.group_has_read and not self.closed_at:
                self.closed_at = number
        elif not isinstance(item, str):
            self._command(number, item)

    def _command(self, number: int, command: list[_Word]) -> None:
        texts = [word.text for word in command]
        if texts[0] in ("while", "until"):
            self.loops.append([])
        if _program(command) == "read":
            self.secret = self.secret or _is_secret_read(texts)
            if not any(_INPUT.match(text) for text in texts):
                self._add_reads([(number, self.depth)])
        if texts[0] == "done" and self.loops:
            inner = self.loops.pop()
            if not any(_INPUT.match(text) for text in texts[1:]):
                self._add_reads(inner)

    def finish(self) -> None:
        while self.loops:
            self._add_reads(self.loops.pop())


def _read_reasons(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Check where the ``read`` commands of one block stand, and its comments."""
    state = _ReadState()
    comments: list[int] = []
    for number, line in lines:
        splitter = _Splitter(line)
        splitter.split()
        if splitter.comment:
            comments.append(number)
        for item in splitter.items:
            state.item(number, item)
    state.finish()
    found: list[tuple[int, str]] = []
    if state.reads:
        found += [
            (number, "a read that asks for a value stands outside a { ... } group")
            for number, depth in state.reads
            if depth == 0
        ]
        found += [
            (number, "a line follows the } of the group with read: put it inside the group")
            for number in dict.fromkeys(state.after)
        ]
    if state.secret:
        found += [
            (number, "a # comment in a block that reads a secret: zsh does not skip it")
            for number in comments
        ]
    return found


def _join_continuations(lines: list[tuple[int, str]]) -> Iterator[tuple[int, str]]:
    """Join lines that end in a backslash. Yield (first line number, joined line)."""
    start = 0
    parts: list[str] = []
    for number, text in lines:
        if not parts:
            start = number
        stripped = text.rstrip()
        if stripped.endswith("\\"):
            parts.append(stripped[:-1])
            continue
        parts.append(text)
        yield start, " ".join(part.strip() for part in parts)
        parts = []
    if parts:
        yield start, " ".join(part.strip() for part in parts)


def check_block(lines: list[tuple[int, str]], *, sql: bool = False) -> list[tuple[int, str]]:
    """Check one block of command lines: each line, then the block as a whole."""
    lines = [(number, _TEMPLATE.sub("TEMPLATE", line)) for number, line in lines]
    joined = list(_join_continuations(lines))
    found = [(number, why) for number, line in joined for why in check_line(line, sql=sql)]
    found += _read_reasons(joined)
    return sorted(found, key=lambda item: item[0])


def check_page(text: str) -> list[tuple[int, str]]:
    """Check the fenced command blocks of one Markdown page."""
    found: list[tuple[int, str]] = []
    for block in fenced_blocks(text):
        if block.language in _COMMAND_LANGUAGES:
            found.extend(check_block(block.lines, sql=block.language == "sql"))
    return found


def _command_text(line: str) -> str | None:
    """Return the command of a notes line without its label, or None for prose."""
    text = line.strip()
    label = _LABEL.match(text)
    for candidate in (text, text[label.end() :] if label else ""):
        first = candidate.split(maxsplit=1)[0] if candidate else ""
        if first in NOTES_PROGRAMS or _ASSIGNMENT.match(first):
            return candidate
    return None


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def notes_blocks(text: str) -> list[list[tuple[int, str]]]:
    """Return the command blocks of the install notes (see the module text)."""
    lines = [_TEMPLATE.sub("TEMPLATE", line) for line in text.split("\n")]
    blocks: list[list[tuple[int, str]]] = []
    index = 0
    while index < len(lines):
        command = _command_text(lines[index])
        if command is None:
            index += 1
            continue
        depth = _indent(lines[index])
        block = [(index + 1, command)]
        index += 1
        while index < len(lines) and lines[index].strip() and _indent(lines[index]) >= depth:
            block.append((index + 1, _command_text(lines[index]) or lines[index].strip()))
            index += 1
        blocks.append(block)
    return blocks


def check_notes(text: str) -> list[tuple[int, str]]:
    """Check the command lines of the install notes."""
    return [found for block in notes_blocks(text) for found in check_block(block)]


def check_repo(root: Path) -> list[str]:
    """Check the install guide and the install notes under ``root``."""
    problems: list[str] = []
    for page in sorted((root / PAGES_DIR).rglob("*.md")):
        rel = page.relative_to(root)
        problems.extend(
            f"{rel}:{n}: {why}" for n, why in check_page(page.read_text(encoding="utf-8"))
        )
    notes = root / NOTES_FILE
    problems.extend(
        f"{NOTES_FILE}:{n}: {why}" for n, why in check_notes(notes.read_text(encoding="utf-8"))
    )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--root", type=Path, default=REPO_ROOT, help="repo root (default: this repo)"
    )
    args = parser.parse_args(argv)
    problems = check_repo(args.root)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"{len(problems)} install command(s) hold a secret as an argument.", file=sys.stderr)
        return 1
    print("No install command holds a secret as an argument.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
