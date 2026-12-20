# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hide secret values on a command line or in a shell script, word by word.

Used by the approval previews that show a command or a script to the
approver: ``k8s.job.create`` and ``k8s.cronjob.run`` (a container's
``command`` and ``args``) and ``linux.script.run`` (the script text). The
words stay, so the approver still reads what runs. Hidden are:

* the value of a ``NAME=VALUE`` or ``--name=value`` whose name holds a secret
  word, also inside a longer name (``PGPASSWORD=...``,
  ``AWS_SECRET_ACCESS_KEY=...``, ``--password=...``);
* the argument after a secret flag (``--password x``, ``--token x``,
  ``-p x``);
* the password in ``user:password`` after ``-u`` or ``--user``;
* the SNMP community after ``-c`` (also glued: ``-cVALUE``) in a command
  whose program is a Net-SNMP tool (``snmpwalk``, ``snmpget``). The program
  is read by :func:`~.command_program.read_snmp_words`;
* the password in a URL that carries a user and password;
* the shapes of the one list of secret shapes (:mod:`.secret_shapes`) that are
  not one of the labels above, wherever they are: vendor access tokens with a
  clear prefix (``ghp_...``, ``AKIA...``), signed tokens, private key blocks,
  password hashes and BIND key secrets (a script that writes a ``named.conf``
  or an rndc key file holds one). The command preview hides a BIND key and a
  Ceph key in the forms of the shared table of secret shapes
  (``tests/test_secret_shapes_table.py``); the table is the exact list.

:func:`hide_shell_script` runs all of these over a whole shell script. There
``-p`` is a secret flag only in a command that takes a password with it
(``sshpass``, ``mysql*``, ``mariadb*``, ``mongo*``, and any command with the
word ``login``, such as ``docker login``), and a password glued to it
(``mysql -pVALUE``) is hidden too. A password glued to ``-u``
(``curl -uuser:password``) is hidden in a script as well. A line
continuation (a ``\\`` at the end of a line) does not end a command: the
value of a flag may be on the next line.
"""

from __future__ import annotations

import re
from typing import Any, Final

from meho_backplane.broadcast.events import is_secret_param_name
from meho_backplane.redaction.bind_secret import is_bind_key_value
from meho_backplane.redaction.command_program import read_snmp_words
from meho_backplane.redaction.patterns import get_pattern, secret_spans
from meho_backplane.redaction.secret_shapes import listed_patterns
from meho_backplane.redaction.shell_words import (
    OPERATOR_CHARS,
    PASSWORD_P_PROGRAMS,
    SHELL_SPACE,
    SHELL_TOKEN,
    takes_password_after_p,
    unquote,
)

__all__ = [
    "HIDDEN",
    "PASSWORD_P_PROGRAMS",
    "hide_command_text",
    "hide_flag_value",
    "hide_in_text",
    "hide_shell_script",
    "is_secret_shaped_name",
    "reads_shell_script",
    "takes_password_after_p",
]

#: Put in place of a value the approver must not see.
HIDDEN: Final[str] = "***REDACTED***"

#: Words that make a variable or flag name secret-shaped on a command line,
#: also inside a longer name (``PGPASSWORD``, ``AWS_SECRET_ACCESS_KEY``).
_COMMAND_SECRET_WORDS = ("PASS", "PWD", "SECRET", "TOKEN", "KEY", "CREDENTIAL", "AUTH")

#: Flags whose next word is ``user:password`` (``curl -u``, ``--user``).
_USER_FLAGS = frozenset({"u", "user"})


_SHELL_SPACE_TOKEN = re.compile(SHELL_SPACE)

#: One token of a direct argument (a list item no shell reads): whitespace
#: or a run of other characters. Quotes and operators are plain text here.
_ARGUMENT_TOKEN = re.compile(r"\s+|\S+")

#: A shell word that is one quoted part and nothing else: a shell string, as
#: the one after ``sh -c``, or a quoted value.
_QUOTED_STRING = re.compile(r"'[^']*'|" r'"(?:[^"\\]|\\[\s\S])*"')

#: The ``NAME=`` of a ``NAME=VALUE``, also as ``--name=``, where a word or a
#: quoted part starts, or after another ``=`` (``--env=PGPASSWORD=x``).
_ASSIGNMENT_NAME = re.compile(r"(?<![A-Za-z0-9_.-])(?P<name>-{0,2}[A-Za-z_][A-Za-z0-9_.-]*)=")

#: The password in a URL that carries a user and password before the ``@``.
#: The scheme starts where a run of scheme characters starts (the look-behind).
_URL_PASSWORD = re.compile(
    r"(?<![A-Za-z0-9+.-])(?P<head>[0-9+.-]*[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]*:)[^\s/@]+@"
)

#: The shapes of the one list that the command preview leaves out, with the
#: reason. Every other shape (vendor tokens, signed tokens, key blocks,
#: password hashes, BIND key secrets, Ceph keys) is hidden wherever it is.
_LABEL_STAYS = "its match holds the label too, and the approver must read the label"
_COMMAND_LEAVES_OUT: Final[dict[str, str]] = {
    "url_secret": "the link password has its own rule here, which keeps the user readable",
    "api_key": _LABEL_STAYS + "; a secret-named NAME=VALUE is hidden word by word",
    "authorization_header": _LABEL_STAYS,
    "bearer_token": _LABEL_STAYS,
    "kubeconfig": "its match runs to the next blank line, over the commands after it",
    "pem_private_key_tail": ("a command is shown whole, so a key in it starts with its BEGIN line"),
    "command_line_secret": "this text has its own word-by-word rule for options",
}

#: The patterns of the one list that run over the whole command text.
_ANYWHERE_PATTERNS: Final[tuple[str, ...]] = listed_patterns(_COMMAND_LEAVES_OUT)

#: How far before a BIND value the preview looks for its key block or keyword.
_BIND_LOOK_BACK: Final[int] = 256
#: White space and BIND comments (``/* */``, ``//``, ``#``), as BIND allows
#: them between two words. Each kind starts with its own characters, so the
#: regex never tries one text two ways.
_BIND_GAP = r"(?:\s|/\*(?:[^*]|\*(?!/))*\*/|(?://|#)[^\n]*\n)*"
#: ``cookie-secret`` right before a BIND value.
_COOKIE_SECRET = re.compile(r"(?<![\w-])cookie-secret" + _BIND_GAP + "$", re.IGNORECASE)
#: The head of a BIND key block, ``key "<name>"``, right before its ``{``.
_BIND_KEY_HEAD = re.compile(
    r'(?<![\w-])key\s+(?:"[^"]*"|[^\s{};"]+)' + _BIND_GAP + "$", re.IGNORECASE
)
#: The quotes around a BIND value: ``"`` in a config file, ``\\"`` in a
#: double-quoted shell string.
_BIND_QUOTES = '\\"'

#: The quotes and backslashes in a word: the simple reading of the ``-c`` word
#: drops them, beside :func:`~.shell_words.unquote`.
_QUOTES = re.compile(r"""['"\\]""")

#: A redirect operator: ``>``, ``>>``, ``<``, ``2>&``, ``&>``. It and its
#: destination do not end the wait of a secret flag for its value.
_REDIRECT = re.compile(r"&?[<>]+[&|]?")

#: A command-line flag: ``-u``, ``--password``.
_FLAG = re.compile(r"^--?(?P<name>[A-Za-z][A-Za-z0-9_-]*)$")

#: The ``-c`` of a shell, alone or in a short option group (``-ec``, ``-lc``,
#: ``-euc``): the argument after it is a shell command string.
_SHELL_SCRIPT_OPTION = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")


#: How ``-p`` is read in the current command: not a secret flag, a secret
#: flag, or a secret flag that may also carry its value glued (``-pVALUE``).
_P_NONE: Final[str] = "none"
_P_FLAG: Final[str] = "flag"
_P_GLUED: Final[str] = "glued"


def reads_shell_script(word: str) -> bool:
    """Whether the argument after *word* is a shell command string (``sh -c``, ``bash -lc``)."""
    return _SHELL_SCRIPT_OPTION.match(word) is not None


def is_secret_shaped_name(name: str) -> bool:
    """True when a variable or flag name on a command line can name a secret."""
    upper = name.upper()
    return is_secret_param_name(name) or any(word in upper for word in _COMMAND_SECRET_WORDS)


def _hide_user_password(value: str) -> str:
    """``user:password`` with the password hidden; other text as it is."""
    user, sep, _ = value.partition(":")
    return f"{user}:{HIDDEN}" if sep else value


def hide_in_text(text: str) -> str:
    """Hide the secret values with a shape of their own in one command-line string.

    The password in a URL and the shapes of :data:`_ANYWHERE_PATTERNS`
    (vendor access tokens, ...) are found wherever they are. The other values
    are hidden word by word, by :func:`hide_command_text`.
    """
    text = _URL_PASSWORD.sub(lambda match: f"{match['head']}{HIDDEN}@", text)
    for name in _ANYWHERE_PATTERNS:
        text = _replace_spans(text, name)
    return text


def _in_bind_config(text: str, start: int, end: int) -> bool:
    """Whether the BIND value ``text[start:end]`` is a key, or sits where BIND reads a key.

    That is a value that is base64 of a BIND key size, a value after
    ``cookie-secret``, or a value in a ``key ... { }`` block. A command such
    as ``kubectl delete secret "name";`` is not BIND config, so the name of
    the object stays readable.
    """
    if is_bind_key_value(text[start:end].strip(_BIND_QUOTES)):
        return True
    if _COOKIE_SECRET.search(text, max(0, start - _BIND_LOOK_BACK), start):
        return True
    brace = text.rfind("{", 0, start)
    return (
        brace >= 0
        and text.find("}", brace, start) < 0
        and _BIND_KEY_HEAD.search(text, max(0, brace - _BIND_LOOK_BACK), brace) is not None
    )


def _ceph_value(text: str, start: int, end: int) -> tuple[int, int]:
    """The key in the Ceph match ``text[start:end]``, without its label and quotes.

    A Ceph key starts with ``AQ``, and its label (``key``) and the ``=`` or
    ``:`` after it hold no ``AQ``.
    """
    value_start = text.index("AQ", start, end)
    return value_start, end - 1 if text[end - 1] in "'\"" else end


def _replace_spans(text: str, name: str) -> str:
    """*text* with each span of the named pattern replaced by :data:`HIDDEN`."""
    pieces: list[str] = []
    last = 0
    for start, end in secret_spans(get_pattern(name), text):
        if name == "bind_key_secret" and not _in_bind_config(text, start, end):
            continue
        if name == "ceph_key":
            start, end = _ceph_value(text, start, end)
        pieces.append(text[last:start])
        pieces.append(HIDDEN)
        last = end
    pieces.append(text[last:])
    return "".join(pieces)


def _secret_assignment(word: str) -> re.Match[str] | None:
    """The first ``NAME=`` in a shell word whose value must be hidden, or ``None``.

    That is a secret-shaped name, or ``-u`` / ``--user``, whose value holds
    ``user:password``.
    """
    for match in _ASSIGNMENT_NAME.finditer(word):
        name = match["name"]
        if is_secret_shaped_name(name) or name.lstrip("-") in _USER_FLAGS:
            return match
    return None


def _hide_assignment(word: str, match: re.Match[str]) -> str:
    """*word* with all that follows its ``NAME=`` at *match* hidden.

    *word* is the whole value span: one shell word in a shell string
    (``"PGPASSWORD=x"suffix`` is one word, and the shell gives the variable
    ``xsuffix``, so ``suffix`` is hidden too), or the rest of a direct
    argument. No quote is read. A quote right before the name is closed
    after the marker, so the line still reads as a command line. After
    ``-u`` or ``--user`` only the password of ``user:password`` is hidden.
    """
    rest = word[match.end() :]
    hidden = _hide_user_password(rest) if match["name"].lstrip("-") in _USER_FLAGS else HIDDEN
    quote = word[match.start() - 1] if match.start() > 0 else ""
    closing = quote if quote in "'\"" else ""
    return f"{word[: match.end()]}{hidden}{closing}"


def hide_flag_value(pending: str, value: str) -> str:
    """The value that follows a secret flag, hidden the way the flag asks."""
    return HIDDEN if pending == "secret" else _hide_user_password(value)


def hide_command_text(
    text: str,
    pending: str | None,
    *,
    shell: bool,
    p_programs: re.Pattern[str] | None = None,
    p_program_before: bool = False,
    at_start: bool = False,
) -> tuple[str, str | None]:
    """One command-line string with its secret values hidden.

    *pending* is the secret flag that still waits for its value when the
    string starts (``--password`` ended the item before). Returned with the
    text is the flag that waits at its end, for the next item.

    With *shell* the text is a shell command string, the one after ``-c``
    (or ``-ec``, ``-lc``). It is split into shell words, in which a quoted or escaped part may hold
    spaces. For each word, in this order:

    * An unquoted shell operator (``;``, ``&&``, ``|``) ends the command
      before it: a flag that still waits for its value gets none, and the
      next word is a new command, shown.
    * After a secret flag, the whole word is the value: hidden. Only
      ``--`` alone is not a value: it ends the options and stays.
    * A word that is one quoted part and starts with a secret-named
      assignment (``"PGPASSWORD=a b"``) is that assignment: hidden whole.
      Not after ``-c``: there it is a shell string.
    * Any other word that is one quoted part is read on its own: as a
      shell command string after ``-c`` (``sh -c "PGPASSWORD=x; id"``
      keeps ``id``), else as a direct argument.
    * A word that holds a secret-named assignment anywhere (``PGPASSWORD=x``,
      ``"PGPASSWORD=x"suffix``, ``--env=PGPASSWORD=x``) is hidden from the
      ``NAME=`` to its end.
    * A secret flag makes the next word its value.

    Without *shell* the text is a direct argument: one argument of the
    program, which no shell splits. Its words are found at whitespace only,
    quotes and operators are plain text, and the first secret value found
    (after a secret flag, or after a secret-named ``NAME=``) runs to the end
    of the argument: ``PGPASSWORD=x;tail`` and ``--password x y`` hide all
    that follows the marker.

    *p_programs* narrows the short flag ``-p``. Without it, ``-p`` is a
    secret flag after any program. With it, ``-p`` is a secret flag only in
    a command that has a word matching *p_programs* (``sshpass``,
    ``mysql``), and there a value glued to it (``-pVALUE``) is hidden too.
    So ``mkdir -p /tmp/x`` stays as it is. With *p_programs* a new line
    also ends a command, as a shell operator does.

    *p_program_before* says that a word of *p_programs* came before the
    text, in an earlier item of the same command line.

    *at_start* says that the text starts a command (a script, the string of
    ``sh -c``). A command whose program is a Net-SNMP tool
    (:func:`~.command_program.read_snmp_words`) has the value after ``-c``
    hidden, also glued to it.
    """
    words = (SHELL_TOKEN if shell else _ARGUMENT_TOKEN).findall(text)
    snmp, scripts = read_snmp_words(
        words, shell=shell, at_start=at_start, operators=not shell and at_start
    )
    previous = ""
    redirects = _redirect_parts(words) if shell else frozenset()
    p_start = _P_FLAG if p_programs is None else _P_NONE
    p_rule = _P_GLUED if p_programs is not None and p_program_before else p_start
    for index, word in enumerate(words):
        if word.isspace() or (shell and _SHELL_SPACE_TOKEN.fullmatch(word)):
            if p_programs is not None and "\n" in word.replace("\\\n", ""):
                pending = None
                p_rule = p_start
            continue
        if pending is not None and index in redirects:
            continue  # the shell passes no redirect on: the flag still waits
        if shell and word[0] in OPERATOR_CHARS:
            pending = None
            previous = ""
            p_rule = p_start
            continue
        word = _shell_word(word) if shell else word
        previous, prior = word, previous
        hidden, pending = _hide_at(
            word,
            words,
            index,
            snmp=index in snmp,
            prior=prior,
            pending=pending,
            shell=shell,
            p_rule=p_rule,
            p_programs=p_programs,
            script=index in scripts,
        )
        if p_programs is not None and p_programs.fullmatch(word.rsplit("/", 1)[-1]):
            p_rule = _P_GLUED
        if hidden is None:
            continue
        words[index] = hidden
        if not shell:
            return "".join(words[: index + 1]), pending
    return "".join(words), pending


def _shell_word(word: str) -> str:
    """*word* without its line continuations, unless it is one quoted string.

    The shell removes a line continuation inside a word too: ``-u\\`` and a
    new line is the flag ``-u``. A quoted string is read as it is.
    """
    return word if _QUOTED_STRING.fullmatch(word) else word.replace("\\\n", "")


def _hide_at(
    word: str, words: list[str], index: int, *, snmp: bool, pending: str | None, **rest: Any
) -> tuple[str | None, str | None]:
    """One word: ``-c`` of a Net-SNMP tool (*snmp*), else :func:`_hide_word`.

    A flag that waits for its value takes the word first, also ``-c``.
    """
    community = _community_flag(word) if pending is None and snmp else None
    if community is not None:
        return _hide_community(*community)
    return _hide_word(word, words, index, pending=pending, **rest)


def _redirect_parts(words: list[str]) -> frozenset[int]:
    """The indexes of the redirects of a shell string: each operator, its destination and stream.

    The stream is a number right before the operator (``2>``), the
    destination the next word after it.
    """
    parts: set[int] = set()
    destination = False
    for index, word in enumerate(words):
        if _SHELL_SPACE_TOKEN.fullmatch(word):
            continue
        if _REDIRECT.fullmatch(word):
            parts.add(index)
            destination = True
        elif destination:
            parts.add(index)
            destination = False
        elif word.isdigit() and index + 1 < len(words) and _REDIRECT.fullmatch(words[index + 1]):
            parts.add(index)
    return frozenset(parts)


def _community_flag(word: str) -> tuple[str, bool] | None:
    """``-c`` (or ``-cVALUE``) in *word* as the shell passes it, and whether that is sure.

    Two readings of the word: as the shell passes it, and simple (without
    quotes, backslashes and line continuations). Either makes it the flag;
    when they differ, it is not sure. ``None`` when *word* is not ``-c``.
    """
    flag, sure = unquote(word)
    simple = _QUOTES.sub("", word.replace("\\\n", ""))
    if "-c" not in (flag[:2], simple[:2]):
        return None
    return flag, sure and flag == simple


def _hide_community(word: str, sure: bool) -> tuple[str | None, str | None]:
    """``-c`` of a Net-SNMP tool waits for the community; ``-cVALUE`` is hidden.

    *word* is the flag as the shell gives it (:func:`~.shell_words.unquote`).
    When that is not *sure*, the glued rest is hidden, and the next word
    too unless a shell operator ends the word there.
    """
    if not sure:
        return f"-c{HIDDEN}", "secret"
    return (None, "secret") if word == "-c" else (f"-c{HIDDEN}", None)


def _hide_word(
    word: str,
    words: list[str],
    index: int,
    *,
    prior: str,
    pending: str | None,
    shell: bool,
    p_rule: str,
    p_programs: re.Pattern[str] | None,
    script: bool = False,
) -> tuple[str | None, str | None]:
    """One word of a command line: its hidden form, or ``None`` when it is shown.

    *words* and *index* give the span a secret in *word* hides: the word
    itself in a shell string, the rest of the argument (``words[index:]``) in
    a direct one. That span is joined only when a value is hidden. *prior*
    is the word before it. *p_rule* says how ``-p`` is read in this command.
    *script* says that the word is a command line of its own (the shell
    string of ``sh -c``, the command of ``ssh``). Returned
    with the hidden form is the secret flag that waits for the next word.
    The rules are those of :func:`hide_command_text`.
    """

    def value() -> str:
        return word if shell else "".join(words[index:])

    if pending is not None and word != "--":
        return hide_flag_value(pending, value()), None
    assignment = _secret_assignment(word)
    after_c = reads_shell_script(prior)
    quoted_assignment = assignment is not None and assignment.start() == 1 and not after_c
    if shell and not quoted_assignment and _QUOTED_STRING.fullmatch(word):
        # The quoted text is a new command after ``-c`` or as a script; else it
        # is one more argument of this command, so ``-p`` keeps its reading:
        # ``mysql '-pVALUE'`` hides the value as ``mysql -pVALUE`` does.
        inner, waiting = hide_command_text(
            word[1:-1],
            None,
            shell=after_c,
            p_programs=p_programs,
            p_program_before=p_rule == _P_GLUED and not (after_c or script),
            at_start=script,
        )
        return f"{word[0]}{inner}{word[0]}", waiting
    if assignment is not None:
        return _hide_assignment(value(), assignment), None
    glued = _hide_glued_value(word, p_rule=p_rule, script_mode=p_programs is not None)
    if glued is not None:
        return glued, None
    flag = _FLAG.match(word)
    if flag is None:
        return None, None
    name = flag["name"]
    if name in _USER_FLAGS:
        return None, "user"
    p_secret = name == "p" and p_rule != _P_NONE
    return None, "secret" if p_secret or is_secret_shaped_name(name) else None


def _hide_glued_value(word: str, *, p_rule: str, script_mode: bool) -> str | None:
    """A short flag with a secret glued to it, hidden; ``None`` for any other word.

    ``-pVALUE`` when *p_rule* allows a glued ``-p``. In a shell script also
    ``-uuser:password`` (``curl -uuser:password``): the password is hidden.
    The word is read as written and as the shell passes it
    (:func:`~.shell_words.unquote`), so a quoted flag (``'-pMy!Pass'``,
    ``'-uuser:My'"'"'Pass'``) counts too.
    """
    for form in (word, unquote(word)[0]):
        if p_rule == _P_GLUED and form.startswith("-p") and len(form) > 2:
            return f"-p{HIDDEN}"
        if script_mode and form.startswith("-u") and ":" in form:
            return f"-u{_hide_user_password(form[2:])}"
    return None


def hide_shell_script(script: str) -> str:
    """A whole shell script with the secret values listed in the module docstring hidden.

    The script is read as one shell command string: new lines, loops and
    commands stay as they are. ``-p`` is a secret flag only for the programs
    of :data:`PASSWORD_P_PROGRAMS`, so ``mkdir -p`` and ``ssh -p 22`` stay.
    """
    text, _ = hide_command_text(
        hide_in_text(script), None, shell=True, p_programs=PASSWORD_P_PROGRAMS, at_start=True
    )
    return text
