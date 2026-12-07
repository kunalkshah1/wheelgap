"""Turn the final stage of a Dockerfile into a wheelgap target, following named stages back to an image."""

from __future__ import annotations

import fnmatch
import itertools
import json
import math
import os
import posixpath
import re
import shlex
import sys
import tomllib
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NoReturn

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from . import dockerignore
from .logsafe import redact
from .sources import (
    _COMMENT_RE,
    Package,
    Source,
    SourceError,
    _abbreviated_include,
    _join_continued_lines,
    _line_include,
    load_file,
    parse_requirements,
    requirement_to_package,
    uv_lock_settings_above,
)
from .targets import ALPINE_MUSL, DEBIAN_GLIBC

# Debian release an official python X.Y tag that names none (python:3.13, python:3.13-slim) is built on, per Python.
# Checked on Docker Hub 2026-11-10: 3.9 to 3.15 point at trixie; 3.7 and 3.8 stopped on bookworm, 3.6 on bullseye.
UNTAGGED_DEBIAN = {"3.6": "bullseye", "3.7": "bookworm", "3.8": "bookworm"} | {f"3.{n}": "trixie" for n in range(9, 16)}
# A patch or pre-release tag (python:3.12.7-slim) stops being rebuilt once the next one ships, so it can still be on
# an older release than its X.Y tag (3.12.7-slim is bookworm): those keep the --glibc default.
_MINOR_TAG_RE = re.compile(r"^\d+\.\d+(?:-|$)", re.ASCII)
# The Debian release each X.Y-rc tag that stopped being rebuilt at X.Y's release is on (python:3.11-rc-slim is
# bullseye), from Docker Hub on 2026-11-14: each -rc-slim digest matches its -rc-slim-<release> one. Older -rc tags are
# on releases with no glibc here (3.9-rc is buster), and a still-built one (3.16-rc) keeps the --glibc default.
RC_DEBIAN = {"3.10": "bullseye", "3.11": "bullseye", "3.12": "bookworm", "3.13": "bookworm"} | {
    "3.14": "trixie",
    "3.15": "trixie",
}
_ALPINE_RE = re.compile(r"^alpine(\d+)\.(\d+)", re.ASCII)
# docker --platform -> wheelgap arch
ARCHES = {
    "linux/amd64": "x86_64",
    "linux/x86_64": "x86_64",
    "linux/arm64": "aarch64",
    "linux/arm64/v8": "aarch64",
    "linux/aarch64": "aarch64",
    "linux/arm/v7": "armv7l",
    "linux/arm": "armv7l",
    "linux/ppc64le": "ppc64le",
    "linux/s390x": "s390x",
    "linux/riscv64": "riscv64",
    "linux/386": "i686",
    "linux/i386": "i686",  # containerd normalises it to linux/386
}
WINDOWS_VARIANTS = ("windowsservercore", "nanoserver")
# splitDockerDomain maps index.docker.io to docker.io before adding the official library/ prefix.
# https://github.com/distribution/reference/blob/v0.6.0/normalize.go#L123-L170
IMAGE_NAMES = (
    "python",
    "library/python",
    "docker.io/library/python",
    "docker.io/python",
    "index.docker.io/library/python",
    "index.docker.io/python",
)
UV_IMAGE = "ghcr.io/astral-sh/uv"
UV_ARCHES = {"x86_64", "aarch64"}
# Arches the official python images are published for, by Debian release (trixie and alpine have them all).
# Checked on Docker Hub 2026-11-10 for the X.Y tags (python:3.13-bookworm, python:3.13-slim-bullseye), and
# 2026-11-11 for linux/386.
DEBIAN_ARCHES = {
    "bookworm": {"x86_64", "aarch64", "armv7l", "ppc64le", "i686"},
    "bullseye": {"x86_64", "aarch64", "armv7l", "i686"},
}
# Images that stopped being rebuilt before Docker Hub dropped ppc64le/s390x still have them: patch and pre-release
# tags (python:3.12.7-bookworm, python:3.11.0-bullseye) and these end-of-life X.Y tags. riscv64 was never built for
# either release.
OLD_DEBIAN_ARCHES = {"x86_64", "aarch64", "armv7l", "ppc64le", "s390x", "i686"}
OLD_DEBIAN_TAGS = {
    ("3.6", "bullseye"),
    ("3.7", "bullseye"),
    ("3.7", "bookworm"),
    ("3.8", "bookworm"),
    ("3.9", "bookworm"),
}

# X.Y, X.Y.Z or a pre-release (3.15.0a1, 3.13rc1), then the variant; or the official images' floating X.Y-rc tags
# (python:3.16-rc, 3.16-rc-slim-trixie), which follow the newest pre-release of X.Y. Astral's uv images have had
# them too (uv:python3.14-rc-alpine, python3.14-rc-bookworm-slim).
_TAG_RE = re.compile(
    r"^(\d+)\.(\d+)(?:(-rc)(?=-|$)|(?P<patch>\.\d+)?(?P<pre>(?:a|b|rc)\d+)?)(?:-(?P<variant>.+))?$",
    re.ASCII,
)
_UV_TAG_PREFIX_RE = re.compile(r"^(?:\d+\.\d+(?:\.\d+)?-)?python", re.ASCII)
_DOCKER_TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")  # distribution/reference's tag grammar


class DockerfileError(ValueError):
    """A Dockerfile line wheelgap can't read for sure. The message is redacted (logsafe.redact): it may quote it."""

    def __init__(self, *args: object) -> None:
        super().__init__(*(redact(arg, quoted=False) if isinstance(arg, str) else arg for arg in args))


def _shown(text: str, limit: int) -> str:
    """`text` quoted from the Dockerfile for a message: redacted first, then cut to `limit` characters (with …), so
    no part of a secret is left by the cut. Every quote of Dockerfile text in a message goes through here, or through
    _command_shown, which names a command without its arguments."""
    text = redact(text)
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


class UnknownImageError(DockerfileError):
    """The Dockerfile is one Docker reads, but its final image isn't one wheelgap knows the Python and platform of:
    not an official python or Astral uv image, a tag that names no Python, or a FROM using a build argument wheelgap
    can't expand. `-p` and `-t` on the command line can stand in for it; an error Docker itself would raise can't be
    stood in for, and stays a plain DockerfileError. `line` is the FROM instruction's line, where it is known, and
    `image` the image it names, as written after build arguments are expanded."""

    line: int | None = None
    image: str | None = None


class HeredocSyntaxError(UnknownImageError):
    """A `# syntax=` frontend may read an instruction's heredocs differently from docker/dockerfile 1.16 and later,
    so wheelgap can't tell which lines are instructions, and so which FROM names the final image. `-p` and `-t`
    stand in for the image, as for any UnknownImageError; --dockerfile-inputs needs the instructions themselves,
    and there only a change to the `# syntax=` line helps (see for_inputs). `line` is the instruction's line and
    `reason` the message with no location and no advice."""

    reason: str = ""

    def for_inputs(self) -> str:
        """The message for --dockerfile-inputs, which -p and -t don't help."""
        return f"{self.reason}; drop the # syntax= line, or set it to docker/dockerfile:1 (the newest 1.x)"


@dataclass(frozen=True)
class ImageTarget:
    python: str
    platform: str
    glibc: str | None = None
    musl: str | None = None
    # The global ARG values the final image's FROM used, as (name, value): a default, or a --build-arg value for
    # the names in given_args.
    build_args: tuple[tuple[str, str], ...] = field(default=(), compare=False)
    given_args: frozenset[str] = field(default=frozenset(), compare=False)
    # --build-arg names no global ARG declares: Docker doesn't use them in FROM.
    undeclared_args: tuple[str, ...] = field(default=(), compare=False)
    # The patch release the image tag pins, as written (3.9.1 for python:3.9.1-slim, 3.15.0a1), or None for a tag
    # that follows X.Y (python:3.9, 3.13-slim, 3.15-rc). The check itself is for `python` at its newest patch release.
    python_patch: str | None = field(default=None, compare=False)
    # The image as the FROM names it, without a digest (python:3.9.1-slim), for notes that quote it.
    image: str | None = field(default=None, compare=False)


_DIRECTIVE_RE = re.compile(r"^#\s*([A-Za-z]+)\s*=\s*(.+?)\s*$")
_DIRECTIVES = {"syntax", "escape", "check"}  # the parser directives BuildKit knows
# DirectiveParser's directiveRegexp (parser/directives.go), with Go's \s: [\t\n\f\r ], no \v.
_SYNTAX_DIRECTIVE_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9]*)[\t\n\f\r ]*=[\t\n\f\r ]*(.+?)[\t\n\f\r ]*$")
# docker/dockerfile tags (the frontend a `# syntax=` names), by how they read heredocs, from parser.go,
# split_command.go, line_parsers.go and shell/lex.go at the dockerfile/1.N.0 tags of moby/buildkit:
# - 1.16 and later, and the floating 1, 1-labs, latest and labs channels: as _heredocs does (1.16 to 1.28 differ
#   only in Dump and how bodies are buffered; lex.go's 1.28 change to escapes in double quotes is undone when the
#   delimiter is lexed again).
# - 1.4 to 1.15, and 1.3-labs: the lexer doesn't take the spaces after `<<` into the word and the regexp has no
#   \s*, so `<< EOF` isn't a heredoc; ${...} is lexed differently (no shared word buffer in 1.4, modifiers added
#   later); the --flags ignore `# escape=` before 1.15; and before 1.9 parseJSON takes `["a"] <<EOF` as exec form.
# - 1.3 and older (heredocs are only in 1.3's -labs build, behind the dfheredoc build tag): no heredocs.
_DOCKERFILE_SYNTAX_RE = re.compile(
    r"(?:docker\.io/)?docker/dockerfile(?::(?:1|latest|labs|1-labs|1\.(\d+)(?:\.\d+)?(?:-rc\d+)?(-labs)?))?", re.ASCII
)
# docker/dockerfile pinned by digest: the digest, not the tag, picks the image, so its version (and heredoc rules) is
# unknown, but it is still docker/dockerfile.
_DOCKERFILE_DIGEST_RE = re.compile(
    r"(?:docker\.io/)?docker/dockerfile(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?@sha256:[0-9a-f]{64}", re.ASCII
)

# Heredocs, as BuildKit reads them: see _heredocs.
# Go's unicode.IsSpace. Unlike str.isspace, it doesn't count \x1c-\x1f.
_GO_SPACES = (
    "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_GO_SPACE_BYTES = b"\t\n\v\f\r \x85\xa0"  # unicode.IsSpace on a single byte, as extractBuilderFlags calls it
# Go's \s is [\t\n\f\r ] (no \v), and its $ is the end of the text: used with fullmatch.
_HEREDOC_RE = re.compile(r"(\d*)<<(-?)[\t\n\f\r ]*([^<]*)", re.ASCII)


class _LexError(Exception):
    """BuildKit's shell lexer returned an error."""


class _ShellLexer:
    """BuildKit's shell.Lex (shell/lex.go) as the parser uses it: \\ as escape, SkipUnsetEnv, no variables set."""

    def __init__(self, text: str, raw_quotes: bool, raw_escapes: bool, env: Mapping[str, str] | None = None) -> None:
        self.text = text.removeprefix("\ufeff")  # Go's text/scanner skips a leading byte order mark
        self.pos = 0
        self.raw_quotes = raw_quotes
        self.raw_escapes = raw_escapes
        self.env = env
        self.unknown = False
        # The word being built, as a list of non-empty strings so building it stays linear: like Go's wordsBuffer,
        # one buffer shared by nested _stop_on calls.
        self.buf: list[str] = []

    def word(self) -> tuple[str, bool]:
        """ProcessWord with `self.env`, returning (value, had_unknown_expansion)."""
        self.unknown = False
        return self._stop_on("", self.raw_escapes, False)[0], self.unknown

    def words(self) -> list[str]:
        """ProcessWords, raising _LexError where it returns an error."""
        return self._stop_on("", self.raw_escapes, False)[1]

    def _peek(self) -> str:
        return self.text[self.pos : self.pos + 1]  # "" at the end, Go's scanner.EOF

    def _next(self) -> str:
        ch = self._peek()
        self.pos += len(ch)
        return ch

    def _stop_on(self, stop: str, raw_escapes: bool, pattern: bool) -> tuple[str, list[str]]:
        """processStopOn: read up to `stop` (to the end if it's ""), returning the text and its words."""
        result = ""
        words: list[str] = []
        in_word = False
        self.buf = []  # this also empties the word of any _stop_on this one is nested in, as in Go

        def add(text: str, raw: bool) -> None:  # wordsStruct's addRawString (raw) and addString
            nonlocal in_word
            for ch in [text] if raw else text:
                if raw or ch not in _GO_SPACES:
                    if ch:
                        self.buf.append(ch)
                    in_word = True
                elif in_word and self.buf:
                    words.append("".join(self.buf))
                    self.buf = []
                    in_word = False

        saved, self.raw_escapes = self.raw_escapes, raw_escapes
        try:
            stopped = False
            while ch := self._peek():
                if ch == stop:
                    self._next()
                    stopped = True
                    break
                if ch == "$":
                    text = self._dollar()
                    result += text
                    add(text, raw=False)
                elif ch in "<'\"":
                    text = self._heredoc() if ch == "<" else self._quoted(ch, pattern)
                    result += text
                    add(text, raw=True)
                else:
                    self._next()
                    if ch == "\\":
                        if self.raw_escapes:
                            add(ch, raw=True)
                            result += ch
                        ch = self._next()
                        if not ch:
                            break
                        add(ch, raw=True)
                    else:
                        add(ch, raw=False)
                    result += ch
            if stop and not stopped:
                raise _LexError(f"unexpected end of statement while looking for matching {stop}")
        finally:
            self.raw_escapes = saved
        if self.buf:
            words.append("".join(self.buf))
            self.buf = []
        return result, words

    def _quoted(self, quote: str, pattern: bool) -> str:
        """processSingleQuote and processDoubleQuote."""
        self._next()
        result = quote if self.raw_quotes else ""
        while ch := self._peek():
            if ch == quote:
                self._next()
                return result + ch if self.raw_quotes else result
            if quote == '"' and ch == "$":
                result += self._dollar()
                continue
            self._next()
            if quote == "'":
                result += ch * 2 if pattern and ch == "\\" else ch
                continue
            if ch == "\\":
                after = self._peek()
                if not after:
                    continue  # a \ at the end is dropped (then the quote is unterminated)
                if after in '"$\\':
                    if self.raw_escapes:
                        result += ch
                    ch = self._next()
                elif self.raw_escapes and (not self.raw_quotes or pattern):
                    result += ch
            result += ch
        raise _LexError(f"unexpected end of statement while looking for matching {quote}")

    def _dollar(self) -> str:
        """processDollar. Without `env`, the text comes back as written (but see ${x//a/b}); with `env`, known $NAME
        and ${NAME} expand and anything else sets `self.unknown`."""
        self._next()
        if self._peek() != "{":
            name = self._name()
            if self.env is not None:
                if name in self.env:
                    return self.env[name]
                if name:
                    self.unknown = True
            return "$" + name
        self._next()
        ch = self._peek()
        if not ch:
            raise _LexError("syntax error: missing '}'")
        if ch in "{}:":
            raise _LexError("syntax error: bad substitution")
        name = self._name()
        ch = self._next()
        if ch == "}":
            if self.env is not None:
                if name in self.env:
                    return self.env[name]
                self.unknown = True
            return "${" + name + "}"
        modifier = ch
        if ch == ":":
            ch = self._next()
            modifier += ch
        saved_env, self.env = self.env, None
        try:
            if modifier == ch and ch == "/":
                if self._peek() == "/":
                    self._next()  # ${x//a/b} comes back as ${x/a/b}
                pattern = self._stop_on("/", True, True)[0]
                text = "${" + name + "/" + pattern + "/" + self._stop_on("}", True, False)[0] + "}"
            elif modifier != ch or (ch and ch in "+-?#%"):
                raw = bool(ch) and ch in "#%"
                if raw and modifier != ch:
                    raise _LexError(f"unsupported modifier ({modifier}) in substitution")
                text = "${" + name + modifier + self._stop_on("}", raw, raw)[0] + "}"
            else:
                raise _LexError(f"unsupported modifier ({modifier}) in substitution")
        finally:
            self.env = saved_env
        if self.env is not None:
            self.unknown = True
        return text

    def _name(self) -> str:
        """processName: a variable name, a run of digits or one special parameter."""
        name = ""
        while ch := self._peek():
            if not name and ch.isdecimal():
                while (ch := self._peek()) and ch.isdecimal():
                    name += self._next()
                return name
            if not name and ch in "@*#?-$!0":
                return self._next()
            if not (ch.isalpha() or ch.isdecimal() or ch == "_"):
                break
            name += self._next()
        return name

    def _heredoc(self) -> str:
        """processPossibleHeredoc: `<<` takes the tabs, carriage returns and spaces after it into its word."""
        self._next()
        if self._peek() != "<":
            return "<"
        self._next()
        result = "<<"
        while (ch := self._peek()) and ch in "\t\r ":
            result += self._next()
        return result


def _args_after_flags(args: str, escape: str) -> str:
    """What's left of an instruction's args after its --flags (parser/split_command.go, extractBuilderFlags).

    BuildKit reads the UTF-8 bytes, so the byte 0x85 or 0xA0 inside a character (as in U+00E0) counts as a space.
    """
    data = args.encode()
    word = b""  # the flag being read, unquoted: BuildKit stops reading flags at a bare `--`
    in_word = False
    quote: int | None = None
    pos = 0
    while pos < len(data):
        ch = data[pos]
        if not in_word:
            if ch not in _GO_SPACE_BYTES:
                if data[pos : pos + 2] != b"--":
                    return data[pos:].decode(errors="replace")
                in_word = True
                continue
        elif quote is None and ch in _GO_SPACE_BYTES:
            if word == b"--":
                return data[pos:].decode(errors="replace")
            in_word, word = False, b""
        elif quote is None and ch in b"'\"":
            quote = ch
        elif quote is not None and ch == quote:
            quote = None
        elif ch == ord(escape) and pos + 1 == len(data):
            quote = None  # a trailing escape is skipped
        else:
            if ch == ord(escape):
                pos += 1
            word += data[pos : pos + 1]
        pos += 1
    return ""


def _split_command(line: str, escape: str) -> tuple[str, str]:
    """The keyword, lowercased, and the args after any --flags (parser/split_command.go, splitCommand)."""
    parts = re.split(r"[\t\v\f\r ]+", line.strip(_GO_SPACES), maxsplit=1)
    # Go's strings.ToLower, for comparing with ASCII keywords: U+0130 and the Kelvin sign also lower to ASCII.
    keyword = "".join(c.lower() if c.isascii() else {"\u0130": "i", "\u212a": "k"}.get(c, c) for c in parts[0])
    if len(parts) == 1:
        return keyword, ""
    return keyword, _args_after_flags(parts[1], escape).strip(_GO_SPACES)


def _not_go_json(text: str) -> NoReturn:
    raise ValueError(f"Go's encoding/json rejects {text}")


def _go_json_number(text: str) -> float:
    if math.isinf(number := float(text)):
        raise ValueError(f"Go's encoding/json rejects {text}, which overflows a float64")
    return number


def _is_exec_form(line: str, args: str) -> bool:
    """Whether BuildKit reads args as a JSON array (parser/line_parsers.go, parseJSON), raising if it rejects them."""
    args = args.lstrip(_GO_SPACES)
    if not args.startswith("["):
        return False
    try:
        items = json.loads(args, parse_constant=_not_go_json, parse_int=_go_json_number, parse_float=_go_json_number)
    except RecursionError:
        # Arrays nested past Python's limit aren't strings. (Past Go's limit, 10000, they aren't JSON: raise anyway.)
        items = [[]]
    except ValueError:
        return False  # not JSON: shell form
    if not all(isinstance(item, str) for item in items):
        raise DockerfileError(f"{line}: Docker rejects a JSON array that isn't all strings")
    return True


def _heredoc_name(line: str, rest: str) -> str | None:
    """The delimiter for `<<rest`, or None if there's no heredoc (parser/parser.go, heredocFromMatch)."""
    if not rest:
        return None
    try:
        words = _ShellLexer(rest, raw_quotes=False, raw_escapes=False).words()
        if len(words) != 1:
            return None  # <<"" and <<'' (no word) aren't heredocs
        if len(_ShellLexer(rest, raw_quotes=True, raw_escapes=False).words()) != 1:
            raise _LexError("internal lexing of heredoc produced inconsistent results")
    except _LexError as e:
        raise DockerfileError(f"{line}: Docker can't read the heredoc <<{rest} ({e})") from None
    return words[0]


def _heredoc_args(instruction: str, escape: str) -> str | None:
    """The args of a shell-form RUN, COPY or ADD (or ONBUILD of those) with `<<` in it, else None.

    canContainHeredoc in parser.go, and the strings.Contains(line, "<<") before it.
    """
    keyword, args = _split_command(instruction, escape)
    if keyword == "onbuild" and args:
        keyword, args = _split_command(args, escape)
    if keyword in ("run", "copy", "add") and not _is_exec_form(instruction, args) and "<<" in instruction:
        return args
    return None


def _heredocs(instruction: str, escape: str = "\\") -> list[tuple[str, bool]]:
    """(delimiter, strip_tabs) for each heredoc BuildKit finds in one instruction, with continuations joined.

    Only shell-form RUN, COPY and ADD (and ONBUILD of those) have heredocs. Words are split, and delimiters
    unquoted, by BuildKit's shell lexer, which always uses \\ as its escape: `escape`, from the `# escape=`
    directive, is only used to find where the --flags end. Raises DockerfileError where BuildKit rejects the line.

    Follows BuildKit at commit cedaeca8850a2bb536bbd1db72419f3cf491bdb5: canContainHeredoc, heredocsFromLine and
    heredocFromMatch in parser.go, splitCommand and extractBuilderFlags in split_command.go, parseJSON in
    line_parsers.go, and the lexer in shell/lex.go:
    https://github.com/moby/buildkit/blob/cedaeca8850a2bb536bbd1db72419f3cf491bdb5/frontend/dockerfile/parser/parser.go
    https://github.com/moby/buildkit/blob/cedaeca8850a2bb536bbd1db72419f3cf491bdb5/frontend/dockerfile/shell/lex.go
    """
    if _heredoc_args(instruction, escape) is None:
        return []
    docs = []
    try:
        try:
            words = _ShellLexer(instruction, raw_quotes=True, raw_escapes=True).words()
        except _LexError:
            return []  # heredocsFromLine ignores the error, and has no words
        for word in words:
            if (m := _HEREDOC_RE.fullmatch(word)) and (name := _heredoc_name(instruction, m.group(3))) is not None:
                docs.append((name, m.group(2) == "-"))
    except RecursionError:
        # Go has no such limit (around 400 nested ${a:-...} here), so BuildKit reads the line: we can't say how.
        raise DockerfileError(
            f"{_shown(instruction, 80)}: nested too deeply for wheelgap to find its heredocs, pass -p/-t instead"
        ) from None
    return docs


def _escape_char(lines: list[str]) -> str:
    """The `# escape=` parser directive (\\ by default, ` on Windows images)."""
    seen: set[str] = set()
    escape = "\\"
    for line in lines:
        m = _DIRECTIVE_RE.match(line.strip())
        if not m or m.group(1).lower() not in _DIRECTIVES:
            break  # directives come first; any other line (even another comment) ends them
        name = m.group(1).lower()
        if name in seen:
            raise DockerfileError(f"only one {name} parser directive can be used")
        seen.add(name)
        if name == "escape":
            if m.group(2) not in ("`", "\\"):
                raise DockerfileError(f"invalid escape directive {m.group(2)!r} (Docker accepts ` or \\)")
            escape = m.group(2)
    return escape


def _syntax_directive(lines: list[str]) -> str | None:
    """The frontend image a `# syntax=` (or `//syntax=`) directive names, found as BuildKit's DetectSyntax finds it.

    Follows parseDirective and DirectiveParser in BuildKit's parser/directives.go at commit
    cedaeca8850a2bb536bbd1db72419f3cf491bdb5: a first `#!` line is skipped, the directives must start their line,
    and the image is the value up to its first space. (A Dockerfile that's all JSON can't have a FROM line.)
    https://github.com/moby/buildkit/blob/cedaeca8850a2bb536bbd1db72419f3cf491bdb5/frontend/dockerfile/parser/directives.go
    """
    if lines and lines[0].startswith("#!"):
        lines = lines[1:]
    for comment in ("#", "//"):
        seen: set[str] = set()
        for line in lines:
            if not line.startswith(comment):
                break
            m = _SYNTAX_DIRECTIVE_RE.match(line[len(comment) :].lstrip(_GO_SPACES))
            if not m or m.group(1).lower() not in _DIRECTIVES or m.group(1).lower() in seen:
                break
            seen.add(m.group(1).lower())
            if m.group(1).lower() == "syntax":
                return m.group(2).split(" ", 1)[0]
    return None


def _heredoc_rules(syntax: str | None) -> int | None:
    """The docker/dockerfile minor version whose heredoc rules `syntax` follows (see _DOCKERFILE_SYNTAX_RE).

    16 for no `# syntax=` (wheelgap assumes BuildKit's built-in frontend is 1.16 or later) and for 1.16 and later,
    4 to 15 for those (3 for 1.3-labs), 0 for no heredocs, and None for a frontend wheelgap can't place.
    """
    if syntax is None:
        return 16
    if not (m := _DOCKERFILE_SYNTAX_RE.fullmatch(syntax)):
        return None
    if m.group(1) is None:
        return 16
    minor = int(m.group(1))
    return min(minor, 16) if minor >= 4 or (minor == 3 and m.group(2)) else 0


# The names BuildKit gives a value before reading the Dockerfile, from the platforms it builds on and for (and the
# target stage). A global ARG's default replaces that value, and only `--build-arg` replaces the default: defaultArgs in
# frontend/dockerfile/dockerfile2llb/platform.go, then buildMetaArgs in convert.go (AddOrReplace), at moby/buildkit
# 38b0e2ab2e9bc5fd3f622759ac92ad4b649f3bf4. So a default is used as for any other ARG, and with none the value is
# the build's own.
_AUTOMATIC_ARGS = frozenset(
    {
        "BUILDPLATFORM", "BUILDOS", "BUILDOSVERSION", "BUILDARCH", "BUILDVARIANT",
        "TARGETPLATFORM", "TARGETOS", "TARGETOSVERSION", "TARGETARCH", "TARGETVARIANT", "TARGETSTAGE",
    }
)  # fmt: skip
# Docker reads instruction keywords in any case, so `arg` is an ARG too.
_GLOBAL_ARG_RE = re.compile(r"^(?i:ARG)[\t\v\f\r ]+([A-Za-z_][A-Za-z0-9_]*)(?:=([^ \t\v\f\r]*))?$", re.ASCII)
_VAR_REF_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))", re.ASCII)


@dataclass
class _GlobalArgs:
    """The global ARGs before the first FROM: each name's default, or why it can't be used, and the instructions
    wheelgap can't split into a name and a value. Only a FROM that uses one makes a problem an error: an ARG
    nothing in FROM refers to doesn't change the image."""

    defaults: dict[str, str]
    problems: dict[str, str]
    unreadable: list[str]
    declared: set[str] = field(default_factory=set)


def _global_arg_defaults(
    instructions: list[tuple[str, bool]], build_args: Mapping[str, str] | None = None
) -> _GlobalArgs:
    """The `ARG NAME=default` values Docker expands in FROM, from the instructions before the first FROM.

    A `--build-arg NAME=VALUE` in build_args replaces the default of a declared ARG, or gives a value to one with
    none, and is held to the same rules as a default. A global ARG left without a value is an error. An empty
    default (`ARG PY=`) sets the name to the empty string, which Docker accepts but which leaves the image as
    `python:-slim`, so it's one too. A default using quotes, escapes or `$` (another ARG, a shell modifier)
    is one as well: Docker would expand it, and guessing it could pick the wrong image. An ARG that declares more than
    one variable (`ARG A=1 B=2`), that is split over a line continuation, or whose value has a non-ASCII character
    (Docker splits an ARG on any Unicode space, so `ARG A=1<U+00A0>B=2` declares two), is Docker's too, but wheelgap
    would read the whole thing as one value, so a FROM using any build argument is an error while one is there.
    """
    build_args = build_args or {}
    args = _GlobalArgs({}, {}, [])
    for instruction, joined in instructions:
        if joined:
            args.unreadable.append(
                f"{instruction}: an ARG split over a line continuation isn't supported, pass -p/-t instead"
            )
            continue
        m = _GLOBAL_ARG_RE.match(instruction)
        if not m:
            args.unreadable.append(f"{instruction}: an ARG must declare one NAME=value, pass -p/-t instead")
            continue
        name, value = m.group(1), m.group(2)
        args.declared.add(name)
        # Docker splits an ARG on any Unicode space, so a non-ASCII declaration may declare more than one name
        # (`ARG A=1<U+00A0>B=2`): it stays unreadable whatever --build-arg gives A.
        if not instruction.isascii():
            args.unreadable.append(f"{instruction}: non-ASCII characters in an ARG aren't supported")
            continue
        given = name in build_args
        what = f"--build-arg {name}" if given else f"ARG {name}"
        if given:
            value = build_args[name]
            if not value.isascii():
                args.problems[name] = f"{what}={value}: non-ASCII characters in a value aren't supported"
                continue
        # A later declaration of the same name replaces the earlier one, as in Docker.
        args.defaults.pop(name, None)
        args.problems.pop(name, None)
        if value is None and name in _AUTOMATIC_ARGS:
            args.problems[name] = f"ARG {name} has no default: {name} is set by the build, pass -p/-t instead"
        elif value is None:
            args.problems[name] = f"ARG {name} has no default and no --build-arg {name}=VALUE, pass -p/-t instead"
        elif value == "":
            empty = f"{what} is empty" if given else f"ARG {name} has an empty default"
            args.problems[name] = f"{empty}, pass -p/-t instead"
        elif any(c in value for c in "\"'\\$`"):
            args.problems[name] = (
                f"{what}={value}: {'values' if given else 'defaults'} with quotes, escapes or $ aren't supported, "
                "pass -p/-t instead"
            )
        else:
            args.defaults[name] = value
    return args


def _expand_build_args(args: str, globals_: _GlobalArgs) -> tuple[str, list[str]]:
    """Expand `$NAME` and `${NAME}` in a FROM's arguments from the global ARG defaults, returning the names used."""
    used: list[str] = []

    def expand(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        if globals_.unreadable:  # it may declare this name too, after the default read here
            raise UnknownImageError(globals_.unreadable[0])
        if name in globals_.problems:
            raise UnknownImageError(globals_.problems[name])
        if name not in globals_.defaults:
            raise UnknownImageError(unsupported)
        used.append(name)
        return globals_.defaults[name]

    unsupported = f"{args}: build arguments are not supported, pass -p/-t instead"
    expanded = _VAR_REF_RE.sub(expand, args)
    if "$" in expanded:  # ${NAME:-default}, $BUILDPLATFORM and anything else wheelgap can't know
        raise UnknownImageError(globals_.unreadable[0] if globals_.unreadable else unsupported)
    return expanded, used


def _from_lines(text: str) -> list[str]:
    """The arguments of every FROM instruction in order, with line continuations joined as Docker joins them."""
    return [args for _, args in _from_instructions(text)]


def _from_instructions(text: str) -> list[tuple[int, str]]:
    """(line number, arguments) of every FROM instruction, as written: build arguments aren't expanded."""
    return _parse_froms(text)[0]


def _parse_froms(
    text: str,
    build_args: Mapping[str, str] | None = None,
    instructions: list[tuple[int, str]] | None = None,
    bodies: dict[int, list[str]] | None = None,
    *,
    as_116: bool = False,
) -> tuple[list[tuple[int, str]], _GlobalArgs]:
    """(line number, arguments) of every FROM instruction in order, the line being where the instruction starts.

    If `instructions` is given, every instruction is added to it as (line number, instruction), continuations joined;
    if `bodies` is, the lines of its heredoc bodies are added to it under the instruction's line number.

    Heredoc bodies (`RUN <<EOF` ... `EOF`) are skipped, so a line in one is never read as an instruction.
    Follows Parse in BuildKit's parser.go at commit cedaeca8850a2bb536bbd1db72419f3cf491bdb5: each body starts
    after the whole instruction (continuations joined), one heredoc after another, and is read line by line as
    written, with no continuations or comments. A line ends a body when, with every trailing \r trimmed (and, for
    `<<-`, its leading tabs), it's exactly the delimiter. A body the file ends in is an error.
    https://github.com/moby/buildkit/blob/cedaeca8850a2bb536bbd1db72419f3cf491bdb5/frontend/dockerfile/parser/parser.go

    That's docker/dockerfile 1.16 and later. With no `# syntax=` line, wheelgap assumes Docker's built-in frontend
    is too: a known limit, since the classic builder and older built-in frontends read heredocs differently or not
    at all (to them, `FROM base` after `RUN : << '#'` is an instruction). A `# syntax=` frontend that reads a line's
    heredocs differently from 1.16 is an error (see _heredoc_rules), unless `as_116` asks for 1.16's reading anyway.
    """
    lines = [raw.rstrip("\r") for raw in text.split("\n")]  # Docker's trimNewline drops every trailing \r
    escape = _escape_char(lines)
    syntax = _syntax_directive(lines)
    rules = 16 if as_116 else _heredoc_rules(syntax)
    esc = re.escape(escape)
    continued = re.compile(rf"(?<!{esc}){esc}[ \t]*$")  # one escape char at the end, not two
    found: list[tuple[int, str]] = []
    args_before_from: list[tuple[str, bool]] = []  # (instruction, continued) of the ARGs before the first FROM
    parts: list[str] = []  # an instruction continued onto the next line
    start = 0  # the line the instruction being read starts on
    heredocs: deque[tuple[str, bool]] = deque()  # (delimiter, strip_tabs) of the bodies still to skip, in order

    def finish(instruction: str, joined: bool, line_number: int) -> None:
        if instructions is not None:
            instructions.append((line_number, instruction))
        # Docker splits the keyword off on ASCII whitespace only, so `FROM<U+00A0>python` isn't a FROM to it.
        words = re.split(r"[ \t\v\f\r]+", instruction, maxsplit=1)
        if words[0].upper() != "FROM" and re.match(r"(?i)FROM\s", words[0]):
            raise DockerfileError(
                f"unknown instruction {words[0]!r} (Docker splits instructions on ASCII whitespace only)"
            )
        # Python's strip() also drops \x1c-\x1f, so this catches "\x1cFROM x" and "\x1c FROM x" alike.
        if words[0].upper() != "FROM" and re.match(r"(?i)FROM(\s|$)", instruction.strip()):
            raise DockerfileError(
                f"unknown instruction {words[0]!r} (Docker doesn't count \\x1c-\\x1f as whitespace around FROM)"
            )
        if joined and words and words[0].upper().startswith("FROM") and words[0].upper() != "FROM":
            raise DockerfileError(f"unknown instruction {words[0]!r} (a FROM joined to the next line?)")
        if words and words[0].upper() == "FROM":
            if len(words) == 1:
                raise DockerfileError("FROM with no image")
            found.append((line_number, words[1]))
        elif not found and words and words[0].upper() == "ARG":
            # The ARGs before the first FROM, as Docker joined them: only those are expanded in FROM. A line in a
            # heredoc body never gets here, so `RUN <<EOF` with an ARG in its body isn't read as one.
            args_before_from.append((instruction, joined))

    def heredocs_in(instruction: str, line_number: int) -> deque[tuple[str, bool]]:
        docs = deque(_heredocs(instruction, escape))
        if rules == 16 or (args := _heredoc_args(instruction, escape)) is None:
            return docs
        if rules is None or rules == 0:
            differs = bool(docs)
        else:
            differs = (
                "${" in instruction
                or re.search(r"<<[\t\r ]", instruction) is not None
                or (rules < 15 and escape != "\\")
                or (rules < 9 and args.startswith("["))
            )
        if differs:
            reason = (
                f"# syntax={syntax} may read the heredocs in {_shown(instruction.strip(), 60)!r} differently from "
                "docker/dockerfile 1.16 and later, which wheelgap follows"
            )
            error = HeredocSyntaxError(f"{reason}, pass -p/-t instead")
            error.line = line_number
            error.reason = reason
            raise error
        return docs

    owner = 0  # the line of the instruction whose heredoc bodies are being read
    for number, line in enumerate(lines, 1):
        if heredocs:  # a body line: never an instruction, a comment or a continuation
            name, strip_tabs = heredocs[0]
            if (line.lstrip("\t") if strip_tabs else line) == name:
                heredocs.popleft()
            elif bodies is not None:
                bodies.setdefault(owner, []).append(line)
            continue
        # parser.go (linked above): isComment and isEmptyContinuationLine trim leading unicode.IsSpace (not \x1c-\x1f).
        stripped = line.lstrip(_GO_SPACES)
        if parts and (not stripped or stripped.startswith("#")):
            continue  # Docker skips blank and comment lines inside a continued instruction
        if not parts and stripped.startswith("#"):
            continue  # a comment never continues, even if it ends in the escape char
        if m := continued.search(line):
            if not parts:
                start = number
            parts.append(line[: m.start()])
            continue
        instruction = "".join([*parts, line])  # Docker joins continued lines with nothing in between
        # splitCommand: strings.TrimSpace, https://github.com/moby/buildkit/blob/cedaeca/frontend/dockerfile/parser/split_command.go
        owner = start if parts else number
        finish(instruction.strip(_GO_SPACES), joined=bool(parts), line_number=owner)
        heredocs = heredocs_in(instruction, owner)
        parts = []
    if parts:  # the file ended mid-continuation: Docker still reads what's there
        finish("".join(parts).strip(_GO_SPACES), joined=len(parts) > 1, line_number=start)
        heredocs = heredocs_in("".join(parts), start)
    if heredocs:
        raise DockerfileError(f"unterminated heredoc <<{heredocs[0][0]} (BuildKit rejects it)")
    return found, _global_arg_defaults(args_before_from, build_args)


def last_from(text: str) -> str:
    """The arguments of the last FROM instruction, with line continuations joined."""
    found = _from_lines(text)
    if not found:
        raise DockerfileError("no FROM line found")
    return found[-1]


def _unquote(value: str, args: str) -> str:
    """Strip single or double quotes as BuildKit does to flag values (parser/split_command.go, extractBuilderFlags).

    Backslash escapes (and `$` expansion) aren't modelled, so a value using them is an error, never a guess.
    """
    if "\\" in value or "`" in value:
        raise DockerfileError(f"FROM {args}: escapes in --platform aren't supported, pass -p/-t instead")
    out = []
    quote: str | None = None
    for ch in value:
        if quote is None:
            if ch in ('"', "'"):
                quote = ch
            else:
                out.append(ch)
        elif ch == quote:
            quote = None
        else:
            out.append(ch)
    if quote is not None:
        raise DockerfileError(f"FROM {args}: unterminated quote in --platform={value}")
    return "".join(out)


def _split_from(args: str) -> tuple[str, str | None, str | None]:
    """`[--platform=P] image [AS name]` -> (image, platform, stage name), rejecting what Docker rejects."""
    stripped = args.strip(" \t\v\f\r")
    words = re.split(r"[ \t\v\f\r]+", stripped) if stripped else []
    platform = None
    seen_platform = False
    while words and words[0].startswith("--"):
        flag = words.pop(0)
        if flag == "--":  # BuildKit drops it and stops reading flags
            break
        if flag == "--platform":
            raise DockerfileError(f"FROM {args}: --platform needs a value: use --platform=VALUE")
        if not flag.startswith("--platform="):
            raise DockerfileError(f"FROM {args}: unknown flag {flag!r}")
        if seen_platform:
            raise DockerfileError(f"FROM {args}: duplicate --platform flag")
        seen_platform = True
        # Quotes are stripped as Docker does; an empty value means the default platform, as in Docker.
        platform = _unquote(flag.split("=", 1)[1], args) or None
    if not words:
        raise DockerfileError(f"FROM {args}: no image")
    if len(words) == 1:
        return words[0], platform, None
    if len(words) == 3 and words[1].upper() == "AS":
        stage = words[2].lower()
        if not re.fullmatch(r"[a-z][a-z0-9-_.]*", stage):  # BuildKit's parseBuildStageName
            raise DockerfileError(f"FROM {args}: invalid stage name {words[2]!r}")
        return words[0], platform, stage
    raise DockerfileError(f"FROM {args}: expected 'IMAGE' or 'IMAGE AS NAME'")


def _split_from_as_written(args: str) -> str | None:
    """The stage name of a FROM whose build arguments aren't expanded, or None if it has none. A FROM that
    _split_from rejects only for its unexpanded `$` text has no name wheelgap can use, and is None too."""
    try:
        return _split_from(args)[2]
    except DockerfileError:
        return None


def _stage_chain(froms: list[tuple[int, str]], global_args: _GlobalArgs) -> list[int]:
    """The FROM lines of the stages the final image is made of, the base stage first: the final stage, the stage it
    is built FROM, and so on back to the stage built FROM an image. A stage is found by its name as _final_from
    finds it (the latest earlier `AS name`). A FROM in the chain with a build argument wheelgap can't expand is a
    DockerfileError when a named stage comes before it, since it may name that stage."""
    names: dict[str, int] = {}  # stage name -> index in froms
    parents: list[int | None] = []
    for index, (_, args) in enumerate(froms):
        try:
            expanded, unexpanded = _expand_build_args(args, global_args)[0], False
        except UnknownImageError:
            expanded, unexpanded = args, True
        image, _, stage = _split_from(expanded)
        parents.append(-1 if unexpanded and "$" in image and names else names.get(image))
        if stage:
            names[stage] = index
    chain: list[int] = []
    at: int | None = len(froms) - 1
    while at is not None:
        if parents[at] == -1:  # it may be any of the stages named before it
            line, args = froms[at]
            known = ", ".join(name for name, index in names.items() if index < at)
            raise DockerfileError(
                f"line {line}: FROM {_split_from(args)[0]} uses a build argument wheelgap can't expand, and it may "
                f"name an earlier stage ({known}): pass its value with --build-arg"
            )
        chain.append(froms[at][0])
        at = parents[at]
    return chain[::-1]


def parse_from(args: str) -> ImageTarget:
    """Parse `[--platform=P] image[:tag][@digest] [AS name]`."""
    image, platform, _ = _split_from(args)
    return parse_image(image, platform)


def final_image(text: str) -> tuple[str, str | None]:
    """The image the last stage is built on, and its platform.

    `FROM base AS runtime` builds on an earlier stage called `base`; that is followed back (through
    any chain of stages) to a real image. Like Docker, a stage keeps the platform of the stage it
    builds on: a `--platform` on `FROM base` doesn't change what `base` was built for.
    """
    image, platform, _ = final_from(text)
    return image, platform


def final_from(text: str) -> tuple[str, str | None, int]:
    """final_image, plus the line of the FROM instruction that names that image."""
    image, platform, number, _, _ = _final_from(text)
    return image, platform, number


def _final_from(
    text: str, build_args: Mapping[str, str] | None = None, *, as_116: bool = False
) -> tuple[str, str | None, int, dict[str, str], _GlobalArgs]:
    """final_from, plus the global ARG defaults that FROM used. Build arguments are expanded in every FROM, as
    Docker does, but one wheelgap can't expand is an error only in the FROM that names the final image: an
    earlier stage built `--platform=$BUILDPLATFORM` doesn't change the image the last stage runs on."""
    stages: dict[str, tuple[str, str | None, int, dict[str, str]]] = {}
    lines, global_args = _parse_froms(text, build_args, as_116=as_116)
    if not lines:
        raise DockerfileError("no FROM line found")
    errors: dict[int, UnknownImageError] = {}

    def split(number: int, args: str) -> tuple[str, str | None, str | None, dict[str, str]]:
        try:
            args, names = _expand_build_args(args, global_args)
        except UnknownImageError as e:
            errors[number] = e  # the arguments stay as written; parse_image rejects their `$` anyway
            names = []
        image, platform, stage = _split_from(args)
        return image, platform, stage, {name: global_args.defaults[name] for name in names}

    for number, args in lines[:-1]:
        image, platform, stage, used = split(number, args)
        if (base := stages.get(image)) is not None:  # AS names are lowercased, references aren't
            image, platform, number, base_used = base
            used = base_used | used  # an ARG naming the stage changes the image too
        if stage:
            stages[stage] = (image, platform, number, used)
    number, args = lines[-1]
    image, platform, _, used = split(number, args)
    if (base := stages.get(image)) is not None:
        image, platform, number, base_used = base
        used = base_used | used  # an ARG naming the stage changes the image too
    elif stages and not any(c in image for c in ":/@$") and image.lower() not in (*IMAGE_NAMES, "scratch"):
        known = ", ".join(stages)
        error = UnknownImageError(
            f"FROM {image}: not an earlier stage ({known}) or an official python image, pass -p/-t instead"
        )
        error.line = number
        raise error
    if number in errors:
        errors[number].line = number
        raise errors[number]
    return image, platform, number, used, global_args


def parse_image(image: str, platform: str | None = None) -> ImageTarget:
    if "$" in image or (platform and "$" in platform):
        raise UnknownImageError(f"{image}: build arguments are not supported, pass -p/-t instead")
    image = image.split("@", 1)[0]
    name, _, tag = image.rpartition(":") if ":" in image.rsplit("/", 1)[-1] else (image, "", "")
    # Docker requires a lowercase repository path. A registry host (the first part, if it has a dot or colon,
    # is localhost, or has capitals: splitDockerDomain) is kept exactly as written, so `Docker.IO` isn't Docker Hub.
    first, slash, path = name.partition("/")
    if not (slash and (any(c in first for c in ".:") or first == "localhost" or first != first.lower())):
        path = name
    if path != path.lower():
        raise DockerfileError(f"{image}: repository name must be lowercase, as Docker requires")
    if tag and not _DOCKER_TAG_RE.fullmatch(tag):
        raise DockerfileError(f"{image}: invalid tag {tag!r} (Docker allows only ASCII letters, digits, '_', '.', '-')")
    if image == "scratch":
        # BuildKit's empty image (emptyImageName in dockerfile2llb/convert.go): no Python but what a COPY brings,
        # which -p and -t can't stand in for, since nothing says there is one.
        raise DockerfileError(
            "FROM scratch: the image starts empty, so it has no Python but one a COPY brings, which wheelgap "
            "doesn't follow; -p/-t don't stand in for it"
        )
    if name not in IMAGE_NAMES and name != UV_IMAGE:
        raise UnknownImageError(
            f"{image}: only the official python images and Python-tagged Astral uv images are supported, "
            "pass -p/-t instead"
        )
    if name == UV_IMAGE:
        prefix = _UV_TAG_PREFIX_RE.match(tag)
        tag = tag[prefix.end() :] if prefix else ""
    m = _TAG_RE.match(tag)
    if not m:
        if name == UV_IMAGE:
            raise UnknownImageError(f"{image}: the tag must specify a Python version like python3.13-alpine")
        raise UnknownImageError(f"{image}: the tag must start with a Python version like 3.13")
    python = f"{m.group(1)}.{m.group(2)}"
    # An X.Y-rc tag stops being rebuilt once X.Y is released, so like a patch tag it can be on an older Debian than
    # its X.Y tag (see _MINOR_TAG_RE).
    rc = bool(m.group(3))
    minor_tag = bool(_MINOR_TAG_RE.match(tag)) and not rc
    rc_release = False  # the Debian release came from RC_DEBIAN, whose images kept every arch they were built for
    # The patch release a tag names (3.9.1-slim, 3.15.0a1), kept as written; X.Y, X.Y-rc and X.YrcN name none.
    patch = f"{python}{m.group('patch')}{m.group('pre') or ''}" if m.group("patch") else None
    variant = m.group("variant").split("-") if m.group("variant") else []  # case-sensitive: -SLIM doesn't exist

    release = None
    if alpine := next((part for part in variant if part.startswith("alpine")), None):
        family, glibc, musl = "musl", None, ALPINE_MUSL
        if (m := _ALPINE_RE.match(alpine)) and (int(m.group(1)), int(m.group(2))) <= (3, 12):
            musl = "1.1"
    elif any(part in WINDOWS_VARIANTS for part in variant):
        if platform:
            raise DockerfileError(f"{image}: --platform is not supported for Windows images")
        return ImageTarget(python, "win-amd64", python_patch=patch, image=image)
    else:
        family, musl = "linux", None
        unknown = [part for part in variant if part not in DEBIAN_GLIBC and part != "slim"]
        if unknown:
            raise UnknownImageError(f"{image}: unknown image variant '{'-'.join(unknown)}'")
        release = next((part for part in variant if part in DEBIAN_GLIBC), None)
        if release is None and name in IMAGE_NAMES and minor_tag:
            release = UNTAGGED_DEBIAN.get(python)
        elif release is None and name in IMAGE_NAMES and rc:
            if python in RC_DEBIAN:
                release, rc_release = RC_DEBIAN[python], True
            elif (int(m.group(1)), int(m.group(2))) < (3, 10):
                raise UnknownImageError(
                    f"{image} is on a Debian release older than bullseye: pass -t and --glibc instead"
                )
        glibc = DEBIAN_GLIBC.get(release) if release else None

    arch = "x86_64"
    if platform:
        if platform.lower() not in ARCHES:
            raise UnknownImageError(f"--platform={platform}: only {', '.join(ARCHES)} are supported")
        arch = ARCHES[platform.lower()]
        if name == UV_IMAGE and arch not in UV_ARCHES:
            raise DockerfileError(f"{image}: Astral's uv images are only published for linux/amd64 and linux/arm64")
        if name in IMAGE_NAMES and release in DEBIAN_ARCHES:
            # An X.Y-rc tag may be live or long stale, so it gets only the arches both kinds are published for.
            frozen = not _MINOR_TAG_RE.match(tag) or (python, release) in OLD_DEBIAN_TAGS or rc_release
            if arch not in (OLD_DEBIAN_ARCHES if frozen else DEBIAN_ARCHES[release]):
                if UNTAGGED_DEBIAN.get(python) == "trixie":
                    hint = f" ({python}-trixie is)"  # the X.Y tag: a patch tag has no trixie twin
                elif (python, "bookworm") in OLD_DEBIAN_TAGS and arch in OLD_DEBIAN_ARCHES:
                    hint = f" ({python}-bookworm is)"
                else:
                    hint = ""
                if rc and arch in OLD_DEBIAN_ARCHES:  # 3.14-rc-bookworm has s390x, 3.15-rc-bookworm doesn't
                    raise DockerfileError(
                        f"{image} may not be published for {platform}: older -rc builds have it, newer ones don't{hint}"
                    )
                raise DockerfileError(f"{image} isn't published for {platform}{hint}")
    return ImageTarget(python, f"{family}-{arch}", glibc, musl, python_patch=patch, image=image)


def read_dockerfile(path: Path, build_args: Mapping[str, str] | None = None) -> ImageTarget:
    """The image of the Dockerfile's final stage. build_args are `--build-arg NAME=VALUE` values, read as Docker
    reads them: one replaces the default of the global ARG it names (or gives it a value), and one no global ARG
    declares is left out of FROM (ImageTarget.undeclared_args)."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as e:
        byte = f"0x{e.object[e.start]:02x}"
        raise DockerfileError(f"{path}: not UTF-8 (byte {byte} at offset {e.start}), pass -p/-t instead") from None
    number = None
    try:
        image, platform, number, used, global_args = _final_from(text, build_args)
        target = parse_image(image, platform)
    except HeredocSyntaxError as e:  # raised before any FROM is chosen, so it names its own line
        located = HeredocSyntaxError(f"{path}:{e.line}: {e}")
        located.line = e.line
        located.reason = e.reason
        # -p and -t stand in only for how the heredoc is read. Read the file again as docker/dockerfile 1.16 does,
        # for the final image's tag (the Alpine (musl) note) and an error in the image that reading names.
        try:
            image, platform, number, _, _ = _final_from(text, build_args, as_116=True)
        except DockerfileError:
            # An unknown stage, or an error in reading the instructions (an unterminated heredoc): the old frontend
            # may read those lines another way (`RUN echo hi << EOF` under 1.4 has no heredoc), so the refusal stands.
            raise located from None
        located.image = image
        try:
            parse_image(image, platform)
        except UnknownImageError:
            pass
        except DockerfileError as plain:
            # FROM scratch: a heredoc body seldom holds a FROM, so the old frontend almost surely ends there too.
            where = f"{path}:{number}" if str(plain).startswith("FROM scratch") else path
            raise DockerfileError(f"{where}: {plain}") from None
        raise located from None
    except UnknownImageError as e:
        error = UnknownImageError(f"{path}: {e}")
        error.line = e.line if e.line is not None else number
        error.image = image if number is not None else None
        raise error from None
    except DockerfileError as e:
        where = f"{path}:{number}" if number is not None and str(e).startswith("FROM scratch") else path
        raise DockerfileError(f"{where}: {e}") from None
    given = frozenset(name for name in used if name in (build_args or {}))
    undeclared = tuple(name for name in build_args or {} if name not in global_args.declared)
    return replace(target, build_args=tuple(used.items()), given_args=given, undeclared_args=undeclared)


# --dockerfile-inputs: the requirements files the final stage installs, read from a strict subset of instructions
# (see dockerfile_requirements). Anything else that may change what pip installs is an error naming its line.
_PLAIN_ARGS_RE = re.compile(r"[A-Za-z0-9_./:=, \t-]*", re.ASCII)  # no quotes, $, escapes, globs, # or shell operators
_PIP_RE = re.compile(r"pip(?:3(?:\.\d+)?)?", re.ASCII)
_PYTHON_RE = re.compile(r"python(?:3(?:\.\d+)?)?", re.ASCII)
_UV_IMAGE_RE = re.compile(r"ghcr\.io/astral-sh/uv(?::[\w][\w.-]*)?(?:@sha256:[0-9a-f]{64})?", re.ASCII)
_UV_CONFIG_NAMES = ("uv.toml", "pyproject.toml")
_COPY_FLAG_RE = re.compile(r"--(?:chown=[\w.:-]+|chmod=[0-7]{3,4}|link)", re.ASCII)
_PLAIN = "no quotes, variables, escapes, globs, comments or shell operators"
_PIP_CONFIG = ("/etc/pip.conf", "/etc/xdg/pip/", "/root/.config/pip/", "/root/.pip/")
_PIP_CONFIG_NAMES = ("pip.conf", "pip.ini")


@dataclass(frozen=True)
class _Copy:
    line: int
    sources: tuple[tuple[str, Path, bool], ...]  # (path in the build context, path on disk, is a folder)
    dest: str  # absolute and normalised
    into: bool  # the sources land inside dest: a / at its end, several sources, a folder, or dest a known folder
    error: str | None = None  # why wheelgap can't tell what this instruction puts in the image
    uv_binaries: tuple[str, ...] = ()
    # COPY --from=STAGE-OR-IMAGE: what it names, and the paths it copies from there. wheelgap doesn't follow these:
    # nothing under `dest` is read afterwards, and what the files are is only said in a note or a warning.
    foreign: str | None = None
    foreign_paths: tuple[str, ...] = ()


def _add_dir(dirs: set[str], folder: str) -> None:
    while folder not in dirs:
        dirs.add(folder)
        folder = posixpath.dirname(folder)


def _folder_ignored(rel: str, host: Path, context: Path, ignore_rules: tuple[dockerignore.Rule, ...]) -> str | None:
    """Return the ignore rule that leaves a copied folder wholly out of the build context, if any."""
    if not (rule := dockerignore.ignored(rel, ignore_rules)):
        return None
    if dockerignore.pruned(rel, ignore_rules):
        return rule
    for dirpath, dirnames, filenames in os.walk(host):
        rel_dir = Path(dirpath).relative_to(context).as_posix()
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        if any(not dockerignore.ignored(f"{prefix}{filename}", ignore_rules) for filename in filenames):
            return None
        kept: list[str] = []
        for dirname in dirnames:
            entry_rel = f"{prefix}{dirname}"
            if not dockerignore.ignored(entry_rel, ignore_rules):
                return None
            if not dockerignore.pruned(entry_rel, ignore_rules):
                kept.append(dirname)
        dirnames[:] = kept
    return rule


def _exact_case_path(base: Path, rel: str) -> tuple[Path | None, str | None]:
    """Resolve `rel` under `base` matching each path component's exact case via `os.listdir()`.

    Returns `(path, None)` when every component matches an entry's exact name, `(None, actual_rel)` when a path
    differs only in case, or `(None, None)` when no entry matches.
    """
    if rel in ("", "."):
        return (base, None) if base.exists() else (None, None)
    current = base
    actual_parts: list[str] = []
    case_differs = False
    for part in rel.split("/"):
        if part in ("", "."):
            continue
        try:
            entries = os.listdir(current)
        except OSError:
            return None, None
        if part in entries:
            current = current / part
            actual_parts.append(part)
            continue
        folded = part.casefold()
        match = next((entry for entry in sorted(entries) if entry.casefold() == folded), None)
        if match is None:
            return None, None
        case_differs = True
        current = current / match
        actual_parts.append(match)
    if case_differs:
        return None, "/".join(actual_parts)
    return current, None


def _read_copy(
    number: int,
    args: str,
    workdir: str | None,
    dirs: set[str],
    context: Path,
    context_label: str = "the Dockerfile's folder",
    ignore_rules: tuple[dockerignore.Rule, ...] = (),
) -> _Copy:
    def unread(error: str) -> _Copy:
        return _Copy(number, (), "", False, error)

    if args.startswith("--from=") and len(args.split()) >= 2:
        source, *names, dest = args.split()
        if (
            _UV_IMAGE_RE.fullmatch(source.removeprefix("--from="))
            and names in (["/uv"], ["/uv", "/uvx"])
            and dest.endswith("/")
            and _PLAIN_ARGS_RE.fullmatch(dest)
            and (dest.startswith("/") or workdir is not None)
        ):
            target = posixpath.normpath(posixpath.join(workdir or "/", dest))
            _add_dir(dirs, target)
            return _Copy(number, (), target, True, uv_binaries=tuple(name[1:] for name in names))
    if args.lstrip().startswith("[") or not _PLAIN_ARGS_RE.fullmatch(args):
        return unread(f"only a plain `COPY SRC... DEST` is read by --dockerfile-inputs ({_PLAIN}, no JSON form)")
    words = args.split()
    foreign = None
    while words and words[0].startswith("--"):
        flag = words.pop(0)
        if flag.startswith("--from=") and foreign is None and len(flag) > len("--from="):
            foreign = flag.removeprefix("--from=")
        elif not _COPY_FLAG_RE.fullmatch(flag):
            return unread(
                f"COPY {flag} isn't read by --dockerfile-inputs (only --from, --chown, --chmod and --link are)"
            )
    if len(words) < 2:
        return unread("COPY needs a source and a destination")
    *names, dest = words
    if foreign is not None:
        # The files of another stage or image. Where they land is known; what they are isn't.
        if not dest.startswith("/") and workdir is None:
            return unread(f"COPY to {dest}: a relative destination needs a WORKDIR with an absolute path before it")
        target = posixpath.normpath(posixpath.join(workdir or "/", dest))
        return _Copy(number, (), target, True, foreign=foreign, foreign_paths=tuple(names))
    sources = []
    root = context.resolve()
    for name in names:
        rel = posixpath.normpath(name)
        if name.startswith("/") or rel == ".." or rel.startswith("../"):
            return unread(f"COPY {name}: only paths inside the build context ({context_label}) are read")
        host = context / rel
        if not host.exists():
            return unread(f"COPY {name}: not found in the build context ({context_label})")
        exact, actual = _exact_case_path(context, rel)
        if exact is None:
            if actual is not None:
                return unread(
                    f"COPY {name}: not found in the build context "
                    f"(it has {actual}, and a Linux image build tells the two apart)"
                )
            return unread(f"COPY {name}: not found in the build context ({context_label})")
        if not host.resolve().is_relative_to(root):
            return unread(f"COPY {name}: a symlink out of the build context isn't read by --dockerfile-inputs")
        # A link is matched against the ignore rules by its own name, and what it points to by its: the rules may
        # leave the target out of the build context, so the link dangles in the image.
        if ignore_rules and (link := _symlink_below(host, context)) is not None:
            return unread(
                f"COPY {name}: {link.as_posix()} is a symlink, which --dockerfile-inputs doesn't read "
                "when an ignore file has rules"
            )
        is_dir = host.is_dir()
        if is_dir:
            if rule := _folder_ignored(rel, host, context, ignore_rules):
                return unread(f"COPY {name}: excluded from the build context by {rule}")
        elif rule := dockerignore.ignored(rel, ignore_rules):
            return unread(f"COPY {name}: excluded from the build context by {rule}")
        sources.append((rel, host, is_dir))
    if dest.startswith("/"):
        target = posixpath.normpath(dest)
    elif workdir is None:
        return unread(f"COPY to {dest}: a relative destination needs a WORKDIR with an absolute path before it")
    else:
        target = posixpath.normpath(posixpath.join(workdir, dest))
    into = dest.endswith("/") or len(sources) > 1 or any(is_dir for _, _, is_dir in sources) or target in dirs
    if into:
        _add_dir(dirs, target)
    return _Copy(number, tuple(sources), target, into)


def _copied_file(
    copy: _Copy,
    target: str,
    context: Path,
    ignore_rules: tuple[dockerignore.Rule, ...],
    ignored_is_absent: bool = False,
) -> Path | None:
    """The file in the build context `copy` puts at `target` in the image, or None if it puts none there. With
    `ignored_is_absent`, an ignore rule that leaves an entry out of a copied folder means no file lands, not an
    error."""
    if any(target == posixpath.join(copy.dest, binary) for binary in copy.uv_binaries):
        raise DockerfileError(f"line {copy.line}: {target} is a uv binary from another image, not a requirements file")
    root = context.resolve()
    for rel, host, is_dir in reversed(copy.sources):  # a later source overwrites an earlier one
        if not is_dir:
            if copy.into and target == posixpath.join(copy.dest, posixpath.basename(rel)):
                return host
            if not copy.into and target == copy.dest:
                return host
            if not copy.into and target == posixpath.join(copy.dest, posixpath.basename(rel)):
                raise DockerfileError(
                    f"line {copy.line}: can't tell whether {copy.dest} is a folder in the image: "
                    f"end the destination with / (or set WORKDIR {copy.dest} first)"
                )
        elif target.startswith(copy.dest.rstrip("/") + "/"):
            found, _ = _exact_case_path(host, posixpath.relpath(target, copy.dest))
            if found is None:
                continue
            if os.path.lexists(found) and (found.is_symlink() or not found.resolve().is_relative_to(root)):
                raise DockerfileError(
                    f"line {copy.line}: {found.relative_to(context)} is a symlink, "
                    "which --dockerfile-inputs doesn't read"
                )
            if found.is_file():
                # A folder COPY keeps a linked folder as a link, and the rules may leave out what it points to.
                if ignore_rules and (link := _symlink_below(found, context)) is not None:
                    raise DockerfileError(
                        f"line {copy.line}: {link.as_posix()} is a symlink, which --dockerfile-inputs doesn't read "
                        "when an ignore file has rules"
                    )
                relative = found.relative_to(context).as_posix()
                if rule := dockerignore.ignored(relative, ignore_rules):
                    if ignored_is_absent:
                        continue
                    raise DockerfileError(
                        f"line {copy.line}: COPY {rel}: {relative} is excluded from the build context by {rule}"
                    )
                return found
    return None


# The folders pip reads a config file from, every folder above them (a home folder can be anywhere under /home), and
# the image Python's prefix (pip reads `sys.prefix/pip.conf`): a command that writes one of these folders whole, or a
# mount over one, or a folder copied there from another stage or image, may put a pip config file in place.
_CONFIG_PARENTS = (
    "/",
    "/etc",
    "/etc/xdg",
    "/etc/xdg/pip",
    "/root",
    "/root/.config",
    "/root/.config/pip",
    "/root/.pip",
    "/home",
    "/usr",
    "/usr/local",
)
# Words in a path that say Python packages may be in what a COPY --from brings: the answer then gets a warning.
_PACKAGE_PATH_WORDS = ("site-packages", "dist-packages", "venv", "virtualenv", "conda", "python", ".local", "wheel")
_PACKAGE_PATH_ROOTS = ("/", "/usr", "/usr/local", "/usr/lib", "/opt", "/root", "/home", "/install", "/app", "/srv")


# Where the image's Python and pip, and the packages it imports first, live: a COPY --from into (or over) one of these
# before an install may change the pip and Python it runs, which stops it. /root/.local and home folders hold the user
# site-packages, which come before the image's own on sys.path.
_PYTHON_HOMES = ("/usr/local/bin", "/usr/bin", "/bin", "/root/.local", "/home")
_PYTHON_LIBS = ("/usr/local/lib", "/usr/lib", "/lib")


# Modules `python -m pip` may import, which a file or folder of that name in the working folder (first on sys.path)
# would replace: the standard library's, pip's own and the start-up hooks.
_PIP_IMPORTS = frozenset(sys.stdlib_module_names) | {"pip", "setuptools", "pkg_resources", "_distutils_hack"}


def _importable(name: str) -> bool:
    """Whether a name in the working folder may be imported by `python -m pip` in place of the real module: in any
    form Python imports, NAME.py, .pyc (a lone .pyc is imported; one only in __pycache__ isn't), .pyw, .so or .pyd
    with or without an ABI tag (NAME.cpython-313-x86_64-linux-gnu.so), or a package folder NAME."""
    return name.split(".")[0] in _PIP_IMPORTS or name.endswith(".pth")


def _over_image_python(dest: str) -> bool:
    """Whether a COPY --from to `dest` may put another pip or Python in place of the image's: a bin folder, a user
    site-packages, or a lib folder's Python (`/usr/local/lib/python3.13`, `libpython3.13.so`) or the lib folder
    whole, not a lib folder's other entries (`/usr/local/lib/node_modules`)."""
    return (
        _within(dest, _PYTHON_HOMES)
        or any(folder == dest or folder.startswith(dest.rstrip("/") + "/") for folder in _PYTHON_LIBS)
        or re.search(r"/lib/(?:lib)?python", dest) is not None
    )


# What a path with Python in it looks like: a COPY --from with one is never only a note.
_PYTHON_PATH_WORDS = (*_PACKAGE_PATH_WORDS, "pip", "lib", ".whl", ".egg", ".pth", ".py")


def _may_hold_packages(copy: _Copy) -> bool:
    """Whether a COPY --from may bring installed Python packages (an environment built in another stage): every
    one does, unless it copies a single path that doesn't look like Python, and that is a file (it has a suffix) or
    lands in a bin folder (`COPY --from=node /usr/local/bin/node /usr/local/bin/`). Telling a folder from a file
    isn't possible from the Dockerfile, and a folder may be anything."""
    if len(copy.foreign_paths) != 1:
        return True
    source = posixpath.normpath(copy.foreign_paths[0])
    if any(word in path.lower() for path in (source, copy.dest) for word in _PYTHON_PATH_WORDS):
        return True
    into_bin = copy.dest in _BIN_DIRS or posixpath.dirname(copy.dest) in _BIN_DIRS or copy.dest.endswith("/bin")
    return not (into_bin or "." in posixpath.basename(source).lstrip("."))


def _copies_config(
    copy: _Copy,
    names: tuple[str, ...],
    context: Path,
    ignore_rules: tuple[dockerignore.Rule, ...] = (),
) -> bool:
    """Whether COPY can put an installer configuration file anywhere in the image."""
    if copy.foreign is not None:
        paths = (*copy.foreign_paths, copy.dest)
        return (
            any(_names_config(path) or posixpath.basename(path).lower() in names for path in paths)
            or copy.dest in _CONFIG_PARENTS
            or copy.dest.startswith("/home")
            or "/.config" in copy.dest
        )
    for rel, host, is_dir in copy.sources:
        if is_dir:
            for dirpath, dirnames, filenames in os.walk(host):
                if not ignore_rules:
                    if any(name.lower() in names for name in (*dirnames, *filenames)):
                        return True
                    continue
                rel_dir = Path(dirpath).relative_to(context).as_posix()
                prefix = "" if rel_dir == "." else f"{rel_dir}/"
                if any(
                    name.lower() in names and not dockerignore.ignored(f"{prefix}{name}", ignore_rules)
                    for name in filenames
                ):
                    return True
                kept: list[str] = []
                for dirname in dirnames:
                    entry_rel = f"{prefix}{dirname}"
                    if dirname.lower() in names and not dockerignore.ignored(entry_rel, ignore_rules):
                        return True
                    if not dockerignore.pruned(entry_rel, ignore_rules):
                        kept.append(dirname)
                dirnames[:] = kept
        # Not knowing whether dest is a folder in the image, either name may be the one the file gets.
        elif any(posixpath.basename(name).lower() in names for name in (rel, copy.dest)):
            return True
    return names == _PIP_CONFIG_NAMES and (copy.dest + "/").startswith(_PIP_CONFIG)


def _uv_config_files(
    copy: _Copy, context: Path, ignore_rules: tuple[dockerignore.Rule, ...]
) -> list[tuple[str, str, Path, bool]]:
    """Each uv.toml or pyproject.toml a COPY brings into the image, as (how to name it: its path in the build context,
    the name it lands with, its path on disk, whether the image gets it as a symlink). Docker copies a link inside a
    copied folder as a link, which resolves in the image, not in the build context."""
    found: list[tuple[str, str, Path, bool]] = []
    for rel, host, is_dir in copy.sources:
        if is_dir:
            for dirpath, dirnames, filenames in os.walk(host):
                rel_dir = Path(dirpath).relative_to(context).as_posix()
                prefix = "" if rel_dir == "." else f"{rel_dir}/"
                for name in sorted((*dirnames, *filenames)):
                    entry = Path(dirpath) / name
                    if name.lower() in _UV_CONFIG_NAMES and not dockerignore.ignored(f"{prefix}{name}", ignore_rules):
                        found.append((f"{prefix}{name}", name, entry, entry.is_symlink()))
                dirnames[:] = [d for d in sorted(dirnames) if not dockerignore.pruned(f"{prefix}{d}", ignore_rules)]
        else:
            # Into a folder the file keeps its name; otherwise, not knowing whether dest is a folder in the image,
            # either name may be the one the file gets.
            lands = [posixpath.basename(rel)] if copy.into else [posixpath.basename(copy.dest), posixpath.basename(rel)]
            if landed := next((n for n in lands if n.lower() in _UV_CONFIG_NAMES), None):
                shown = rel if posixpath.basename(rel) == landed else f"{rel} as {landed}"
                found.append((shown, landed, host, False))
    return found


def _copied_name(
    copies: list[_Copy],
    names: tuple[str, ...],
    folder: Callable[[str], bool],
    ignore_rules: tuple[dockerignore.Rule, ...],
) -> int | None:
    """The line of a COPY that puts a file or folder called one of `names` into an image folder `folder` accepts, or
    None.

    A file source lands at dest, or at dest/its own name when dest is (or may be) a folder in the image. A folder's
    contents land in dest, so a name lands when dest itself is the name or an entry of the copied tree is.
    .dockerignore rules match paths from the build context's root, as BuildKit reads them."""
    for copy in copies:
        if copy.error or copy.foreign is not None:
            continue
        dest = posixpath.normpath(copy.dest)
        for rel, host, is_dir in copy.sources:
            if is_dir:
                if posixpath.basename(dest) in names and folder(posixpath.dirname(dest)):
                    return copy.line
                base = "" if rel in (".", "") else f"{rel.rstrip('/')}/"
                for dirpath, dirnames, filenames in os.walk(host):
                    rel_dir = Path(dirpath).relative_to(host).as_posix()
                    prefix = base if rel_dir == "." else f"{base}{rel_dir}/"
                    landing = dest if rel_dir == "." else posixpath.normpath(posixpath.join(dest, rel_dir))
                    if folder(landing) and any(
                        entry in names and not dockerignore.ignored(f"{prefix}{entry}", ignore_rules)
                        for entry in (*filenames, *dirnames)
                    ):
                        return copy.line
                    dirnames[:] = [d for d in dirnames if not dockerignore.pruned(f"{prefix}{d}", ignore_rules)]
            else:
                landed = [posixpath.join(dest, posixpath.basename(rel))] if copy.into else []
                if not copy.into:  # dest may be a folder in the image: either name may be the one the file gets
                    landed += [dest, posixpath.join(dest, posixpath.basename(rel))]
                if any(
                    posixpath.basename(path) in names and folder(posixpath.dirname(path)) for path in landed
                ) and not dockerignore.ignored(rel, ignore_rules):
                    return copy.line
    return None


def _uv_config_reason(path: Path, name: str, shown: str, command: str = "uv pip install") -> str | None:
    """Why the uv.toml or pyproject.toml `path` (landing as `name` in the image, `shown` in the message) makes
    `command` unreadable: any key under a pyproject.toml's [tool.uv] table (uv reads settings from it) or a
    non-empty uv.toml. None when uv reads nothing from the file."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        return f"{shown}, which isn't UTF-8"
    except OSError:
        return f"{shown}, which can't be read"
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return f"{shown}, which isn't valid TOML: {exc}"
    if name.lower() == "uv.toml":
        return f"{shown}, which uv reads for {command}" if data else None
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    return f"{shown}, whose [tool.uv] table uv reads for {command}" if uv else None


def _copies_uv_config(
    copy: _Copy, context: Path, ignore_rules: tuple[dockerignore.Rule, ...], command: str = "uv pip install"
) -> str | None:
    """Why `command` after `copy` can't be read, or None when it brings no uv settings."""
    if copy.foreign is not None:
        advice = (
            ": run uv pip install before this COPY"
            if command == "uv pip install"
            else ": copy it from the build context, as uv.lock and pyproject.toml are"
        )
        return (
            f"COPY --from={copy.foreign} may bring a uv.toml or pyproject.toml, which uv reads settings from, and "
            f"--dockerfile-inputs doesn't follow files copied from another stage or image{advice}"
        )
    for shown, name, host, link in _uv_config_files(copy, context, ignore_rules):
        why = (
            f"{shown}, a symlink, which --dockerfile-inputs doesn't read through"
            if link
            else _uv_config_reason(host, name, shown, command)
        )
        if why:
            if command == "uv pip install":
                return (
                    f"this COPY brings {why}: copy the requirements file alone and run uv pip install before this COPY"
                )
            return f"this COPY brings {why}, and `uv sync` needs it: run it without the uv settings"
    return None


# Folders of the base image's own file tree, whose contents a Dockerfile doesn't show.
_IMAGE_FOLDERS = frozenset(
    "bin boot dev etc home lib lib32 lib64 libx32 media mnt opt proc root run sbin srv sys tmp usr var".split()
)


# What `/` of an official python image holds (Debian's and Alpine's root folders, with every arch's lib folders):
# the names an unquoted glob run there can match. A superset only makes more globs stop.
_OFFICIAL_ROOT = (
    "bin boot dev etc home lib lib32 lib64 libx32 media mnt opt proc root run sbin srv sys tmp usr var .dockerenv"
).split()


def _names_in_folder(copies: list[_Copy], dirs: set[str], folder: str) -> list[tuple[str, int | None]]:
    """(name, the COPY line or None for a WORKDIR) of every entry the instructions so far may put directly in
    `folder` of the image: what each COPY from the build context brings there (a folder's entries listed on disk,
    whatever the ignore rules leave out), and the folders WORKDIR and COPY made below it."""
    names: list[tuple[str, int | None]] = []
    for path in dirs:
        if path.startswith(folder.rstrip("/") + "/"):
            names.append((path[len(folder.rstrip("/")) + 1 :].split("/")[0], None))
    for copy in copies:
        if copy.error:
            continue
        names += [(binary, copy.line) for binary in copy.uv_binaries if copy.dest == folder]
        for rel, host, is_dir in copy.sources:
            landed = posixpath.join(copy.dest, posixpath.basename(rel)) if copy.into else copy.dest
            if is_dir:
                landed = copy.dest  # a folder's contents land in dest
                inside = (
                    posixpath.relpath(folder, landed) if (folder + "/").startswith(landed.rstrip("/") + "/") else None
                )
                if inside is not None and (host / inside).is_dir():
                    names += [(entry, copy.line) for entry in os.listdir(host / inside)]
                    continue
            if landed.startswith(folder.rstrip("/") + "/"):
                names.append((landed[len(folder.rstrip("/")) + 1 :].split("/")[0], copy.line))
    return names


def _unresolved(text: str) -> bool:
    """Whether a word is a path wheelgap can't resolve: a variable or a command substitution anywhere in it (as
    written, since the word isn't exact), or a leading tilde."""
    return "$" in text or "`" in text or text.startswith("~")


def _may_carry_package_json(
    copies: list[_Copy],
    dirs: set[str],
    folder: str,
    mentions: list[tuple[int, str, str | None]],
    created: list[tuple[int, str, str | None]],
) -> bool:
    """Whether a package.json may be in `folder` of the image: an entry the COPY instructions so far may put there
    (_names_in_folder), an earlier command that wheelgap doesn't read and that may write the folder, a parent of it
    or a package.json (`mentions`, with the folder each ran in), a mkdir, touch, ln or install that names its
    package.json (`created`: a mkdir of the folder itself adds no file), or one wheelgap can't list — an unreadable
    COPY or ADD, or a COPY --from whose tree reaches it. npm runs the scripts of a project's workspaces and file:
    dependencies for a named install too, so a local `npm install X` is only a plain program while no package.json
    can be in its working folder yet."""
    if any(name == "package.json" for name, _ in _names_in_folder(copies, dirs, folder)):
        return True
    target = posixpath.join(folder, "package.json")
    for _, text, cwd in mentions:
        if posixpath.basename(text.rstrip("/")) == "package.json" or _unresolved(text):
            return True  # a package.json by name (a download's URL too), or a path wheelgap can't resolve
        if text.startswith("--"):
            # An option names a path only with its value attached: `--target-directory=/srv/web`.
            texts = [text.partition("=")[2]] if "=" in text else []
        elif text.startswith("-"):
            # `-t/srv/web`, `-t.`, `-tdeps/web`: the value after the letter, or (in a cluster such as `-rt/srv`)
            # from its first slash. A relative one counts only in a known folder, so `-rf` there costs a needless
            # check, never a warning in every RUN whose folder isn't known.
            texts = [text[2:]] if cwd is not None else []
            texts += [text[text.index("/") :]] if "/" in text[2:] else []
        else:
            texts = [text]
        for each in texts:
            if not each or each.startswith("-") or "://" in each:
                continue  # an option, or a URL: not a path in the image
            if cwd is None and not each.startswith("/"):
                return True  # a relative name in a folder wheelgap doesn't know
            path = posixpath.normpath(posixpath.join(cwd or "/", each))
            if fnmatch.fnmatchcase(folder, path) or fnmatch.fnmatchcase(target, path):
                return True
            if folder.startswith(path.rstrip("/") + "/"):
                return True
    for _, text, cwd in created:
        if _unresolved(text) or (cwd is None and not text.startswith("/")):
            return True
        if fnmatch.fnmatchcase(target, posixpath.normpath(posixpath.join(cwd or "/", text))):
            return True
    for copy in copies:
        if copy.error:
            return True  # ADD or a COPY that isn't read: what it puts in the image isn't known
        if copy.foreign is not None and (target == copy.dest or target.startswith(copy.dest.rstrip("/") + "/")):
            return True  # COPY --from lands unknown files in dest's tree
    return False


def _requirement_includes(host: Path, number: int) -> list[tuple[bool, str]]:
    """The files a requirements or constraints file includes with -r or -c, as (whether it's a -c, the path as
    written), found on the same lines and with the same reader (`_line_include`) as `_read_requirements` in
    sources.py, which reads the file afterwards.
    An include wheelgap can't follow from the image back to the build context is a DockerfileError: a URL, a
    variable, an absolute path (pip reads it in the image; the reader would read that path on this machine), an
    abbreviated option, or one on a line with an editable."""
    includes = []
    for raw in _join_continued_lines(host.read_text(encoding="utf-8-sig")):
        line = _COMMENT_RE.split(raw, 1)[0].strip()
        if not line.startswith("-"):
            continue
        try:
            tokens = shlex.split(line)  # as pip reads a line of options
        except ValueError:
            raise DockerfileError(f"line {number}: {host.name}: pip can't split this line: {line}") from None
        try:
            include = _line_include(tokens, host.name)
        except SourceError as e:  # names the file itself
            raise DockerfileError(f"line {number}: {e}") from None
        if any(_abbreviated_include(token) for token in tokens) or (
            include is None and any(token.startswith(("-r", "-c", "--requirement", "--constraint")) for token in tokens)
        ):
            raise DockerfileError(f"line {number}: {host.name} has an unreadable -r or -c: {line}")
        if include is None:
            continue
        name = include[1]
        if name.startswith("/"):
            raise DockerfileError(
                f"line {number}: {host.name} includes {name} by an absolute path, which --dockerfile-inputs "
                "doesn't read: write it relative to the file"
            )
        if any(text in name for text in (":", "${", "\\")):
            raise DockerfileError(f"line {number}: {host.name} has a non-local include: {name}")
        parts = name.split("/")
        if any(part == ".." and parts[i - 1] != ".." for i, part in enumerate(parts) if i):
            # pip opens `sub/../base.txt` through `sub`, which the image may not have.
            raise DockerfileError(f"line {number}: {host.name} has an include with .. after a folder name: {name}")
        if any(token.startswith(("-r=", "-c=")) for token in tokens):
            raise DockerfileError(f"line {number}: {host.name} has an unreadable -r or -c: {line}")
        includes.append((include[0], name))
    return includes


def _copied_file_or_none(
    copies: list[_Copy],
    target: str,
    context: Path,
    number: int,
    ignore_rules: tuple[dockerignore.Rule, ...],
    *,
    ignored_is_absent: bool = False,
) -> Path | None:
    """What `_find_copied_file` returns, or None when no COPY puts a file at `target`. With `ignored_is_absent`,
    an ignore rule that leaves a file out of a copied folder means the image has no file there, not an error."""
    for copy in reversed(copies):
        if copy.error:
            raise DockerfileError(f"line {copy.line}: {copy.error}")
        if copy.foreign is not None and not copy.uv_binaries and (target + "/").startswith(copy.dest.rstrip("/") + "/"):
            raise DockerfileError(
                f"line {number}: {target} may come from the COPY --from={copy.foreign} on line {copy.line}, and "
                "--dockerfile-inputs doesn't follow files copied from another stage or image"
            )
        if (host := _copied_file(copy, target, context, ignore_rules, ignored_is_absent)) is not None:
            return host
    return None


def _find_copied_file(
    copies: list[_Copy], target: str, context: Path, number: int, ignore_rules: tuple[dockerignore.Rule, ...]
) -> Path:
    """The file in the build context that the COPY instructions in `copies` leave at `target` in the image: the last
    one that puts a file there wins, as in the build. A file the ignore rules leave out of the build context is a
    DockerfileError (`_copied_file`), so nothing the image doesn't have is returned."""
    if (host := _copied_file_or_none(copies, target, context, number, ignore_rules)) is not None:
        return host
    raise DockerfileError(f"line {number}: {target} isn't copied from the build context by a COPY before this line")


def _symlink_below(host: Path, context: Path) -> Path | None:
    """The outermost part of `host` below the build context that is a symlink, relative to the context. The context
    folder itself may be one: Docker and wheelgap both read through it."""
    relative = host.relative_to(context)
    for part in reversed([relative, *relative.parents][:-1]):
        if (context / part).is_symlink():
            return part
    return None


def _check_includes(
    host: Path,
    target: str,
    copies: list[_Copy],
    context: Path,
    number: int,
    ignore_rules: tuple[dockerignore.Rule, ...],
    *,
    uv: bool = False,
    constraints_file: bool = False,
) -> tuple[Path, ...]:
    """The files that `host` (at `target` in the image) includes with -r or -c, at every depth, each checked to be the
    file the image has where pip looks for it. pip resolves an include beside the including file in the image;
    `_read_requirements` resolves it beside the file in the build context. So each include is followed in the image
    (`_find_copied_file`) and must come back to that same file in the context: one that isn't copied, or where a
    COPY puts another file, or that the ignore rules leave out of the build context, is a DockerfileError, and nothing
    the image doesn't have is read.

    For `uv` (a `uv pip install` line; `constraints_file` says `host` is its `-c FILE`), a -r inside a constraints
    file is a DockerfileError too: pip installs what that file names, and the requirements reader follows pip, but uv
    only constrains with it (uv 0.13.1: `-c c.txt` where c.txt has `-r more.txt` installs nothing from more.txt)."""
    found: dict[Path, None] = {}
    active: set[Path] = set()
    checked: set[tuple[Path, str, bool]] = set()

    def no_symlink(file: Path) -> None:
        # A symlinked folder in a copied folder stays a link in the image, where it may point somewhere else: it isn't
        # followed. A symlinked file isn't either: stricter than pip needs now that the reader takes a link's
        # includes from the link's folder (#618), but nothing is read through a link that way.
        if (link := _symlink_below(file, context)) is not None:
            raise DockerfileError(
                f"line {number}: {link} is a symlink, which --dockerfile-inputs doesn't read "
                "for a file with a -r or -c, or a file one names"
            )

    def visit(current: Path, image: str, uv_constraints: bool) -> None:
        if (current, image, uv_constraints) in checked:
            return
        active.add(current)
        includes = _requirement_includes(current, number)
        if includes:
            no_symlink(current)
        for constraint, include in includes:
            if uv_constraints and not constraint:
                raise DockerfileError(
                    f"line {number}: {current.name} is read as constraints and has -r {include}: pip installs what "
                    "that file names and uv only constrains with it, which --dockerfile-inputs doesn't read for uv"
                )
            image_path = posixpath.normpath(posixpath.join(posixpath.dirname(image), include))
            copied = _find_copied_file(copies, image_path, context, number, ignore_rules)
            no_symlink(copied)
            expected = Path(os.path.abspath(current.parent / include))
            if Path(os.path.abspath(copied)) != expected or (current.parent / include).resolve() != copied.resolve():
                raise DockerfileError(f"line {number}: {current.name} includes {include}, but COPY puts {copied} there")
            if copied in active:
                raise DockerfileError(f"line {number}: requirements include cycle through {include}")
            found[copied] = None
            visit(copied, image_path, uv and (uv_constraints or constraint))
        active.remove(current)
        checked.add((current, image, uv_constraints))

    visit(host, target, uv and constraints_file)
    return tuple(found)


# `pip install` flags that don't change which files pip picks: read and ignored. Spelled out in full only, since pip
# also takes any unambiguous prefix of a long option and wheelgap doesn't guess at those. --no-deps is read apart
# from these (_Install.no_deps), since with --deps it does change the answer.
# https://pip.pypa.io/en/stable/cli/pip_install/ and https://pip.pypa.io/en/stable/cli/pip/ (pip 26.3).
_PIP_HARMLESS_FLAGS = (
    "--no-cache-dir",
    "--upgrade",
    "-U",
    "--disable-pip-version-check",
    "--no-input",
    "-q",
    "--quiet",
    "--no-compile",
    "--compile",
    "--no-warn-script-location",
    "--no-color",
    "--break-system-packages",
)
# The same, for flags that take a value: the values pip takes for each (pip exits on any other), as `--flag VALUE` or
# `--flag=VALUE`. pip 26.3's cli/cmdoptions.py: --root-user-action and --progress-bar are choices, --retries an int,
# --timeout (also spelled --default-timeout) a float. A value outside these is refused, never read as a requirement.
_PIP_ROOT_USER_ACTIONS = ("warn", "ignore")  # pip's choices for --root-user-action; it exits on any other value
_PIP_VALUE_FLAGS = {
    "--root-user-action": "|".join(_PIP_ROOT_USER_ACTIONS),
    "--progress-bar": "auto|on|off|raw",
    "--retries": r"0|[1-9][0-9]*",
    "--timeout": r"[0-9]+(?:\.[0-9]*)?",
    "--default-timeout": r"[0-9]+(?:\.[0-9]*)?",
}
# Of those, the ones pip also takes before the subcommand (`pip --no-cache-dir install`): its general options. An
# install option there (`pip -U install`, `pip --compile install`) makes pip exit with "no such option".
_PIP_GLOBAL_FLAGS = ("--no-cache-dir", "--disable-pip-version-check", "--no-input", "-q", "--quiet", "--no-color")
_PIP_FLAGS_READ = (
    "-r FILE, -c FILE, --no-cache-dir, --upgrade (-U), --disable-pip-version-check, --root-user-action, --no-input, "
    "--quiet (-q), --no-compile, --compile, --progress-bar, --no-warn-script-location, --no-color, "
    "--break-system-packages, --retries, --timeout, --default-timeout, --no-deps and, "
    "with pinned requirements, --prefer-binary"
)


@dataclass(frozen=True)
class _UvFlag:
    """A flag of `uv pip install` or `uv sync` that --dockerfile-inputs reads (see _UV_FLAGS)."""

    names: tuple[str, ...]  # its canonical spelling first, then uv's aliases for it
    where: frozenset[str]  # the command levels uv takes it at: "pip" (`uv pip FLAG install`), "install", "sync"
    value: str | None = None  # for a flag with a value: the values uv takes (a regex); it exits on any other
    repeat: bool = False  # uv takes it more than once at one level: a list flag, or a counted one (-qq)
    equals: bool = True  # with a value: also read as `--flag=VALUE`
    listed: str = ""  # how the "only reads" messages name it, if not by its first name
    opposite: str = ""  # the flag that undoes it: whichever of the two comes last counts, and resets the other's count
    env: str = ""  # the UV_ setting uv reads as this flag, where it matters: with `opposite` last, uv exits

    @property
    def shown(self) -> str:
        return self.listed or self.names[0]

    @property
    def takes(self) -> str:
        """The values uv takes, for a message."""
        if self.value == _UV_PACKAGE_NAME:
            return "a package name"
        choices = (self.value or "").split("|")
        return f"{', '.join(choices[:-1])} or {choices[-1]}"


# uv's package names: ASCII letters or digits at both ends, with -, _ or . between; it exits on any other value.
_UV_PACKAGE_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_UV_FILE = r"(?!-)[\s\S]*"  # a -r or -c FILE: any word that isn't a flag
_UV_ALL = frozenset(("pip", "install", "sync"))  # uv's global options: before `install` too, and after `sync`
_UV_INSTALL = frozenset(("install",))
_UV_SYNC_ONLY = frozenset(("sync",))
_UV_BOTH = frozenset(("install", "sync"))
# The `uv pip install` and `uv sync` flags that are read, and nothing else: one table, so a flag's aliases, its
# values, where uv takes it and whether it may be repeated can't disagree between the two readers. uv exits (code
# 2, "cannot be used multiple times") when a flag that isn't a list or a count is given twice at one command level,
# an alias counting as the same flag (`--compile --compile-bytecode`), and --dockerfile-inputs refuses that line too.
# A flag given once before `install` and once after it is two levels, which uv takes (`uv pip -q install -q`). A
# flag's `opposite` resets its count (`--break-system-packages --no-break-system-packages --break-system-packages`
# runs), and a UV_ setting uv reads as a flag counts against that flag's opposite (_uv_env_problem).
# scripts/check_uv_flags.py checks every row against a real uv (CI against a pinned uv, the weekly uv flags workflow
# against the latest release): each spelling taken once at each level it lists, a second use refused or taken as
# `repeat` says, each pair of aliases the same, the opposites, and every UV_ setting --dockerfile-inputs takes
# against every flag of the table.
#
# Of pip's harmless flags above uv takes --upgrade (-U), --quiet (-q), --compile and --break-system-packages with the
# same meaning, it has no --no-input, --root-user-action or --prefer-binary, and it takes --disable-pip-version-check
# only to warn that it does nothing (`uv pip install --help`, uv 0.13.1; --compile is a hidden alias of
# --compile-bytecode). --strict only checks the environment after the install and warns (exit 0), and
# --no-python-downloads doesn't change the Python --system finds. --reinstall only installs the same requirements
# again; --refresh only revalidates cached data, which can't pick another version for the pinned requirements a uv
# line is read for. --no-editable is a no-op where editable lines are refused. --locked or --frozen (exactly one) keep
# `uv sync` from relocking, and the --no-install-* flags, --inexact and the output flags don't change which locked
# dependencies are installed. -r, -c, --system, --no-deps, --upgrade, --no-dev and --no-python-downloads are read
# for what they change (_pip_install_files, _uv_sync).
# https://docs.astral.sh/uv/reference/cli/#uv-pip-install and https://docs.astral.sh/uv/reference/cli/#uv-sync
_UV_FLAGS = (
    _UvFlag(("--system",), _UV_INSTALL),
    _UvFlag(
        ("-r", "--requirement", "--requirements"), _UV_INSTALL, _UV_FILE, repeat=True, equals=False, listed="-r FILE"
    ),
    _UvFlag(
        ("-c", "--constraint", "--constraints"), _UV_INSTALL, _UV_FILE, repeat=True, equals=False, listed="-c FILE"
    ),
    _UvFlag(("--locked",), _UV_SYNC_ONLY),
    _UvFlag(("--frozen",), _UV_SYNC_ONLY),
    _UvFlag(("--no-dev",), _UV_SYNC_ONLY),
    _UvFlag(("--no-install-project",), _UV_SYNC_ONLY),
    _UvFlag(("--no-install-workspace",), _UV_SYNC_ONLY),
    _UvFlag(("--no-install-local",), _UV_SYNC_ONLY),
    _UvFlag(("--inexact",), _UV_SYNC_ONLY),
    _UvFlag(("--no-cache", "--no-cache-dir", "-n"), _UV_ALL, listed="--no-cache (-n), --no-cache-dir"),
    _UvFlag(("--upgrade", "-U"), _UV_INSTALL, listed="--upgrade (-U)"),
    _UvFlag(("--quiet", "-q"), _UV_ALL, repeat=True, listed="--quiet (-q)"),
    _UvFlag(("--verbose", "-v"), _UV_ALL, repeat=True, listed="--verbose (-v)"),
    _UvFlag(("--compile-bytecode", "--compile"), _UV_BOTH, listed="--compile-bytecode (--compile)"),
    _UvFlag(("--no-progress",), _UV_ALL),
    _UvFlag(("--reinstall",), _UV_BOTH),
    _UvFlag(("--refresh",), _UV_BOTH),
    _UvFlag(("--no-editable",), _UV_BOTH),
    _UvFlag(("--no-editable-package",), _UV_BOTH, _UV_PACKAGE_NAME, repeat=True, listed="--no-editable-package NAME"),
    _UvFlag(("--refresh-package",), _UV_BOTH, _UV_PACKAGE_NAME, repeat=True, listed="--refresh-package NAME"),
    _UvFlag(("--reinstall-package",), _UV_BOTH, _UV_PACKAGE_NAME, repeat=True, listed="--reinstall-package NAME"),
    _UvFlag(("--link-mode",), _UV_BOTH, "clone|copy|hardlink|symlink"),
    _UvFlag(("--output-format",), _UV_BOTH, "text|json"),
    _UvFlag(("--color",), _UV_ALL, "auto|always|never"),
    _UvFlag(("--keyring-provider",), _UV_BOTH, "disabled|subprocess"),
    _UvFlag(
        ("--break-system-packages",),
        _UV_INSTALL,
        opposite="--no-break-system-packages",
        env="UV_BREAK_SYSTEM_PACKAGES",  # uv exits on it with a last --no-break-system-packages, whatever its value
    ),
    _UvFlag(("--no-break-system-packages",), _UV_INSTALL, opposite="--break-system-packages"),
    _UvFlag(("--strict",), _UV_INSTALL),
    _UvFlag(("--no-python-downloads",), _UV_ALL),
    _UvFlag(("--system-certs",), _UV_ALL),
    _UvFlag(("--no-deps",), _UV_INSTALL),
)
_UV_FLAG_NAMES = {name: flag for flag in _UV_FLAGS for name in flag.names}
# uv's output flags are counted: their short form may be repeated in one word, -qq quieter, -vv more verbose.
_UV_COUNTED_RE = re.compile(r"-([qv])\1+")


def _uv_flags_listed(level: str, leave_out: tuple[str, ...] = ()) -> str:
    """The flags read at `level`, for an "only reads" message."""
    shown = [flag.shown for flag in _UV_FLAGS if level in flag.where and flag.names[0] not in leave_out]
    return f"{', '.join(shown[:-1])} and {shown[-1]}"


_UV_FLAGS_READ = _uv_flags_listed("install")


def _uv_flag(texts: Sequence[str], i: int, level: str) -> tuple[_UvFlag, int, str | None] | None:
    """The flag of _UV_FLAGS that `texts[i]` is at `level`, how many words it takes and its value, or None when it
    isn't one there, or its value isn't one uv takes (uv exits then, and wheelgap refuses the line)."""
    text = texts[i]
    option, equals, value = text.partition("=")
    flag = _UV_FLAG_NAMES.get(option[:2] if _UV_COUNTED_RE.fullmatch(option) else option)
    if flag is None or level not in flag.where:
        return None
    if flag.value is None:
        return None if equals else (flag, 1, None)
    if equals:
        return (flag, 1, value) if flag.equals and re.fullmatch(flag.value, value) else None
    if i + 1 < len(texts) and re.fullmatch(flag.value, texts[i + 1]):
        return flag, 2, texts[i + 1]
    return None


def _read_uv_flags(texts: Sequence[str], level: str) -> tuple[list[tuple[_UvFlag, str, str | None]], list[str]]:
    """The words of one command level of a uv line: (each flag of _UV_FLAGS read, as written and with its value, in
    order; every other word, in order)."""
    read: list[tuple[_UvFlag, str, str | None]] = []
    other: list[str] = []
    i = 0
    while i < len(texts):
        if found := _uv_flag(texts, i, level):
            flag, width, value = found
            read.append((flag, texts[i].partition("=")[0], value))
            i += width
        else:
            other.append(texts[i])
            i += 1
    return read, other


def _uv_flags_problem(read: Sequence[tuple[_UvFlag, str, str | None]]) -> str | None:
    """Why uv exits on the flags `_read_uv_flags` read at one command level, or None: quiet with verbose, or a
    second use of a flag it takes once, under any of its names."""
    flags = {flag for flag, _, _ in read}
    if _UV_FLAG_NAMES["--quiet"] in flags and _UV_FLAG_NAMES["--verbose"] in flags:
        return "uv's --quiet and --verbose conflict; drop one"
    seen: dict[_UvFlag, str] = {}
    for flag, text, _ in read:
        if flag in seen and not flag.repeat:
            name = flag.names[0]
            spelled = "" if seen[flag] == text == name else f" (here as {seen[flag]} and {text})"
            return f"uv exits when {name} is repeated{spelled}; drop one"
        seen[flag] = text
        if flag.opposite:
            seen.pop(_UV_FLAG_NAMES[flag.opposite], None)  # uv keeps only the last of the two
    return None


def _uv_env_problem(flags: Sequence[str], settings: Mapping[str, str]) -> str | None:
    """Why uv exits on a line whose flags at one level are `flags` (canonical names, in order) with the UV_ settings
    `settings` set (each with where it was set), or None: a setting uv reads as a flag, whatever its value, conflicts
    with that flag's opposite when the opposite is the last of the two on the line."""
    for flag in _UV_FLAGS:
        if flag.env in settings and flag.opposite:
            last = next((name for name in reversed(flags) if name in (flag.names[0], flag.opposite)), None)
            if last == flag.opposite:
                return (
                    f"{flag.env} is set {settings[flag.env]}, and uv exits when {flag.opposite} then comes after any "
                    f"{flag.names[0]} on the line, whatever the setting's value; drop one"
                )
    return None


def _read_flag_words(rest: list[str], i: int) -> int:
    """How many words from `rest[i]` on are a `pip install` flag that is read and ignored, with its value: 0 when
    `rest[i]` isn't one, or its value isn't one pip takes (pip exits then, and wheelgap refuses the line)."""
    if rest[i] in _PIP_HARMLESS_FLAGS:
        return 1
    option, equals, value = rest[i].partition("=")
    if option not in _PIP_VALUE_FLAGS:
        return 0
    if equals:
        return 1 if re.fullmatch(_PIP_VALUE_FLAGS[option], value) else 0
    return 2 if i + 1 < len(rest) and re.fullmatch(_PIP_VALUE_FLAGS[option], rest[i + 1]) else 0


# PEP 751 lock names (packaging.pylock.is_valid_pylock_path): pip 26.1 and later install `pip install -r pylock.toml`
# (or pylock.NAME.toml) as that lock, not as a requirements file.
_PIP_PYLOCK_NAME_RE = re.compile(r"pylock(?:\.[^.]+)?\.toml")
_UV_REQUIREMENTS_SUFFIXES = (".txt", ".in")


def _refuse_uv_option_lines(file: Path, number: int) -> None:
    """A file `uv pip install` reads may only hold requirements and plain `-r FILE` / `-c FILE` lines. The reader
    follows pip for every other option line, and uv differs: with --extra-index-url uv takes the first index that
    has the package where pip takes the best file of them all, and it keeps --no-binary and --only-binary as two
    sets with no `:none:` (uv 0.13.9: `--no-binary :all:` then `--no-binary :none:` builds from source; pip takes
    the wheel). The include itself must be spelled as both read it: uv has no `-rFILE`, pip's optparse reads
    `-r=FILE` as a file named `=FILE`, and uv doesn't take quotes or escapes out of a line as pip's shlex does.
    A requirement with its own options (`six==1.16.0 --hash=...`) isn't an option line."""
    for raw in _join_continued_lines(file.read_text(encoding="utf-8-sig")):
        line = _COMMENT_RE.split(raw, 1)[0].strip()
        if not line.startswith("-"):
            continue
        try:
            tokens = shlex.split(line)  # as _requirement_includes, which has already split every such line
        except ValueError:
            tokens = []
        option = re.sub(r"[^A-Za-z-].*", "", line.split()[0])  # the option's name: no value, so never a URL
        if tokens == line.split() and (
            (len(tokens) == 2 and tokens[0] in ("-r", "-c", "--requirement", "--constraint"))
            or (len(tokens) == 1 and "=" in tokens[0] and option in ("--requirement", "--constraint"))
        ):
            continue
        if not option.startswith("--"):
            option = option[:2]  # `-ihttps://user:secret@host/simple`: never echo the URL
        raise DockerfileError(
            f"line {number}: {file.name} has a {option} line, and uv reads a requirements file's options by its own "
            "rules: --dockerfile-inputs only reads requirements and -r FILE / -c FILE lines in a file uv installs"
        )


# --dockerfile-inputs, RUN lines. A shell-form RUN is one string handed to `/bin/sh -c` as written (dispatchRun and
# withShell in dockerfile2llb/convert.go: the shell, then the args joined; no Dockerfile-level substitution), with the
# stage's ENV values and the ARGs that have a value in its environment (dispatchArg: `d.state.AddEnv` only when
# `arg.Value != nil`).
# https://github.com/moby/buildkit/blob/dd75b4955087a5a2d52188d6ce25b509b323280e/frontend/dockerfile/dockerfile2llb/convert.go
# wheelgap splits that string into simple commands with the POSIX shell's token rules
# (https://pubs.opengroup.org/onlinepubs/9799919799/utilities/V3_chap02.html, 2.2 Quoting, 2.3 Token Recognition,
# 2.6 Word Expansions, 2.9 Shell Commands) for the subset below, and stops on what it doesn't model.
class _ShellError(Exception):
    """A RUN the tokenizer doesn't read: a heredoc, an unterminated quote or substitution."""


_SAFE_VALUE_RE = re.compile(r"[A-Za-z0-9_./:=,@%+-]+", re.ASCII)  # expands to itself, unquoted: one field, no glob
_ASSIGNMENT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=", re.ASCII)
_QUOTED_NAME_RE = re.compile(r"[\"']([A-Za-z_][A-Za-z0-9_]*)=", re.ASCII)
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
# Assignments inside an expansion: `${NAME=value}`, `${NAME:=value}`, and `NAME=`, `NAME+=`... in `$((...))` or
# `((...))`. They set NAME in the shell, which `set -a` or an earlier `export NAME` puts in the environment.
_EXPANSION_ASSIGN_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?=", re.ASCII)
_ARITHMETIC_RE = re.compile(r"\(\((.*?)\)\)", re.DOTALL)
_ARITHMETIC_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:[-+*/%&|^]|<<|>>)?=(?!=)", re.ASCII)
# Builtins that set or export the variables they name: `export NAME=value`, `export NAME`, `declare -x NAME`...
_SETTING_BUILTINS = ("export", "declare", "typeset", "readonly", "local")
# The options of bash's setting builtins that set a value as written (`export -p NAME=value` sets it in bash, though
# dash only prints): any other (`declare -u`, `-i`, `-l`, `-n`, `export -n`) may change or hide the value.
# bash's `declare -p` / `typeset -p` only print, even with NAME=value operands: `p` isn't plain for them.
_PLAIN_SETTING_OPTIONS = {"export": {"p"}, "readonly": {"p"}, "declare": set("xrg"), "typeset": set("xrg")}
# POSIX special builtins (2.14): a NAME=value before one stays set in the shell after it (dash, ash, bash --posix).
_SPECIAL_BUILTINS = (
    ":",
    ".",
    "eval",
    "set",
    "shift",
    "trap",
    "times",
    "unset",
    "export",
    "readonly",
    "break",
    "continue",
    "exit",
    "return",
)


def _named_variables(words: Sequence[_Word]) -> tuple[list[tuple[str, _Word]], list[str], str | None]:
    """What `export`, `declare`, `typeset`, `readonly` or `local` sets (`words` is the command, name first):
    (NAME, value) for each NAME=value, each NAME it names alone (which exports or marks the value NAME has), and,
    for an operand whose name isn't literal (`export $X=value`, `export "$X"`, `export $(cat .env)`) or a nameref
    (`declare -n R=NAME`, which makes R stand for any variable), how to show it; None when every name is literal."""
    assigns: list[tuple[str, _Word]] = []
    names: list[str] = []
    operands = list(words[1:])
    if "--" in (word.text for word in operands):  # the end of the options
        end = next(i for i, word in enumerate(operands) if word.text == "--")
        operands = [*operands[:end], *operands[end + 1 :]]
    for word in operands:
        if word.assigns or word.quoted_name:  # NAME= as written, unquoted or quoted
            name = word.assigns or word.quoted_name or ""
            assigns.append((name, _Word(word.text.partition("=")[2], word.exact)))
            continue
        name, equals, value = word.text.partition("=")
        if not word.exact or word.variables or not (_NAME_RE.fullmatch(name) or re.fullmatch(r"[-+][A-Za-z]+", name)):
            return assigns, names, f"{_shown(name, 40)}{'=…' if equals else ''}"
        if name[0] in "-+":
            if "n" in name[1:] and words[0].text != "export":
                return assigns, names, name  # a nameref
        elif equals:
            assigns.append((name, _Word(value)))  # a quoted name: `export "NAME"=value`
        else:
            names.append(name)
    return assigns, names, None


def _set_by_command(words: Sequence[_Word]) -> tuple[list[str], str | None]:
    """The variables `read`, `printf -v`, `mapfile` or `readarray` sets (`words` is the command, name first): the
    literal names, and how to show the first operand that may be a name but isn't literal; ([], None) for any other
    command. Every literal operand of `read` counts, an option's value too: that only ever names more."""
    command = words[0].text if words and words[0].exact else None
    if command == "printf":
        operands = [words[i + 1] for i in range(1, len(words) - 1) if words[i].text == "-v"]
    elif command in ("read", "mapfile", "readarray"):
        operands = list(words[1:])
    else:
        return [], None
    names: list[str] = []
    for word in operands:
        if not word.exact or word.variables:
            return names, _shown(word.text, 40)
        if _NAME_RE.fullmatch(word.text):
            names.append(word.text)
    return names, None


_SHELL_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
_OPERATORS = ("&&", "||", ";;", "|&", ";", "|", "&", "(", ")", "\n")
_REDIRECTS = ("<<<", "<<-", "&>>", "<<", ">>", ">&", "<&", ">|", "<>", "&>", ">", "<")


@dataclass
class _Word:
    text: str  # as the shell would pass it, where `exact`; else as written, for messages and for name checks
    exact: bool = True  # False: an expansion wheelgap can't resolve, a glob, a tilde or a brace list is in it
    brackets: bool = False  # not exact only for an unquoted [...], as in `pip install uvicorn[standard]`
    variables: tuple[str, ...] = ()  # the variables whose known value is in `text`
    assigns: str | None = None  # NAME, for a word that starts with an unquoted NAME=
    quoted_name: str | None = None  # NAME, for a word that starts with a quoted "NAME= or 'NAME=: a name as written


@dataclass
class _Command:
    words: list[_Word] = field(default_factory=list)
    assigns: list[tuple[str, _Word]] = field(default_factory=list)  # NAME=value words before the command name
    redirects: list[tuple[str, _Word]] = field(default_factory=list)
    before: str = ""  # the operator before it: "", "&&", "||", ";", "|", "&", "(", ")"
    after: str = ""
    nested: bool = False  # inside a command substitution, or the string of `sh -c`
    subshell: bool = False  # inside ( )


_SUBCOMMAND_RE = re.compile(r"-m|-c|[a-z][a-z0-9-]{0,19}", re.ASCII)
# Programs whose first words are subcommands (`pip download`, `npm run`, `cargo build`): a message may name those. Any
# other program's words may be anything, a password among them, so a message names the program alone.
_SUBCOMMAND_PROGRAMS = frozenset(
    "pip pip3 python python3 uv uvx npm npx yarn pnpm bun deno node cargo go cmake ninja make mvn gradle dotnet ruby "
    "php java poetry pdm pipenv conda mamba micromamba pipx hatch pixi apt apt-get apk dnf yum microdnf zypper git "
    "corepack bash sh dash ash su timeout sudo".split()
)


def _command_shown(words: Sequence[_Word], *named: str) -> str:
    """A command for a message, never its arguments as written (they may hold credentials redact() can't tell): the
    program, then, for a program in _SUBCOMMAND_PROGRAMS, up to three words after it that look like subcommands
    (`pip download`, `python -m pip install`, `bash -c`), then the words `named` (the one a message is about: a
    script, a folder), each through _shown, then … for the rest."""
    if not words:
        return ""
    shown = [_shown(words[0].text, 60)]
    program = posixpath.basename(words[0].text)
    if _PIP_RE.fullmatch(program) or _PYTHON_RE.fullmatch(program) or program in _SUBCOMMAND_PROGRAMS:
        for word in words[1:4]:
            if not word.exact or not _SUBCOMMAND_RE.fullmatch(word.text):
                break
            shown.append(word.text)
    count = len(shown)
    shown += [_shown(text, 60) for text in named if text not in shown]
    if count + len(named) < len(words):
        shown.append("…")
    return " ".join(shown)


class _Shell:
    """Splits a shell command line into simple commands. `env` holds the variables whose value is known; one set by
    an assignment or `export` on the line is followed, and any other way a variable can change (`read`, `for`,
    `unset`, an assignment whose value isn't known) forgets it."""

    def __init__(self, text: str, env: Mapping[str, str], bash: bool = False) -> None:
        self.text = text
        self.pos = 0
        self.env = dict(env)
        # bash reads `&>` and `&>>` as redirects of stdout and stderr; to sh (dash, ash) they are `&` (run the command
        # before it in the background) and then a redirect.
        self.bash = bash
        self.commands: list[_Command] = []
        self.unknown: set[str] = set()  # variables the line changed to a value wheelgap doesn't know
        self.forgotten = False  # an eval or a sourced file may have set any variable
        self.parens = False  # a function definition is on the line
        self.depth = 0  # of ( ) subshells
        self.used: list[str] = []  # the variables expanded in the word being read

    def parse(self, nested: bool = False) -> list[_Command]:
        text = self.text
        command = _Command(nested=nested)
        before = ""
        while True:
            while self.pos < len(text) and text[self.pos] in " \t":
                self.pos += 1
            if text.startswith("\\\n", self.pos):
                self.pos += 2
                continue
            if self.pos >= len(text):
                break
            ch = text[self.pos]
            if ch == "#":  # a comment: only where a word would start
                end = text.find("\n", self.pos)
                self.pos = len(text) if end < 0 else end
                continue
            if operator := next((op for op in _OPERATORS if text.startswith(op, self.pos)), None):
                if operator == "&" and text.startswith(("&>", "&>>"), self.pos) and self.bash:
                    operator = None
            if operator:
                self.pos += len(operator)
                paren = operator if operator in "()" else ""
                operator = {"\n": ";", ";;": ";", "|&": "|", "(": ";", ")": ";"}.get(operator, operator)
                if command.words or command.assigns or command.redirects:
                    if paren == "(":
                        self.parens = True  # `name()`: a function definition, whose body runs when it is called
                    self._finish(command, before, operator)
                    command = _Command(nested=nested)
                    before = operator
                elif operator != ";":
                    before = operator
                self.depth = max(self.depth + {"(": 1, ")": -1}.get(paren, 0), 0)
                continue
            if redirect := self._redirect():
                command.redirects.append(redirect)
                continue
            start = self.pos
            word = self._word()
            if not command.words and (m := _ASSIGNMENT_RE.match(text, start)) and m.end() <= self.pos:
                value = _Word(word.text[len(m.group(0)) :], word.exact)
                command.assigns.append((m.group(1), value))
            else:
                if m := _ASSIGNMENT_RE.match(text, start):
                    word.assigns = m.group(1)
                elif m := _QUOTED_NAME_RE.match(text, start):
                    word.quoted_name = m.group(1)  # `export "PATH=$PATH:/x"`: not an assignment word, a literal name
                command.words.append(word)
        if command.words or command.assigns or command.redirects:
            self._finish(command, before, "")
        return self.commands

    def _finish(self, command: _Command, before: str, after: str) -> None:
        command.before, command.after = before, after
        command.subshell = self.depth > 0
        self.commands.append(command)
        # Follow what the line itself sets, so `VERSION=1.2 && pip install x==$VERSION` reads as the shell runs it.
        name = command.words[0].text if command.words and command.words[0].exact else None
        if not command.words:
            for variable, value in command.assigns:
                self._set(variable, value.text if value.exact else None)
        elif name in ("export", "readonly", "local", "declare", "typeset"):
            for word in command.words[1:]:
                if word.assigns:
                    self._set(word.assigns, word.text.partition("=")[2] if word.exact else None)
        elif name in ("read", "unset", "for", "getopts", "eval", "source", ".", "set", "shift"):
            for word in command.words[1:]:
                self._set(word.text, None)
            if name in ("eval", "source", "."):
                self.env.clear()  # it may set anything
                self.forgotten = True

    def _set(self, name: str, value: str | None) -> None:
        if value is None:
            self.env.pop(name, None)
            self.unknown.add(name)
        else:
            self.env[name] = value
            self.unknown.discard(name)

    def _redirect(self) -> tuple[str, _Word] | None:
        text = self.text
        m = re.compile(r"\d*").match(text, self.pos)
        at = m.end() if m else self.pos
        operator = next((op for op in _REDIRECTS if text.startswith(op, at)), None)
        if operator is None:
            return None
        if operator in ("<<", "<<-"):
            raise _ShellError("a heredoc")
        self.pos = at + len(operator)
        while self.pos < len(text) and text[self.pos] in " \t":
            self.pos += 1
        # An input's file descriptor other than stdin's is kept: `3< FILE` opens fd 3, and the command's input is
        # unchanged (`0< FILE` is `< FILE`).
        fd = m.group(0) if m else ""
        return (fd + operator if "<" in operator and fd.lstrip("0") else operator), self._word()

    def _word(self) -> _Word:
        text = self.text
        parts: list[str] = []
        exact = True
        brackets = False
        start = self.pos
        self.used = []
        while self.pos < len(text):
            ch = text[self.pos]
            if ch in " \t\n;|&()<>":
                break
            if ch == "\\":
                if text.startswith("\\\n", self.pos):
                    self.pos += 2
                    continue
                parts.append(text[self.pos + 1 : self.pos + 2])
                self.pos += 2
            elif ch == "'":
                end = text.find("'", self.pos + 1)
                if end < 0:
                    raise _ShellError("an unterminated ' quote")
                parts.append(text[self.pos + 1 : end])
                self.pos = end + 1
            elif ch == '"':
                self.pos += 1
                while True:
                    if self.pos >= len(text):
                        raise _ShellError('an unterminated " quote')
                    ch = text[self.pos]
                    if ch == '"':
                        self.pos += 1
                        break
                    if ch == "\\" and text[self.pos + 1 : self.pos + 2] in ('"', "$", "\\", "`", "\n"):
                        if text[self.pos + 1] != "\n":
                            parts.append(text[self.pos + 1])
                        self.pos += 2
                    elif ch in "$`":
                        value, known = self._expansion(quoted=True)
                        parts.append(value)
                        exact = exact and known
                    else:
                        parts.append(ch)
                        self.pos += 1
            elif ch in "$`":
                value, known = self._expansion(quoted=False)
                parts.append(value)
                exact = exact and known
            else:
                # A glob, a tilde or (in bash) a brace list is expanded by the shell: the word isn't what is written.
                if ch == "[" and re.compile(r"\[[^\s\]]+\]").match(text, self.pos):
                    brackets = True
                elif ch in "*?" or (ch == "~" and self.pos == start) or (ch == "{" and self._brace_list()):
                    exact = False
                parts.append(ch)
                self.pos += 1
        return _Word("".join(parts), exact and not brackets, exact and brackets, tuple(self.used))

    def _brace_list(self) -> bool:
        m = re.compile(r"\{[^\s{}]*(?:,|\.\.)[^\s{}]*\}").match(self.text, self.pos)
        return m is not None

    def _matching(self, opener: str, closer: str) -> str:
        """The text up to the `closer` that matches the opener just read, quotes and nesting counted."""
        text = self.text
        depth = 1
        start = self.pos
        while self.pos < len(text):
            ch = text[self.pos]
            if ch == "\\":
                self.pos += 2
                continue
            if ch == "'":
                end = text.find("'", self.pos + 1)
                if end < 0:
                    break
                self.pos = end + 1
                continue
            if ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    self.pos += 1
                    return text[start : self.pos - 1]
            self.pos += 1
        raise _ShellError(f"an unterminated {opener}")

    def _expansion(self, quoted: bool) -> tuple[str, bool]:
        """A `$...` or backquote expansion at self.pos: its value and True if known, else its text and False."""
        text = self.text
        start = self.pos
        if text[self.pos] == "`":
            end = self.pos + 1
            while end < len(text) and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            if end >= len(text):
                raise _ShellError("an unterminated ` substitution")
            self._substitution(text[self.pos + 1 : end])
            self.pos = end + 1
            return text[start : self.pos], False
        self.pos += 1
        if text.startswith("((", self.pos):
            self.pos += 1
            self._matching("(", ")")
            return text[start : self.pos], False
        if text.startswith("(", self.pos):
            self.pos += 1
            self._substitution(self._matching("(", ")"))
            return text[start : self.pos], False
        if text.startswith("{", self.pos):
            self.pos += 1
            inner = self._matching("{", "}")
            m = _SHELL_NAME_RE.match(inner)
            name = m.group(0) if m else ""
            rest = inner[len(name) :]
            if name and name in self.env and not self.forgotten:
                value = self.env[name]
                # ${NAME}, and ${NAME:-word} / ${NAME-word} when NAME is set and not empty: NAME's value.
                if value and (not rest or rest.startswith((":-", "-"))) and (quoted or _SAFE_VALUE_RE.fullmatch(value)):
                    self.used.append(name)
                    return value, True
            return text[start : self.pos], False
        m = _SHELL_NAME_RE.match(text, self.pos)
        if m is None:
            if self.pos < len(text) and text[self.pos] in "@*#?-$!0123456789":
                self.pos += 1
                return text[start : self.pos], False
            return "$", True  # a lone $ is a $
        self.pos = m.end()
        name = m.group(0)
        if name in self.env and not self.forgotten:
            value = self.env[name]
            if quoted or _SAFE_VALUE_RE.fullmatch(value):
                self.used.append(name)
                return value, True
        return text[start : self.pos], False

    def _substitution(self, inner: str) -> None:
        used = self.used
        sub = _Shell(inner, self.env, self.bash)
        self.commands.extend(sub.parse(nested=True))
        self.used = used


# What a command that isn't a pip or uv install is taken to be, by its name. None of these installs Python packages
# with pip or uv, so a RUN made of them is passed over, and reported by class (InputsReport.passed_over):
# system package and account commands,
_SYSTEM_COMMANDS = frozenset(
    "apt-get apt apt-cache apt-key apt-mark add-apt-repository dpkg dpkg-reconfigure debconf-set-selections apk yum "
    "dnf microdnf zypper rpm yum-config-manager install_packages useradd adduser groupadd addgroup usermod groupmod "
    "userdel deluser chpasswd locale-gen update-locale localedef update-ca-certificates update-alternatives ldconfig "
    "fc-cache gpg gpgconf setcap".split()
)
# shell builtins and file commands,
_SHELL_COMMANDS = frozenset(
    ": true false echo printf cd export declare typeset set unset test [ [[ exit umask ulimit shopt wait sleep pwd "
    "readonly local return break continue read trap hash type which mkdir chmod chown chgrp rm rmdir cp mv ln touch "
    "cat ls sed awk grep egrep fgrep head tail tee sort uniq cut tr wc tar unzip gunzip gzip xz bzip2 zip install date "
    "basename dirname realpath readlink id whoami uname mktemp du df stat file diff patch dd truncate md5sum sha1sum "
    "sha256sum sha512sum nproc arch getent hostname yes seq lsb_release dpkg-query dpkg-architecture".split()
)
# commands that only read: the files they name can't change (their redirects still can),
_READ_COMMANDS = frozenset(
    "echo printf test [ [[ cat ls grep egrep fgrep head tail sort uniq cut wc basename dirname realpath readlink stat "
    "file diff md5sum sha1sum sha256sum sha512sum du df which type".split()
)
# commands that don't change what is in a file (rm isn't one: an install of a file it removed fails the build),
_UNCHANGING_COMMANDS = _READ_COMMANDS | frozenset("cd mkdir chmod chown chgrp find touch export".split())
# and other programs: downloads, version control, compilers and build tools, JavaScript tooling. They can run a
# project's own scripts (`npm run build`), which wheelgap doesn't look into: the note names each program passed over.
_PROGRAMS = frozenset(
    "curl wget git git-lfs npm npx yarn pnpm node corepack bun deno go cargo rustup rustc gcc g++ cc c++ clang cmake "
    "ninja java javac mvn gradle dotnet ruby gem bundle composer php openssl ssh-keygen ssh-keyscan jq envsubst strip "
    "ldd pkg-config autoreconf autoconf automake playwright".split()
)
# Of those, the spellings that run the project's own code (#684): a package.json script, named (`npm run setup`, `yarn
# build`, `pnpm start`) or a lifecycle one (`postinstall` under `npm ci`), a package's bin (`npx`, `pnpm dlx`), a build
# file (build.rs under `cargo build`, CMakeLists.txt, pom.xml) or a script file (`node setup.js`, `deno run`, `go run`,
# `cmake -P`). Any of them may run `pip install`, so each is a warning: after the last install read, in its place as a
# script is; before an install, saying it may change what that install fetches (and with --deps, an error), since
# stopping at every `npm ci && npm run build` would refuse most full-stack Dockerfiles (#657) (_project_script).
_NPM_SCRIPT_COMMANDS = frozenset(
    "run run-script rum urn start test t tst restart stop exec x explore init create".split()
)
_GO_SCRIPT_COMMANDS = frozenset("run generate test".split())
# build.rs and procedural macros run for every command that compiles the package.
_CARGO_SCRIPT_COMMANDS = frozenset(
    "run r test t bench build b check c install doc d clippy rustc rustdoc fix package publish".split()
)
# Commands that run the root package.json's lifecycle scripts (`postinstall`, `prepare`, `prepack`, `version`): a
# project's own scripts too, unless `--ignore-scripts` (yarn 2+: `--mode=skip-build`) turns them off.
_LIFECYCLE_COMMANDS = {
    "npm": frozenset(
        "ci clean-install ic install-clean isntall-clean install i in ins inst insta instal isnt isnta isntal isntall "
        "add install-test it install-ci-test cit clean-install-test sit rebuild rb pack publish version update up "
        "upgrade udpate dedupe ddp".split()
    ),
    "yarn": frozenset("install add upgrade up remove pack publish version".split()),
    "pnpm": frozenset("install i add update up upgrade remove rm uninstall un rebuild rb pack publish deploy".split()),
    "bun": frozenset("install i add a remove rm update pm publish".split()),
}
# yarn, pnpm, bun and deno run a script or file by its name (`yarn build`, `pnpm lint`, `bun x.ts`, `deno main.ts`), so
# only their other commands, which inspect or install, are plain programs (an install only with its scripts off).
_RUNNER_COMMANDS = {
    "yarn": frozenset(
        "install add remove upgrade up cache config info why list audit init set pack publish version outdated "
        "dedupe licenses login logout npm constraints bin global".split()
    ),
    "pnpm": frozenset(
        "install i add remove rm uninstall un update up upgrade fetch store config c prune list ls why outdated "
        "audit pack publish init import link ln unlink root bin env setup licenses deploy".split()
    ),
    "bun": frozenset(
        "install i add a remove rm update upgrade pm link unlink outdated init build patch publish audit info".split()
    ),
    "deno": frozenset(
        "install i add remove uninstall cache fmt lint check info doc compile upgrade outdated types coverage clean "
        "completions init publish vendor".split()
    ),
}
_NODE_PROBES = frozenset("-v --version -h --help".split())
# The options of the script runners that take a value as the next word, which isn't the command (`yarn --cwd web build`,
# `pnpm --filter web build`), so the warning names `yarn build`.
_OPTION_VALUES = {
    # npm's value-taking options on an install line: their value is no package (`npm install --prefix frontend`
    # installs the frontend project bare, so its scripts run). npm accepts the value as the next word for each.
    "npm": frozenset(
        "--prefix -C --cache --omit --include --workspace -w --registry --tag --scope --location --before "
        "--cpu --os --libc --userconfig --globalconfig --proxy --https-proxy --cafile --certfile --keyfile "
        "--auth-type --audit-level --loglevel".split()
    ),
    "yarn": frozenset(
        "--cwd --modules-folder --cache-folder --global-folder --link-folder --mutex --network-timeout "
        "--registry".split()
    ),
    "pnpm": frozenset("--filter -F -C --dir --reporter --registry --store-dir --workspace-concurrency".split()),
    "bun": frozenset("--cwd --filter -F --config -c --registry".split()),
    "deno": frozenset("--config -c --import-map --lock --cwd".split()),
}
# Programs that run a script file or the project's build files (CMakeLists.txt, build.ninja, pom.xml, build.gradle,
# a .csproj, Gemfile, composer.json) for anything but these probes.
_PROBES = {
    "ruby": _NODE_PROBES,
    "php": _NODE_PROBES,
    "java": frozenset("-version --version -showversion -h -help --help".split()),
    "cmake": frozenset("--version -version --help -h".split()),
    "ninja": frozenset("--version -h --help".split()),
    "mvn": frozenset("-v --version -h --help".split()),
    "gradle": frozenset("-v --version -h --help".split()),
    "dotnet": frozenset("--version --info --list-sdks --list-runtimes -h --help".split()),
    "bundle": frozenset("-v --version version -h --help help".split()),
    "composer": frozenset("-V --version -h --help".split()),
}
# Tools that install Python packages in ways --dockerfile-inputs doesn't read: a line running one is an error.
_INSTALLERS = frozenset(
    "poetry pdm pipenv conda mamba micromamba pipx easy_install hatch pixi rye uvx pip-sync flit".split()
)
_SHELLS = frozenset("sh bash dash ash zsh ksh".split())
# A distribution's own build of a Python package (Alpine's py3-yaml, Debian's python3-numpy), as against the
# interpreter's own pieces.
_SYSTEM_PYTHON_RE = re.compile(r"(?:py3|python3?(?:\.\d+)?)-([a-z0-9][a-z0-9.+_-]*)", re.ASCII)
_SYSTEM_PYTHON_TOOLS = frozenset(
    "dev devel pip venv virtualenv setuptools wheel distutils minimal full tk dbg doc libs apt pkg-resources "
    "is-python3 software-properties".split()
)
# A `pip install` of only these, with no -r FILE, sets up pip itself: passed over, with a note that says they aren't
# checked and that the pip the later lines run isn't known. (Each has only ever shipped a py3-none-any wheel; any
# other tool a line installs, uv or poetry say, is a requirement like the rest.)
_INSTALLER_TOOLS = frozenset("pip setuptools wheel".split())
_BIN_DIRS = frozenset({"/bin", "/usr/bin", "/sbin", "/usr/sbin", "/usr/local/bin", "/usr/local/sbin"})
PASSED_OVER = {
    "system-packages": "system package and account commands",
    "shell": "shell and file commands",
    "programs": "other programs",
    "venv": "virtual environment set-up",
    "cache-mounts": "cache mounts",
    "copy-from": "files copied from another stage or image",
}

# Environment variables that don't change which files pip picks, by pip's rule that PIP_<OPTION> sets the option
# --<option> (https://pip.pypa.io/en/stable/topics/configuration/#environment-variables): the cache, what is printed,
# prompts, network patience, and where pip may write. Every other PIP_ name is an error.
_PIP_HARMLESS_ENV = frozenset(
    "PIP_NO_CACHE_DIR PIP_CACHE_DIR PIP_DISABLE_PIP_VERSION_CHECK PIP_ROOT_USER_ACTION PIP_NO_INPUT PIP_PROGRESS_BAR "
    "PIP_NO_COLOR PIP_DEFAULT_TIMEOUT PIP_TIMEOUT PIP_RETRIES PIP_QUIET PIP_VERBOSE PIP_NO_WARN_SCRIPT_LOCATION "
    "PIP_NO_COMPILE PIP_COMPILE PIP_BREAK_SYSTEM_PACKAGES PIP_NO_PYTHON_VERSION_WARNING".split()
)
# The same for uv (https://docs.astral.sh/uv/reference/environment/): the cache, bytecode, how files are linked,
# what is printed, network patience, where uv keeps Pythons and tools, the no-install/no-editable switches for
# first-party packages (which wheelgap skips either way), and UV_PROJECT_ENVIRONMENT, which only
# project commands use (a read `uv sync` refuses it itself, where it may change the environment), and
# UV_SYSTEM_CERTS, which picks where TLS certificates come from (a
# string in the uv 0.13.1 binary). UV_SYSTEM_PYTHON is read as --system. UV_VERSION isn't a uv setting
# (not in that reference, nor a string in the uv 0.13.1 binary): Dockerfiles use the name for the uv they install.
_UV_HARMLESS_ENV = frozenset(
    "UV_NO_CACHE UV_CACHE_DIR UV_COMPILE_BYTECODE UV_LINK_MODE UV_NO_PROGRESS UV_HTTP_TIMEOUT UV_HTTP_RETRIES "
    "UV_CONCURRENT_DOWNLOADS UV_CONCURRENT_BUILDS UV_CONCURRENT_INSTALLS UV_PYTHON_DOWNLOADS UV_PYTHON_INSTALL_DIR "
    "UV_TOOL_BIN_DIR UV_TOOL_DIR UV_INSTALL_DIR UV_BREAK_SYSTEM_PACKAGES UV_NO_INSTALL_PROJECT "
    "UV_NO_INSTALL_WORKSPACE UV_NO_INSTALL_LOCAL UV_NO_EDITABLE UV_PROJECT_ENVIRONMENT UV_SYSTEM_PYTHON "
    "UV_SYSTEM_CERTS UV_VERSION".split()
)
# `git clone` options that take the next word as their value, and those that take none (git's builtin/clone.c,
# up to --revision; a short option may also carry its value attached, as in `-bmain`).
_GIT_CLONE_VALUED = frozenset(
    "-b --branch -o --origin --depth -c --config --reference --reference-if-able -j --jobs --filter --template "
    "--separate-git-dir -u --upload-pack --shallow-since --shallow-exclude --server-option --bundle-uri --revision "
    "--ref-format".split()
)
_GIT_CLONE_SWITCHES = frozenset(
    "-v --verbose -q --quiet --progress --no-progress --reject-shallow --no-reject-shallow -n --no-checkout --checkout "
    "--bare --mirror -l --local --no-local --no-hardlinks --hardlinks -s --shared --no-shared --dissociate "
    "--single-branch --no-single-branch --no-tags --tags --shallow-submodules --no-shallow-submodules "
    "--recurse-submodules --no-recurse-submodules --recursive --also-filter-submodules --remote-submodules "
    "--no-remote-submodules --sparse --no-sparse -4 --ipv4 -6 --ipv6".split()
)
# The values uv takes for the settings above that take a fixed kind of value: a value outside it makes uv exit 1 or 2
# (1 for UV_PYTHON_DOWNLOADS) on the command that reads it (or, for a concurrency limit past the largest permit count,
# crash), so such a line is refused, on a uv command only (pip doesn't read UV_ variables). Each rule is (pattern,
# what uv takes, largest number or None). Checked against uv 0.13.7's parsers: a
# "boolish" switch takes y, yes, t, true, on, 1 and their opposites, in any capitals; a link mode is one of four
# lowercase words; UV_PYTHON_DOWNLOADS takes those words and 1 or 0 in any capitals; numbers take an optional "+"
# (a leading zero is fine), the timeout is a u64, the retries a u32, and a concurrency limit is at most 2**61 - 1.
_UV_BOOLISH = "(?ai:y|yes|t|true|on|1|n|no|f|false|off|0)"
_UV_NUMBER = r"\+?[0-9]+"
_UV_TRUE = ("y", "yes", "t", "true", "on", "1")  # the boolish values uv reads as true
_UV_DOWNLOADS_ON = ("auto", "automatic", "true", "1")  # the UV_PYTHON_DOWNLOADS values that let uv fetch a Python
_UV_VALUES: dict[str, tuple[str, str, int | None]] = {
    **dict.fromkeys(
        "UV_NO_CACHE UV_COMPILE_BYTECODE UV_NO_PROGRESS UV_BREAK_SYSTEM_PACKAGES UV_NO_INSTALL_PROJECT "
        "UV_NO_INSTALL_WORKSPACE UV_NO_INSTALL_LOCAL UV_NO_EDITABLE UV_SYSTEM_PYTHON UV_SYSTEM_CERTS".split(),
        (_UV_BOOLISH, "1, 0, true, false, yes, no, on or off", None),
    ),
    "UV_LINK_MODE": ("clone|copy|hardlink|symlink", "clone, copy, hardlink or symlink", None),
    "UV_PYTHON_DOWNLOADS": (
        "(?ai:auto|automatic|manual|never|true|false|1|0)",
        "auto, automatic, manual, never, true, false, 1 or 0",
        None,
    ),
    "UV_HTTP_TIMEOUT": (_UV_NUMBER, "a whole number of seconds up to 18446744073709551615", 2**64 - 1),
    "UV_HTTP_RETRIES": (_UV_NUMBER, "a whole number up to 4294967295", 2**32 - 1),
    **dict.fromkeys(
        ("UV_CONCURRENT_DOWNLOADS", "UV_CONCURRENT_BUILDS", "UV_CONCURRENT_INSTALLS"),
        (r"\+?0*[1-9][0-9]*", "a whole number from 1 to 2305843009213693951", 2**61 - 1),
    ),
}
# Read by uv's `uv pip` commands only (they are flags of those subcommands), so `uv sync` doesn't exit on a bad value.
_UV_PIP_ONLY = frozenset(("UV_SYSTEM_PYTHON", "UV_BREAK_SYSTEM_PACKAGES"))
# Settings uv reads only as the default of a flag (clap's `env`): with that flag on the command uv never parses the
# setting, so a value it refuses doesn't matter (uv 0.13.1). The other settings of _UV_VALUES are read through uv's
# environment options, which parse the value whatever the flags (`--no-cache` doesn't save a bad UV_NO_CACHE).
_UV_FLAG_SETTINGS = {
    "UV_SYSTEM_PYTHON": "--system",
    "UV_LINK_MODE": "--link-mode",
    "UV_COMPILE_BYTECODE": "--compile-bytecode",
    "UV_BREAK_SYSTEM_PACKAGES": "--break-system-packages",
}
# uv reads its number settings as unset when empty (parse_integer_environment_variable); its switches refuse "".
_UV_EMPTY_UNSET = frozenset(
    ("UV_HTTP_TIMEOUT", "UV_HTTP_RETRIES", "UV_CONCURRENT_DOWNLOADS", "UV_CONCURRENT_BUILDS", "UV_CONCURRENT_INSTALLS")
)
# Words that name a pip or uv configuration file: a command that isn't read and names one may be writing it.
_CONFIG_WORDS = (
    "pip.conf",
    "pip.ini",
    ".config/pip",
    "xdg/pip",
    ".pip/",
    "uv.toml",
    ".netrc",
    "pydistutils.cfg",
    "sitecustomize",
)
# git commands that change the files of a work tree, which may be the folder a command runs in or any folder above it.
_GIT_WRITES = frozenset(
    "checkout switch restore reset pull merge rebase cherry-pick revert stash apply am clean mv rm submodule".split()
)
# The folders the official python images' own Python is in: pip, python and pythonX.Y anywhere else (Debian's
# /usr/bin/python3, a Python an earlier line installed) are another Python.
_IMAGE_PYTHON_DIRS = frozenset({"/usr/local/bin"})
_VERSIONED_RE = re.compile(r"(?:pip|python)(\d+\.\d+)", re.ASCII)
# An installer run from inside another program's arguments: `node -e "…execSync('pip install x')"`, `ruby -e`,
# `sed 'e pip install x'`, `git -c alias.x='!pip install x' x`, `tar --checkpoint-action=exec=…`.
_HIDDEN_INSTALL_RE = re.compile(
    r"(?<![\w.-])(?:pip[0-9.]*|uv|poetry|pdm|pipenv|conda|mamba|micromamba|pipx|easy_install)(?![\w.-])"
    r".*?(?<![\w-])(?:install|download|wheel|sync|add|run|create)(?![\w-])|-m\s*pip\b",
    re.DOTALL,
)
# Commands whose arguments are files or package names, never a command line they run.
_NO_HIDDEN_COMMANDS = frozenset("cp mv ln install rm rmdir mkdir chmod chown chgrp touch".split())
# A file in a bin folder that is a Python, a pip or uv, and files Python reads at start-up.
_PYTHON_FILE_RE = re.compile(r"(?:python|pip|uv|uvx)[0-9.]*(?:-config)?|.*\.pth|(?:site|user)customize\.py", re.ASCII)
# Read-only probes: they don't install, so they don't need to be the image's Python.
_PIP_PROBES = ("--version", "-V", "list", "freeze", "show", "check", "help", "debug")
_PYTHON_PROBES = ("--version", "-V", "-VV")


def _over_python(path: str, venvs: Mapping[str, object]) -> bool:
    """Whether a path a RUN writes (absolute, normalised) may replace the Python or pip a later install runs: a
    Python, pip or uv in a bin folder (or the bin folder itself), anything under a Python's lib folder (its pip,
    its site-packages, a .pth file), or anything in a venv."""
    return (
        (posixpath.dirname(path) in _BIN_DIRS and _PYTHON_FILE_RE.fullmatch(posixpath.basename(path)) is not None)
        or path in _BIN_DIRS
        or re.search(r"/lib/python3[0-9.]*(?:/|$)", path) is not None
        or any(path == venv or path.startswith(venv + "/") for venv in venvs)
    )


def _startup_hook(name: str) -> bool:
    """Whether a file or folder named `name` in a folder on sys.path may run in a later pip: a module pip imports
    (_importable, .pth files among them) or the start-up hooks sitecustomize and usercustomize."""
    return _importable(name) or name.split(".")[0] in ("sitecustomize", "usercustomize")


def _copied_files(copy: _Copy) -> Iterator[tuple[str, str]]:
    """(folder in the image, name) for each entry a COPY from the build context puts at the top of where it lands:
    a file under its own name (or dest's), a folder's entries as they are on disk (Docker copies a folder's
    contents). Files the build context's .dockerignore leaves out are counted too: more, never fewer."""
    for rel, host, folder in copy.sources:
        if folder:
            try:
                names = sorted(entry.name for entry in host.iterdir())
            except OSError:
                names = []
            for name in names:
                yield copy.dest, name
        elif copy.into:
            yield copy.dest, posixpath.basename(rel.rstrip("/"))
        else:
            yield posixpath.dirname(copy.dest), posixpath.basename(copy.dest)


def _copy_over_python(
    copy: _Copy, path_dirs: Collection[str], import_dirs: Collection[str], venvs: Mapping[str, object]
) -> str | None:
    """For a COPY from the build context, the first path it puts where a later install's pip, Python or uv would use
    it, as _over_python reads a RUN's write: a Python, pip or uv in a bin folder or a folder on PATH, anything under a
    Python's lib folder (site-packages, a .pth file), a venv or a user site (~/.local), or, in a folder on PYTHONPATH,
    sitecustomize, usercustomize or a module pip imports. A folder copied over a whole tree (`COPY rootfs/ /`) is
    looked at file by file on disk."""
    path_dirs = set(path_dirs) | _BIN_DIRS
    starts = (*venvs, "/root/.local", *import_dirs)

    def hit(path: str) -> bool:
        folder, name = posixpath.split(path)
        return (
            (folder in path_dirs and _PYTHON_FILE_RE.fullmatch(name) is not None)
            or re.search(r"/lib/python3[0-9.]*(?:/|$)|/(?:site|dist)-packages(?:/|$)|^/home/[^/]+/\.local(?:/|$)", path)
            is not None
            or any(path == venv or path.startswith(venv.rstrip("/") + "/") for venv in (*venvs, "/root/.local"))
            or any(folder == d and _startup_hook(name) for d in import_dirs)
        )

    for folder, name in _copied_files(copy):
        if hit(path := posixpath.join(folder, name)):
            return path
    # A folder copied above those folders: `COPY rootfs/ /`, `COPY usr/ /usr/`.
    for _rel, host, is_folder in copy.sources:
        above = any(d == copy.dest or d.startswith(copy.dest.rstrip("/") + "/") for d in (*path_dirs, *starts))
        if is_folder and (above or copy.dest.rstrip("/") in ("", "/usr", "/usr/local", "/usr/lib", "/home")):
            for dirpath, dirnames, filenames in os.walk(host):
                dirnames.sort()
                for name in sorted(filenames + dirnames):
                    rel = Path(dirpath, name).relative_to(host).as_posix()
                    if hit(path := posixpath.join(copy.dest, rel)):
                        return path
    return None


def _write_targets(first: str | None, words: Sequence[_Word], clone: str | None) -> list[str]:
    """The files and folders a command may write into, as written (relative to the folder it runs in): every operand
    of cp, mv, rsync, install, ln and cpio; tar's and unzip's -C / -d / -t folder and, as they may extract there, the
    working folder; curl's -o and --output-dir and wget's -O and -P, else the working folder; git clone's folder."""
    texts = [word.text for word in words[1:]]
    if first in ("cp", "mv", "rsync", "install", "ln", "tar", "bsdtar", "unzip", "cpio"):
        targets = [
            text[2:] if text.startswith(("-C", "-d", "-t")) and len(text) > 2 else text
            for text in texts
            if not text.startswith("-") or text[2:3]
        ]
        return [*targets, "."] if first in ("tar", "bsdtar", "unzip", "cpio") else targets
    if first in ("curl", "wget"):
        flags: tuple[str, ...] = (
            ("-o", "--output", "--output-dir")
            if first == "curl"
            else ("-O", "--output-document", "-P", "--directory-prefix")
        )
        targets = [texts[i + 1] for i, text in enumerate(texts[:-1]) if text in flags]
        targets += [text.partition("=")[2] for text in texts if text.partition("=")[0] in flags and "=" in text]
        return [*targets, "."]  # -O, --remote-name and wget's default write into the working folder
    if clone is not None:
        return [clone]
    return []


# Where Python finds code it runs at start-up, before pip: a folder on PYTHONPATH (sitecustomize, usercustomize, a
# module pip imports), the user site under PYTHONUSERBASE (lib/pythonX.Y/site-packages, .pth files there) and the
# whole of PYTHONHOME.
_STARTUP_PATH_VARIABLES = ("PYTHONPATH", "PYTHONUSERBASE", "PYTHONHOME")


def _landed_in(copy: _Copy, folder: str) -> list[str]:
    """The names a COPY from the build context puts directly in `folder`: a file under its own name, and the entries
    on disk of a copied folder whose contents land there, or in a folder above it."""
    names = [name for at, name in _copied_files(copy) if at == folder]
    if _within(folder, {copy.dest}) and folder != copy.dest:
        rel = posixpath.relpath(folder, copy.dest)
        for _rel, host, is_folder in copy.sources:
            if is_folder and (host / rel).is_dir():
                names += sorted(entry.name for entry in (host / rel).iterdir())
    return names


def _copy_reaches(copy: _Copy, base: str) -> bool:
    """Whether a COPY from the build context puts anything inside `base`."""
    if _within(copy.dest, {base}):
        return True
    if not _within(base, {copy.dest}):
        return False
    rel = posixpath.relpath(base, copy.dest)
    for _rel, host, is_folder in copy.sources:
        if is_folder and (host / rel).exists():
            return True
        if not is_folder and (posixpath.join(copy.dest, posixpath.basename(_rel)) if copy.into else copy.dest) == base:
            return True
    return False


def _python_path_problem(
    install_line: int,
    settings: Mapping[str, tuple[str, list[str] | None]],
    cwd: str | None,
    copies: Sequence[_Copy],
    writes: Sequence[tuple[int, str]],
    mentions: Sequence[tuple[int, str, str | None]],
) -> str | None:
    """Why an install can't be answered because Python may run code at start-up that changes what pip does, or None.
    `settings` maps PYTHONPATH, PYTHONUSERBASE and PYTHONHOME to (where it was set, its entries as written, or None
    when they can't be read) as the install sees them, from ENV, ARG and the RUN itself. Python reads a relative entry
    against the folder pip runs in (`cwd`), and an empty one (`/x:`, `:/x`) as that folder itself. `copies`, `writes`
    and `mentions` are what came before the install, in any order with the settings: a file a COPY put in one of those
    folders counts however late the setting comes."""
    for name, (where, entries) in settings.items():
        if entries is None:
            return (
                f"{name} is set {where} to a value wheelgap can't read, and Python runs code from there before pip on "
                f"line {install_line}"
            )
        if cwd is None and any(not entry.startswith("/") for entry in entries):
            return (
                f"{name} is set {where} to a folder relative to the one pip runs in (an empty entry is that folder), "
                f"and the folder of the install on line {install_line} isn't known"
            )
        if not any(entries):
            continue  # set empty (`PYTHONPATH=`): Python ignores it
        folders = list(dict.fromkeys(posixpath.normpath(posixpath.join(cwd or "/", entry)) for entry in entries))
        for folder in folders:
            for copy in copies:
                if copy.error is not None:
                    continue
                if copy.foreign is not None:
                    hit = _within(copy.dest, {folder}) or _within(folder, {copy.dest})
                elif name == "PYTHONPATH":
                    # A hook in the folder, or a file at the entry itself: a zip (.zip, .egg) Python imports from.
                    hit = any(_startup_hook(entry) for entry in _landed_in(copy, folder)) or any(
                        posixpath.join(at, entry) == folder for at, entry in _copied_files(copy)
                    )
                else:
                    hit = _copy_reaches(copy, folder)
                if hit:
                    return (
                        f"line {copy.line}: this COPY puts files in {folder}, which {name} (set {where}) makes Python "
                        f"read at start-up, before pip on line {install_line} runs: code there (a sitecustomize, a "
                        ".pth file, a module pip imports) may change what pip installs"
                    )
            for line, written in writes:
                if _within(written, {folder}) or _within(folder, {written}):
                    return (
                        f"line {line}: this line may write files into {folder}, which {name} (set {where}) makes "
                        f"Python read at start-up, before pip on line {install_line} runs"
                    )
            for line, text, cwd in mentions:
                if not (text.startswith("/") or cwd is not None):
                    continue
                path = posixpath.normpath(posixpath.join(cwd or "/", text))
                at, base = posixpath.split(path)
                if (name == "PYTHONPATH" and ((at == folder and _startup_hook(base)) or path == folder)) or (
                    name != "PYTHONPATH" and _within(path, {folder})
                ):
                    return (
                        f"line {line}: this line writes {_shown(path, 80)}, which {name} (set {where}) makes Python "
                        f"read at start-up, before pip on line {install_line} runs"
                    )
    return None


def _image_name(image: str) -> str:
    """The repository of an image reference, without its tag or digest."""
    image = image.split("@", 1)[0]
    return image.rpartition(":")[0] if ":" in image.rsplit("/", 1)[-1] else image


def _expand_known(text: str, env: Mapping[str, str]) -> str:
    """`text` with $NAME and ${NAME} replaced where `env` knows NAME, as BuildKit expands an ENV value with the
    values before it; the rest (an unknown name, a modifier, $PATH when PATH isn't known) is left as written."""
    return _VAR_REF_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), text)


def _expand_word(text: str, env: Mapping[str, str]) -> tuple[str, bool] | None:
    """`text` expanded as BuildKit expands an ENV/ARG value (outside single quotes) with `env`, returning
    `(value, had_unknown_expansion)` or None when quoting or escapes can't be read."""
    try:
        return _ShellLexer(text, raw_quotes=False, raw_escapes=False, env=env).word()
    except (_LexError, RecursionError):
        return None


_SHELL_RE = re.compile(
    r'\[\s*"(?:/bin/|/usr/bin/)?(?:sh|bash|dash|ash)"\s*,(?:\s*"(?:-[euxo]+|pipefail)"\s*,)*\s*"-[euxo]*c"\s*\]'
)


def _config_folder(path: str) -> bool:
    """Whether a folder (absolute, normalised) is or holds one pip reads a config file from (see _CONFIG_PARENTS)."""
    return path in _CONFIG_PARENTS or (path.startswith("/home/") and path.count("/") == 2)


def _installer_setting(name: str) -> bool:
    """Whether an environment variable is a pip or uv setting that may change what is installed. pip reads a name
    that starts with PIP_ (in capitals) and lowercases the rest; uv's names are all capitals."""
    return name.startswith(("PIP_", "UV_")) and name.upper() not in _PIP_HARMLESS_ENV | _UV_HARMLESS_ENV


def _uv_value_problem(name: str, value: str | None) -> str | None:
    """Why a value of a UV_ setting makes uv exit (1 or 2), as a message naming the setting, the value and the values uv
    takes; None when the value is one uv takes, when the setting has no rule, or when the value isn't known."""
    rule = _UV_VALUES.get(name)
    if rule is None or value is None or (value == "" and name in _UV_EMPTY_UNSET):
        return None
    pattern, takes, largest = rule
    # The length first: int() refuses a string of more than 4300 digits.
    digits = value.lstrip("+").lstrip("0")
    if re.fullmatch(pattern, value) and (
        largest is None or (len(digits) <= len(str(largest)) and int(digits or "0") <= largest)
    ):
        return None
    return f"{name}={value} is not a value uv takes: {takes}"


def _uv_reads(name: str, install: _Install) -> bool:
    """Whether the uv command of `install` reads the UV_ setting `name` (pip reads none of them): not when the
    command gives the flag the setting is the default of (_UV_FLAG_SETTINGS)."""
    return (
        install.uv
        and not (install.sync and name in _UV_PIP_ONLY)
        and _UV_FLAG_SETTINGS.get(name) not in install.uv_flags
    )


@dataclass
class InputsReport:
    """What --dockerfile-inputs didn't read, for the caller to say: the answer is the packages of the install lines
    wheelgap can read, and this is the rest."""

    # RUN lines passed over because nothing on them installs Python packages with pip or uv, by class (the keys of
    # PASSED_OVER, and "installer-tools").
    passed_over: dict[str, list[int]] = field(default_factory=dict)
    programs: list[str] = field(default_factory=list)  # the programs of the "programs" class, in order
    # (line, spelling, the command, len(warnings), len(unseen)) for each command that runs the project's own code
    # (_project_script), in order: a warning at that place, worded by whether an install it may change comes after it.
    scripts: list[tuple[int, str, str, int, int]] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)  # what the "installer-tools" lines install
    # (line, what it runs) for lines that may install Python packages wheelgap can't see: a script, make, a program
    # it doesn't know. The answer doesn't cover them, and the caller must say so where it can't be missed.
    warnings: list[tuple[int, str]] = field(default_factory=list)
    notes: list[tuple[int, str, str]] = field(default_factory=list)  # (line, kind, message)
    # (line, the requirements a `pip install NAME...` on it names, whether uv installs them), in order.
    named: list[tuple[int, list[str], bool]] = field(default_factory=list)
    # The -r files of the install each entry of `named` comes from, in order: pip applies their option lines (and the
    # -c lines inside them) to the requirements named on the line too (sources.parse_named_requirements).
    named_files: list[tuple[Path, ...]] = field(default_factory=list)
    # (line, the instruction) for each COPY --from that may bring Python packages built in another stage or image:
    # warnings like `warnings`, since the answer doesn't cover them.
    copied: list[tuple[int, str]] = field(default_factory=list)
    # (line, what the line does) for every warning, in the order the lines run: an install after one is an error.
    unseen: list[tuple[int, str]] = field(default_factory=list)
    # (line, name) for each Python package a system package command installs (apk add py3-yaml, apt-get install
    # python3-numpy): pip keeps one that satisfies a requirement, where wheelgap checks a fresh install.
    system_python: list[tuple[int, str]] = field(default_factory=list)
    pytorch_lines: list[int] = field(default_factory=list)
    # For names this run can't check: the original foreign-index line, by canonical name in each input.
    pytorch_named: dict[int, dict[str, int]] = field(default_factory=dict)
    pytorch_files: dict[Path, dict[str, int]] = field(default_factory=dict)
    projects: set[Path] = field(default_factory=set)  # files read as metadata, not as -r files

    def passed(self, kind: str, number: int) -> None:
        lines = self.passed_over.setdefault(kind, [])
        if number not in lines:
            lines.append(number)

    def warn(self, number: int, what: str) -> None:
        """A line that runs `what`, which wheelgap can't see into."""
        what = redact(what)
        self.warnings.append((number, what))
        self.unseen.append((number, f"runs {what}"))


@dataclass
class _Install:
    """One `pip install` or `uv pip install` command of a RUN."""

    uv: bool
    files: list[str]
    constraints: list[str]
    prefer_binary: bool
    names: list[str]  # requirements written on the command line: `pip install NAME==VERSION`
    cwd: str | None  # the folder a relative FILE is in, or None with cwd_error
    cwd_error: str | None
    seen: int = 0  # how many of the reader's mentions come before it
    unseen: int = 0  # how many lines wheelgap can't see into come before it (InputsReport.unseen)
    mounts: tuple[str, ...] = ()  # the folders a cache or tmpfs mount covers while it runs
    globs: tuple[str, ...] = ()  # unquoted `name[extra]` words, which the shell expands if a file in cwd matches
    module: bool = False  # `python -m pip`, which imports from the working folder first
    created: int = 0  # how many of the reader's `created` come before it
    no_deps: bool = False
    upgrade: bool = False  # --upgrade/-U, which replaces a version already in the image
    env: str | None = None  # the venv it installs into (a `python -m venv` folder), or None for the image's Python
    scripts: int = 0  # how many commands that run the project's own scripts come before it (InputsReport.scripts)
    project: bool = False  # pip installs the local project at .
    sync: bool = False  # `uv sync`, which installs the lock beside pyproject.toml in its working folder
    sync_no_dev: bool = False  # `uv sync --no-dev`
    no_python_downloads: bool = False  # `uv sync --no-python-downloads`, which stops uv fetching a Python a pin names
    uv_flags: tuple[str, ...] = ()  # the _UV_FLAGS read after `install` or `sync`, by canonical name, in order
    uv_env: frozenset[str] = frozenset()  # the UV_ settings this RUN sets, for _uv_env_problem
    # The UV_ settings of _UV_VALUES this RUN sets (or unsets) for it, whose ENV or ARG value it then doesn't read.
    uv_run: frozenset[str] = frozenset()
    # PYTHONPATH, PYTHONUSERBASE and PYTHONHOME as this RUN sets them (inline or exported): each one's entries as
    # written, relative ones and empty ones (the working folder) included; None when the value isn't known. For
    # _python_path_problem, with the ENV and ARG ones.
    python_env: dict[str, list[str] | None] = field(default_factory=dict)
    writes: int = 0  # how many of the reader's folder_writes come before it
    pytorch: bool = False  # the explicit requirements on the exact approved index form, with no lookup


def _up_the_tree(folder: str) -> Iterable[str]:
    """`folder` and each folder above it, to the root."""
    while True:
        yield folder
        if folder == "/":
            return
        folder = posixpath.dirname(folder)


def _npm_install_folder(texts: list[str], cwd: str) -> tuple[str, bool] | None:
    """(The folder npm runs an install in, whether an explicit `--prefix`/`-C` chose it): the option's value
    resolved against the RUN's folder, else that folder. npm takes an explicit prefix as given, but without one it
    uses the nearest folder up the tree with a package.json as the project. None when the value isn't a literal
    path npm would read: a package.json can't be ruled out then."""
    folder, explicit = cwd, False
    for index, text in enumerate(texts):
        value = None
        if text in ("--prefix", "-C") and index + 1 < len(texts):
            value = texts[index + 1]
        elif text.startswith("--prefix=") or text.startswith("-C="):
            value = text.partition("=")[2]
        if value:
            # Not `~`: the shell expands it to a home folder wheelgap doesn't know.
            if not re.fullmatch(r"[A-Za-z0-9_./-]+", value, re.ASCII):
                return None
            folder, explicit = posixpath.normpath(posixpath.join(cwd, value)), True
    return folder, explicit


def _local_npm_spec(word: str) -> bool:
    """A package argument that installs the project's own code rather than a registry package: a path
    (`./tools/x`, `file:../lib`), a local tarball (`dist/app-1.0.0.tgz`, which npm resolves as a `file:` even
    without a path character at the front) or a `file:` alias (`mylib@file:../lib`)."""
    return word.startswith((".", "/", "~", "file:")) or word.endswith((".tgz", ".tar.gz")) or "@file:" in word


def _project_script(base: str, texts: list[str], stdin: bool = False, npm_project_empty: bool = False) -> str | None:
    """How this command runs the project's own code (`npm run`, `npx`, `cmake -P`), or None if it doesn't. Where an
    option's value may stand before the command word (`npm --prefix web run build`, `go -C app run .`), any word
    counts, so a doubtful command is a script: a warning, never a pass. `stdin`: the command reads its input from a
    redirect or a pipe, which an interpreter runs as a script."""
    if base == "corepack" and texts and texts[0] in ("npm", "npx", "yarn", "pnpm"):
        return _project_script(texts[0], texts[1:], stdin, npm_project_empty)
    if stdin and base in ("node", "ruby", "php"):
        return base  # `node < setup.js`: the script comes from the redirect or the pipe
    words = [text for text in (texts[: texts.index("--")] if "--" in texts else texts) if not text.startswith("-")]
    # For the runners that take a script's name, the command word is the first that isn't an option's value
    # (`yarn --cwd web build` runs `build`); for the others any word counts.
    if base in _OPTION_VALUES:
        named, skip = [], False
        for text in texts[: texts.index("--")] if "--" in texts else texts:
            if skip:
                skip = False
            elif text in _OPTION_VALUES[base]:
                skip = True
            elif not text.startswith("-"):
                named.append(text)
        words = named
    if base == "npx":
        return base
    for program, commands in (
        ("npm", _NPM_SCRIPT_COMMANDS),
        ("go", _GO_SCRIPT_COMMANDS),
        ("cargo", _CARGO_SCRIPT_COMMANDS),
    ):
        if base == program and (command := next((word for word in words if word in commands), None)):
            return f"{program} {command}"
    scripts_off = "--ignore-scripts" in texts or "--mode=skip-build" in texts
    # A global install of named packages (`npm install -g pnpm@9`, `yarn global add serve`) runs those packages'
    # scripts, not the project's, as a system package's do: a plain program. With no package named (`npm install -g`)
    # or a local one (`npm install -g ./tools/x`) it installs the project's own code.
    global_install = any(text in ("-g", "--global", "--location=global") for text in texts) or (
        base == "yarn" and "global" in words
    )
    # npm runs the root package.json's lifecycle scripts only for an install with no package named: a local
    # `npm install`/`i`/`add` of named packages is a plain program for the same reason a global one is (#725) —
    # but only while no package.json can be in its working folder, since a project's workspaces and file:
    # dependencies are the project's own code, and the pass-over can't rule those out without reading the file.
    npm_named_install = (
        base == "npm"
        and npm_project_empty
        and next((word for word in words if word in _LIFECYCLE_COMMANDS["npm"]), None) in ("install", "i", "add")
    )
    packages = [word for word in words if word not in ("global", *_LIFECYCLE_COMMANDS.get(base, ()))]
    if (global_install or npm_named_install) and packages and not any(_local_npm_spec(word) for word in packages):
        scripts_off = True
    if base in _LIFECYCLE_COMMANDS and not scripts_off:
        if command := next((word for word in words if word in _LIFECYCLE_COMMANDS[base]), None):
            return f"{base} {command}"
        if base == "yarn" and not words and not (texts and all(text in _NODE_PROBES for text in texts)):
            return "yarn"  # a bare `yarn` (`yarn --frozen-lockfile`) installs
    if base in _RUNNER_COMMANDS and words and words[0] not in _RUNNER_COMMANDS[base]:
        return f"{base} {words[0]}"
    if base == "node" and not all(text in _NODE_PROBES for text in texts):
        return "node"
    if base == "cmake" and texts and texts[0] != "-E" and not all(text in _PROBES["cmake"] for text in texts):
        return next(
            (f"cmake {flag}" for flag in ("-P", "--build", "--install", "--workflow") if flag in texts), "cmake"
        )
    if base == "bundle" and texts[:1] == ["config"]:
        return None  # Bundler config reads or writes settings without evaluating the Gemfile.
    if base in _PROBES and base != "cmake" and texts and not all(text in _PROBES[base] for text in texts):
        return base
    return None


# Flags of `pip uninstall` and `uv pip uninstall` that don't change which packages are removed or from where.
_PIP_UNINSTALL_FLAGS = frozenset(_PIP_GLOBAL_FLAGS) | {"-y", "--yes", "-v", "--verbose", "--break-system-packages"}
_UV_PIP_UNINSTALL_FLAGS = frozenset({"--system", "--break-system-packages", "-q", "--quiet", "-v", "--verbose"})


def _uninstalls_installer_tools(args: list[_Word], uv: bool) -> bool:
    """True for `pip uninstall -y pip setuptools wheel` and the like: it removes only installer tools.

    A hardening step in a final stage, and harmless to the answer: it changes no package that was installed. Any
    other name (a dependency wheelgap answers for), a requirements file, a version, a flag that isn't known to be
    harmless or a value wheelgap can't read gives False, and the line is refused as before.
    """
    allowed = _UV_PIP_UNINSTALL_FLAGS if uv else _PIP_UNINSTALL_FLAGS
    names = []
    value_next = False  # the word after `--root-user-action` is its value
    for word in args:
        if not word.exact:
            return False
        text = word.text
        if value_next:
            value_next = False
            continue
        if text.startswith("-"):
            if not uv and text == "--root-user-action":
                value_next = True
            elif text not in allowed and not (not uv and text.startswith("--root-user-action=")):
                return False
            continue
        if _requirement_name(text) not in _INSTALLER_TOOLS or not re.fullmatch(r"[A-Za-z0-9._-]+", text):
            return False
        names.append(text)
    return bool(names)


def _requirement_name(text: str) -> str | None:
    """The normalised project name of a requirement written on a command line, or None if it isn't a plain one."""
    m = re.fullmatch(
        r"([A-Za-z0-9][A-Za-z0-9._-]*)(\[[A-Za-z0-9._,-]*\])?\s*((?:[<>=!~]=?|===)[A-Za-z0-9.*+!,<>=~ -]+)?", text
    )
    return re.sub(r"[-_.]+", "-", m.group(1)).lower() if m else None


class _RunReader:
    """Reads the RUN instructions of the stages --dockerfile-inputs follows. Each command of a RUN is one of: a pip
    or uv install that is read (`installs`), a command that can't install Python packages (passed over, by class),
    a command wheelgap can't see into (a warning), or one that installs in a way that isn't read (a DockerfileError).
    """

    def __init__(
        self,
        report: InputsReport,
        pythons: tuple[str, ...] | None = None,
        image_read: bool = True,
        copies: list[_Copy] | None = None,
        dirs: set[str] | None = None,
    ) -> None:
        self.report = report
        # The COPY instructions and image folders so far: the list the stage loop appends to, read as of each RUN.
        self.copies = copies if copies is not None else []
        self.dirs = dirs if dirs is not None else set()
        # The Pythons the check is for (-p, else the image's), and whether the image was read (an official python
        # image, whose own Python is in /usr/local/bin) or -p/-t stand in for it. None: not known.
        self.pythons = pythons
        self.image_read = image_read
        # Folders `python -m venv` made, with the X.Y of the Python that made them (None: the image's own).
        self.venvs: dict[str, str | None] = {}
        self.cleared: dict[str, int] = {}  # how many times `python -m venv --clear` emptied each of them
        # Where a bare `pip`, `python` or `uv` comes from: None for the image's own, ("venv", folder) for a venv's
        # bin put first on the PATH, ("unknown", why) for a folder wheelgap knows nothing about.
        self.path: tuple[str, str] | None = None
        self.ambiguous: dict[str, int] = {}  # names an ENV and then an ARG set, by the ARG's line
        # The UV_ names an ENV or ARG put in the environment: a RUN's bare `NAME=value` changes what uv sees for them.
        self.uv_names: set[str] = set()
        # Folders an ENV HOME or XDG_CONFIG_* makes pip read a config file from, besides _CONFIG_PARENTS.
        self.config_dirs: set[str] = set()
        self.system_before = 0  # how many of report.system_python come before the last install read
        # (line, word, folder) for each word of a command that wasn't read and may name a file it writes.
        self.mentions: list[tuple[int, str, str | None]] = []  # with the folder the command ran in, if known
        self.config_error: str | None = None  # a command that may have written a pip or uv config file
        # A command that names a pyproject.toml, which may write the [tool.uv] table uv pip install reads (pip doesn't).
        self.uv_config_error: str | None = None
        # (line, word, folder) for each word of a mkdir, touch, ln or install that wasn't read: names it may create.
        self.created: list[tuple[int, str, str | None]] = []
        # (line, folder) for each folder a cp, mv, rsync, install, ln, tar or unzip may write files into, by name or
        # by -C / -d / -t: what it puts there isn't known.
        self.folder_writes: list[tuple[int, str]] = []

    def read(
        self,
        number: int,
        instruction: str,
        args: str,
        env: Mapping[str, str],
        workdir: str | None,
        workdir_error: str | None,
        uv_system: bool,
        arg_values: Mapping[str, bool] | None = None,
        bash: bool = False,
        body: str = "",
    ) -> list[_Install]:
        """The installs of one RUN, in order. `arg_values` names the variables in `env` that are ARGs, with whether
        --build-arg gave the value: an install that uses one gets a note, since another build may set another.
        `bash` says the SHELL is bash, and `body` is the text of the RUN's heredocs."""

        def stop(message: str) -> NoReturn:
            raise DockerfileError(f"line {number}: {message}")

        rest = _args_after_flags(args, "\\").strip(_GO_SPACES)
        if not args.endswith(rest) or any(c in args[: len(args) - len(rest)] for c in "\"'\\"):
            stop("RUN flags with quotes or escapes aren't read by --dockerfile-inputs")
        mounts = set()
        covered: list[str] = []  # the folders a cache or tmpfs mount puts other files in while the RUN runs
        unknown_mount: str | None = None
        for flag in args[: len(args) - len(rest)].split():
            if flag.startswith("--mount="):
                # type= defaults to bind (instructions/commands_runmount.go, parseMount).
                fields = dict(part.partition("=")[::2] for part in flag.removeprefix("--mount=").split(","))
                mounts.add(fields.get("type", "bind"))
                if "$" in fields.get("type", ""):
                    stop("RUN --mount with a variable for its type isn't read by --dockerfile-inputs")
                if fields.get("type") in ("cache", "tmpfs"):
                    at = next((fields[key] for key in ("target", "dst", "destination") if key in fields), "")
                    at = _VAR_REF_RE.sub(lambda m: env.get(m.group(1) or m.group(2), "$?"), at)
                    if not at or "$" in at or (not at.startswith("/") and workdir is None):
                        unknown_mount = f"wheelgap can't tell which folder `{_shown(flag, 60)}` covers"
                    else:
                        covered.append(posixpath.normpath(posixpath.join(workdir or "/", at)))
            elif not flag.startswith(("--network=", "--security=")):
                stop(f"RUN {flag.split('=')[0]} isn't a RUN flag --dockerfile-inputs reads")
        if mounts & {"cache", "tmpfs"}:
            self.report.passed("cache-mounts", number)
        # A bind mount can put a requirements file in front of the RUN with no COPY, and a secret or an ssh agent
        # can carry an index's credentials or a pip.conf: an install under one isn't read.
        special = sorted(mounts - {"cache", "tmpfs"})
        parser: _Shell | None = None
        if _is_exec_form(instruction, rest):
            commands = [_Command(words=[_Word(item) for item in json.loads(rest)])]
        elif _heredocs(instruction):
            # The body isn't split into commands. Naming an installer anywhere in it is an error; otherwise it is a
            # line wheelgap can't see into.
            for word in re.findall(r"[A-Za-z0-9_./+-]+", f"{rest}\n{body}"):
                base = posixpath.basename(word)
                if _PIP_RE.fullmatch(base) or _PYTHON_RE.fullmatch(base) or base in _INSTALLERS or base == "uv":
                    stop(
                        f"this RUN's heredoc names {base}, and --dockerfile-inputs doesn't read heredoc scripts: it "
                        "can't tell what is installed"
                    )
            self.report.warn(number, "a heredoc script")
            # What the script writes isn't known: a later local npm install may find a package.json it made.
            self.mentions.append((number, "$(heredoc)", None))
            return []
        else:
            parser = _Shell(rest, env, bash)
            try:
                commands = parser.parse()
            except _ShellError as e:
                stop(f"this RUN has {e}, which --dockerfile-inputs doesn't read")
        # `sh -c 'COMMANDS'`: the string is a command line of its own, read like one in a command substitution.
        index = 0
        while index < len(commands):
            words = commands[index].words
            if (
                len(words) == 3
                and all(word.exact for word in words)
                and posixpath.basename(words[0].text) in _SHELLS
                and re.fullmatch(r"-[eux]*c", words[1].text)
            ):
                try:
                    inner_bash = posixpath.basename(words[0].text) == "bash"
                    inner = _Shell(words[2].text, parser.env if parser else {}, inner_bash).parse(nested=True)
                except _ShellError as e:
                    stop(f"this RUN has {e}, which --dockerfile-inputs doesn't read")
                commands[index : index + 1] = inner or [_Command(words=[_Word(":")])]
            else:
                index += 1
        installs: list[_Install] = []
        cwd, cwd_error = workdir, workdir_error
        depth = 0  # inside if, for, while, until or { }
        risky_setting: str | None = None
        # The UV_ settings of _UV_VALUES as this RUN leaves them for the commands after: exported ones (None: a value
        # wheelgap can't tell), shell variables not exported, and unset ones. Each uv command is checked against
        # these and its own `NAME=value` prefix, so a value only another command sees doesn't stop it.
        run_values: dict[str, str | None] = {}
        shell_values: dict[str, str | None] = {}
        run_unset: set[str] = set()
        allexport = False  # `set -a`: every variable set after it is exported
        # `export NAME` with no value marks NAME exported, so a value set after it reaches uv too.
        exported_names: set[str] = set()
        # Names a `declare -u`, `-i`, `-l`... may have given an attribute that changes any value set after it (bash's
        # `declare -i UV_LINK_MODE` makes `copy` 0): a value uv takes isn't credited for them, a refused one counts.
        altered: set[str] = set()
        value_problems: list[str] = []  # values uv refuses, on a uv command that reads them

        def settle(name: str, value: str | None, exported: bool, conditional: str | None, sets: bool = True) -> None:
            if name in altered and _uv_value_problem(name, value) is None:
                value = None  # a value wheelgap can't tell
            if conditional and _uv_value_problem(name, value) is None:
                return  # it may not run: a value uv refuses counts, but one it takes replaces nothing
            if value is None and _uv_value_problem(name, run_values.get(name, shell_values.get(name))) is not None:
                return  # a value wheelgap can't tell may be the refused one passed on
            if exported or allexport or name in exported_names or name in run_values or name in self.uv_names:
                run_values[name] = value
                run_unset.discard(name)
                shell_values.pop(name, None)
            else:
                shell_values[name] = value
                if sets and _uv_value_problem(name, value) is not None:
                    # The base image may export the name (wheelgap doesn't know its ENV): a refused value counts.
                    run_values[name] = value

        def forget(name: str) -> None:
            # `read NAME`, `for NAME in ...`, `printf -v NAME`: a value wheelgap can't tell, even in a branch (it may
            # run), so a value uv takes before it no longer replaces a refused ENV one; a refused one stays.
            if name in _UV_VALUES:
                settle(name, None, False, None)

        uv_settings: set[str] = set()  # the UV_ settings this RUN sets (for any command: read as set for all)
        python_env: dict[str, list[str] | None] = {}  # PYTHONPATH and the others as this RUN sets them (all installs)
        uv_installs: list[_Install] = []  # the uv installs of this RUN, which read those settings
        project_environment = False  # UV_PROJECT_ENVIRONMENT set on this RUN, which a read `uv sync` refuses
        no_downloads = False  # UV_PYTHON_DOWNLOADS set on this RUN to a value that turns Python downloads off
        names_installer = False  # a pip or uv command, read or not
        exited: str | None = None  # an `exit` or `return` before the command: it may never run
        image_path = self.path  # a RUN is a shell of its own: what it does to PATH ends with it
        groups = self._and_or_lists(commands)
        pytorch = _pytorch_requirements(rest, uv_system=uv_system)
        arithmetic = [
            m.group(1)
            for inner in _ARITHMETIC_RE.finditer(rest)
            for m in _ARITHMETIC_ASSIGN_RE.finditer(inner.group(1))
        ]
        arithmetic_uv = frozenset(name for name in arithmetic if name in _UV_VALUES)
        expanded = [m.group(1) for m in _EXPANSION_ASSIGN_RE.finditer(rest)] + arithmetic
        for name in expanded:
            if name.startswith("UV_"):
                uv_settings.add(name)
            if _installer_setting(name):
                risky_setting = name
        # `${NAME:=value}` and `$((NAME=...))` may set NAME anywhere on the RUN, and wheelgap doesn't follow where: for
        # each uv install, a value uv takes isn't credited, and a refused literal `${NAME:=value}` counts as exported.
        expanded_uv: dict[str, str | None] = {name: None for name in expanded if name in _UV_VALUES}
        for match in re.finditer(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?=([^}$`\"'\\]*)\}", rest):
            if match.group(1) in _UV_VALUES and _uv_value_problem(match.group(1), match.group(2)) is not None:
                expanded_uv[match.group(1)] = match.group(2)
        for index, command in enumerate(commands):
            words = list(command.words)
            assigns = list(command.assigns)
            conditional = None
            negated = False
            # Reserved words (2.4): what follows `if`, `then`, `do`... is a command like any other, but it may not run.
            while words and words[0].exact:
                reserved = words[0].text
                if reserved in ("if", "while", "until", "{"):
                    depth += 1
                elif reserved in ("fi", "done", "}"):
                    depth = max(depth - 1, 0)
                elif reserved == "!":
                    negated = True
                elif reserved not in ("then", "elif", "else", "do", "time"):
                    break
                words = words[1:]
            while words and words[0].assigns and words[0].exact is not None:  # `then NAME=value command`
                assigns.append((words[0].assigns, _Word(words[0].text.partition("=")[2], words[0].exact)))
                words = words[1:]
            first = words[0].text if words and words[0].exact else None
            if first in ("case", "function", "select", "coproc") or (parser is not None and parser.parens):
                # `case` patterns and function bodies aren't split into commands the way the shell runs them.
                what = first if first in ("case", "function", "select", "coproc") else "name()"
                self._opaque_structure(number, commands, str(what), stop)
                return []
            if first == "for":
                # `for NAME in ...`: NAME is set, and an `export NAME` before or after puts it in the environment.
                if len(words) > 1 and (not words[1].exact or _installer_setting(words[1].text)):
                    risky_setting = f"`for {_shown(words[1].text, 40)}`"
                    risky_setting += " may set any variable, PIP_ and UV_ ones too:" if not words[1].exact else ""
                if len(words) > 1 and words[1].text.startswith("UV_"):
                    uv_settings.add(words[1].text)
                if len(words) > 1 and words[1].exact and words[1].text in _UV_VALUES:
                    # Each value in the list may be the one left set; any other (no `in`, a word wheelgap can't
                    # read, `break`) isn't known.
                    for word in words[3:] if len(words) > 2 and words[2].text == "in" else []:
                        if word.exact and _uv_value_problem(words[1].text, word.text) is not None:
                            settle(words[1].text, word.text, False, "a `for` value")
                    forget(words[1].text)
                depth += 1
                continue
            if depth:
                conditional = "inside if, for, while or { }"
            elif command.nested:
                conditional = "inside a command substitution or `sh -c`"
            elif command.subshell:
                conditional = "inside ( )"
            elif groups[index]:
                conditional = groups[index]
            elif exited:
                conditional = f"after `{exited}` on the same RUN"
            elif negated:
                conditional = "negated with `!`, so the RUN succeeds only when it fails"
            # Wrappers that run the rest as the command.
            wrappers: list[str] = []
            while (
                words
                and words[0].exact
                and words[0].text
                in (
                    "sudo",
                    "exec",
                    "command",
                    "builtin",
                    "nice",
                    "nohup",
                    "env",
                )
            ):
                wrapper = words[0].text
                wrappers.append(wrapper)
                words = words[1:]
                if wrapper == "command" and words and words[0].text in ("-v", "-V"):
                    words = [_Word("type")]
                while wrapper == "env" and words and words[0].assigns:
                    assigns.append((words[0].assigns, _Word(words[0].text.partition("=")[2], words[0].exact)))
                    words = words[1:]
                if wrapper == "nice" and words and re.fullmatch(r"-n|--adjustment", words[0].text):
                    words = words[2:]  # `nice -n 10 CMD`
                elif wrapper == "nice" and words and re.fullmatch(r"-\d+|-n-?\d+|--adjustment=-?\d+", words[0].text):
                    words = words[1:]
                if wrapper in ("sudo", "env", "nice") and words and words[0].text.startswith("-"):
                    rest = " ".join(word.text for word in words)
                    words = [_Word(f"{wrapper} {rest}", exact=False)]
            prefixed = len(assigns)  # `NAME=value command`: for that command alone
            prefix: dict[str, str | None] = {}
            builtin = bool(words) and words[0].exact and words[0].text in _SETTING_BUILTINS
            # Before a POSIX special builtin (`:`, `eval`, `set`...) a NAME=value stays set in the shell: not in bash
            # (outside --posix), and not after `command` or `builtin`, which drop that.
            special_builtin = (
                not bash and not wrappers and bool(words) and words[0].exact and words[0].text in _SPECIAL_BUILTINS
            )
            # Whether this command can change the shell's variables. `env`, `sudo`, `nice`, `nohup` and `exec` run a
            # program, so `env NAME=value;` or `sudo export NAME=value` sets nothing; but `exec` with no command is a
            # special builtin, and a NAME=value before it stays in the shell (not after `command` or `builtin`, which
            # make it an ordinary one, or `builtin`, which dash doesn't have). dash has no `declare` or
            # `typeset`, and `local` fails outside a function. Such a command's values can still be refused (it may
            # be another shell than wheelgap thinks), but they replace nothing.
            shell_wrapped = any(
                w in ("sudo", "nice", "nohup", "env") or (w == "exec" and (words or i > 0))
                for i, w in enumerate(wrappers)
            )
            changes = not shell_wrapped and not (
                builtin and (words[0].text == "local" or (words[0].text in ("declare", "typeset") and not bash))
            )
            # A builtin's options: under POSIX sh (dash) `export -p NAME=value` and `readonly -p` only print, and any
            # other option is an error, so the command sets nothing wheelgap can count on; in bash only the options
            # that don't change a value (_PLAIN_SETTING_OPTIONS) are read, and any other one leaves the names with a
            # value wheelgap can't tell from then on.
            options = [w.text for w in words[1:] if re.fullmatch(r"[-+][A-Za-z]+", w.text)] if builtin else []
            plain = bash and all(
                o[0] == "-" and set(o[1:]) <= _PLAIN_SETTING_OPTIONS.get(words[0].text, set()) for o in options
            )
            changes = changes and (not options or plain)
            settles = conditional or (None if changes else "a command that doesn't set the shell's variables")
            named: list[str] = []
            if builtin:
                found, named, unknown = _named_variables(words)
                assigns += found
                if options and not plain:
                    altered.update(name for name, _ in found if name in _UV_VALUES)
                    altered.update(name for name in named if name in _UV_VALUES)
                if unknown is not None:
                    # `export $(cat .env | xargs)`, `export $X=value`: any name, PIP_ and UV_ settings among them.
                    risky_setting = f"`{words[0].text} {unknown}` may set any variable, PIP_ and UV_ ones too:"
            else:
                named, unknown = _set_by_command(words)
                if unknown is not None:
                    risky_setting = f"`{words[0].text} … {unknown}` may set any variable, PIP_ and UV_ ones too:"
            for name in named:
                if name.startswith("UV_"):
                    uv_settings.add(name)
                if _installer_setting(name):
                    risky_setting = name
                if builtin and name in shell_values:  # `export NAME` of a shell variable set before
                    settle(name, shell_values[name], True, settles)
                if builtin and name in _UV_VALUES:  # even in a branch: it may run, and a refused value then counts
                    exported_names.add(name)
                if not builtin:  # `read NAME`, `printf -v NAME`, `mapfile NAME`
                    forget(name)
            # `NAME=value X=$(false)` alone exits with the substitution's status, which may stop an `&&` list (and the
            # RUN) before the uv command: its values replace nothing.
            substituted = not words and any(not v.exact and ("$(" in v.text or "`" in v.text) for _, v in assigns)
            for position, (name, value) in enumerate(assigns):
                if name.startswith("UV_"):
                    uv_settings.add(name)
                if _installer_setting(name):
                    risky_setting = name
                if name in _UV_VALUES:
                    given = value.text if value.exact else None
                    if words and not builtin and not special_builtin and position < prefixed:
                        if name in altered and _uv_value_problem(name, given) is None:
                            given = None  # an attribute may change it
                        prefix[name] = given
                    else:
                        # bash keeps a prefix before `export` only in POSIX mode: there it may not stay set.
                        dropped = bash and position < prefixed
                        kept = "a prefix bash drops after the command" if dropped and not settles else settles
                        if substituted and not kept:
                            kept = "an assignment whose command substitution may fail"
                        # Before a special builtin, dash and ash keep the value as a shell variable, but bash (the
                        # /bin/sh of Fedora, RHEL and Amazon Linux images) exports it: read as exported.
                        settle(
                            name, given, (builtin and position >= prefixed) or special_builtin, kept, not shell_wrapped
                        )
                if name == "UV_PROJECT_ENVIRONMENT":
                    project_environment = True
                if name == "UV_PYTHON_DOWNLOADS" and (not value.exact or value.text.lower() not in _UV_DOWNLOADS_ON):
                    no_downloads = True
                if name == "PATH":
                    self.path = self._path_entry(value.text, f"line {number}")
                if name in _STARTUP_PATH_VARIABLES:
                    # Entries as written: Python reads a relative or empty one against the folder pip runs in.
                    known = value.exact and "$" not in value.text and python_env.get(name, []) is not None
                    python_env[name] = [*(python_env.get(name) or []), *value.text.split(":")] if known else None
            if words and words[0].exact and words[0].text == "unset" and not settles:
                operands = [word.text for word in words[1:]]
                if all(word.exact for word in words[1:]) and not any(
                    text.startswith("-") and "f" in text for text in operands
                ):
                    for name in operands:
                        if name in _UV_VALUES:
                            run_values.pop(name, None)
                            shell_values.pop(name, None)
                            exported_names.discard(name)
                            run_unset.add(name)
            if (
                changes
                and words
                and words[0].exact
                and words[0].text == "set"
                and any(  # `set -$FLAGS` or `set $OPTS` may be `set -a` too
                    not w.exact or re.fullmatch(r"-[A-Za-z]*a[A-Za-z]*", w.text) or w.text == "allexport"
                    for w in itertools.takewhile(lambda w: w.text != "--", words[1:])
                )
            ):
                allexport = True
            if first in ("exit", "return") and not command.nested and not command.subshell:
                exited = first
            if first == "hash" and any(word.text.startswith("-p") for word in words[1:]):
                # bash's `hash -p FILE NAME` makes NAME run FILE, whatever the PATH says.
                self.path = "unknown", f"line {number} sets where a command is found with `hash -p`"
            # Input from a redirect or a pipe: an interpreter with no script named runs it (`python < setup.py`).
            # `3< FILE` opens another file descriptor (its operator is "3<"), not the input.
            stdin = command.before == "|" or any(op in ("<", "<<<", "<>", "<&") for op, _ in command.redirects)
            if pytorch is not None:
                is_uv, pytorch_files, pytorch_names, uv_flags, no_deps = pytorch
                if is_uv:
                    if self.path is not None:
                        self._python("python", "python", cwd, "uv pip install", stop)
                    kind, detail = self._into(
                        (
                            "install",
                            _Install(
                                True,
                                [],
                                [],
                                False,
                                pytorch_names,
                                None,
                                None,
                                no_deps=no_deps,
                                pytorch=True,
                                uv_flags=uv_flags,
                            ),
                        ),
                        None,
                    )
                else:
                    self._python("pip", "pip", cwd, "pip install", stop)
                    kind, detail = self._into(
                        ("install", _Install(False, pytorch_files, [], False, pytorch_names, None, None, pytorch=True)),
                        self._environment("pip", cwd),
                    )
            else:
                kind, detail = self._classify(number, words, cwd, uv_system, stop, stdin) if words else ("shell", "")
            if kind in ("install", "installer-tools", "pip"):
                names_installer = True
            if isinstance(detail, _Install):
                if detail.uv:
                    uv_installs.append(detail)
                    sees = dict(run_values)
                    for name, given in prefix.items():
                        # A value wheelgap can't tell keeps a refused one: it may be that value passed on.
                        if given is not None or _uv_value_problem(name, sees.get(name)) is None:
                            sees[name] = given
                    for name, refused in expanded_uv.items():  # a `${NAME:=…}` or `$((NAME=…))` may have set it
                        if refused is not None or _uv_value_problem(name, sees.get(name)) is None:
                            sees[name] = refused
                    # Only a known value or an unset replaces the ENV's: an unknown one may pass a refused one on.
                    detail.uv_run = frozenset(n for n, v in sees.items() if v is not None) | (run_unset - prefix.keys())
                    value_problems += [
                        problem
                        for name, seen in sees.items()
                        if _uv_reads(name, detail) and (problem := _uv_value_problem(name, seen)) is not None
                    ] + [
                        f"$((…)) assigns {name}, which uv may refuse"
                        for name in arithmetic_uv
                        if _uv_reads(name, detail)
                    ]
                if detail.sync and no_downloads:
                    detail.no_python_downloads = True
                if detail.sync and project_environment:
                    stop(
                        "UV_PROJECT_ENVIRONMENT is set on this RUN, and `uv sync` may then install into an "
                        "environment with a Python --dockerfile-inputs doesn't know"
                    )
                if conditional:
                    stop(
                        f"`{_command_shown(command.words)}` is {conditional}, so --dockerfile-inputs can't tell "
                        "whether it runs"
                    )
                if special:
                    stop(
                        f"RUN --mount=type={special[0]} with an install isn't read by --dockerfile-inputs: it can "
                        "bring files or credentials the Dockerfile doesn't show"
                    )
                if any(operator.endswith("<") for operator, _ in command.redirects):
                    stop(
                        f"`{_command_shown(command.words)}` reads its input from a redirect, which --dockerfile-inputs "
                        "doesn't read"
                    )
                detail.cwd, detail.cwd_error, detail.seen = cwd, cwd_error, len(self.mentions)
                detail.writes = len(self.folder_writes)
                for name in dict.fromkeys(name for word in command.words for name in word.variables):
                    if name in (arg_values or {}) and name in env:
                        how = (
                            f"--build-arg {name}={env[name]}"
                            if (arg_values or {})[name]
                            else f"the default of ARG {name}={env[name]}; pass --build-arg if the build sets one"
                        )
                        self.report.notes.append((number, "arg-value", redact(f"this install uses {how}")))
                detail.unseen, detail.mounts = len(self.report.unseen), tuple(covered)
                detail.scripts = len(self.report.scripts)
                detail.created = len(self.created)
                if unknown_mount:
                    stop(f"{unknown_mount}, and it may hide the requirements file or put a pip config file in place")
                if config := next((folder for folder in covered if _config_folder(folder)), None):
                    stop(f"a cache or tmpfs mount over {config} may put a pip config file in place for this install")
                self.system_before = len(self.report.system_python)
                installs.append(detail)
            elif kind == "warning":
                assert isinstance(detail, str)
                self.report.warn(number, detail)
            elif kind == "project-scripts":
                assert isinstance(detail, tuple)
                spelling, shown_command = detail
                self.report.scripts.append(
                    (number, spelling, shown_command, len(self.report.warnings), len(self.report.unseen))
                )
            elif kind == "installer-tools":
                self.report.passed(kind, number)
                self.report.tools += [name for name in str(detail).split() if name not in self.report.tools]
            elif kind != "pip":
                self.report.passed(kind, number)
                if kind == "programs" and detail not in self.report.programs:
                    self.report.programs.append(str(detail))
            if first == "cd" and kind == "shell":
                target = words[1] if len(words) == 2 else None
                if conditional or command.subshell or target is None or not target.exact or target.text == "-":
                    cwd, cwd_error = (
                        None,
                        f"line {number}: the folder after `{_command_shown(words, *(w.text for w in words[1:2]))}` "
                        "isn't known",
                    )
                elif target.text.startswith("/"):
                    cwd, cwd_error = posixpath.normpath(target.text), None
                elif cwd is not None:
                    cwd = posixpath.normpath(posixpath.join(cwd, target.text))
            elif first in ("pushd", "popd"):
                cwd, cwd_error = None, f"line {number}: the folder after `{first}` isn't known"
            elif first in (".", "source") and kind == "venv":
                # `. /venv/bin/activate` puts the venv's bin first on the PATH.
                self.path = self._path_entry(posixpath.dirname(words[1].text), f"line {number}", cwd)
            # What this command may write to. A command that only reads can't change the files it names.
            written = [target.text for operator, target in command.redirects if ">" in operator]
            anywhere = False
            if first in ("update-alternatives", "alternatives") and kind == "system-packages":
                # `--install LINK NAME PATH PRIORITY`: the link it makes may be the Python the install runs.
                written += [word.text for word in words[1:] if word.text.startswith("/")]
            if kind not in ("install", "pip", "system-packages") and first not in _UNCHANGING_COMMANDS:
                written += [word.text for word in words[1:]]
                if words and (folder := self._writes_folder(words)):
                    written.append(folder if folder.startswith("/") or cwd is not None else "/")
                    anywhere = folder == "/"  # git: any file of the work tree, which the config check leaves out
                elif words and (folder := self._clone_folder(words)):
                    written.append(folder)  # the clone's folder, which its URL alone doesn't name
            self.mentions += [(number, text, cwd) for text in written]
            if words:
                for folder in _write_targets(first, words, self._clone_folder(words)):
                    if folder.startswith("/") or cwd is not None:
                        self.folder_writes.append((number, posixpath.normpath(posixpath.join(cwd or "/", folder))))
                    else:
                        self.folder_writes.append((number, "/"))  # relative to a folder that isn't known: anywhere
            if first in ("mkdir", "touch", "ln", "install"):
                self.created += [(number, word.text, cwd) for word in words[1:] if not word.text.startswith("-")]
            sources_only = (
                [word.text for word in words[1:-1]] if first in ("cp", "mv", "ln", "install", "rsync") else []
            )
            for text in (written[:-1] if anywhere else written) if kind not in ("install", "pip", "venv") else ():
                folder = posixpath.normpath(posixpath.join(cwd or "/", text)) if text.startswith("/") or cwd else ""
                # cp, mv, ln, install and rsync write their last argument (or into it); the others what they name.
                if folder and folder != "/" and text not in sources_only and _over_python(folder, self.venvs):
                    self.report.unseen.append(
                        (number, f"writes {text}, which may replace the Python or pip a later install runs")
                    )
                if _names_config(text):
                    self.config_error = (
                        f"line {number}: `{_command_shown(command.words)}` names {_shown(text, 60)}, which may be "
                        "a pip or uv "
                        "config file"
                    )
                    break
                if self.uv_config_error is None and "pyproject.toml" in text.lower():
                    self.uv_config_error = (
                        f"line {number}: `{_command_shown(command.words)}` names {_shown(text, 60)}, which may be a "
                        "pyproject.toml with a [tool.uv] table uv pip install reads settings from"
                    )
                configured = _config_folder(folder) or folder in self.venvs or _within(folder, self.config_dirs)
                if configured and not self._copies_no_config(words):
                    self.config_error = (
                        f"line {number}: `{_command_shown(command.words)}` writes into {_shown(text, 60)}, where pip "
                        "or uv may "
                        "read a config file"
                    )
                    break
        if value_problems:
            stop(value_problems[0])
        for install in uv_installs:
            install.uv_env = frozenset(uv_settings)
        for install in installs:
            install.python_env = python_env
        if risky_setting and names_installer:
            if risky_setting.endswith(":"):
                stop(f"{risky_setting} a setting on this RUN may change what pip or uv installs")
            stop(f"{risky_setting} is set on this RUN and may change what pip or uv installs")
        self.path = image_path
        return installs

    @staticmethod
    def _local_package(base: str, args: list[str]) -> bool:
        """Whether a system package command installs a package file (`dpkg -i x.deb`, `apt-get install ./x.deb`,
        `rpm -i x.rpm`, `apk add --allow-untrusted x.apk`) rather than packages from the distribution."""
        if base == "dpkg":
            return any(
                arg in ("-i", "--install", "--unpack") or re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z]*", arg) for arg in args
            )
        if base == "rpm":
            return any(re.fullmatch(r"-[a-zA-Z]*[iUF][a-zA-Z]*|--install|--upgrade|--freshen", arg) for arg in args)
        return any(arg.endswith((".deb", ".rpm", ".apk")) or arg == "--allow-untrusted" for arg in args)

    @staticmethod
    def _copies_no_config(words: list[_Word]) -> bool:
        """Whether a cp, mv, ln or install of named files (not a folder's contents) can't be putting a pip or uv
        config file, or a folder that holds one, in place: no recursive copy, and no source named like one."""
        if not words or posixpath.basename(words[0].text) not in ("cp", "mv", "ln", "install"):
            return False
        names = ("pip.conf", "pip.ini", "pip", ".pip", ".config", "xdg", "uv", "uv.toml", ".netrc", ".pydistutils.cfg")
        # The sources, and the destination, which may be the name a source gets (`mv cfg /root/.config`).
        sources = [posixpath.basename(word.text.rstrip("/")) for word in words[1:] if not word.text.startswith("-")]
        if any(re.fullmatch(r"-[A-Za-z]*[rRa][A-Za-z]*|--recursive|--archive", word.text) for word in words[1:]):
            return False
        # A shell glob only matches a leading dot that it spells out.
        return bool(sources) and not any(
            source in ("", ".", "..")
            or (fnmatch.fnmatchcase(name, source) and (source.startswith(".") or not name.startswith(".")))
            for source in sources
            for name in names
        )

    @staticmethod
    def _writes_folder(words: list[_Word]) -> str | None:
        """The folder an archive, patch or git command writes files into without naming them: `tar x` and `unzip`
        unpack into the current folder (or -C / -d), `patch` changes the files its input names, and git commands that
        change a work tree may change any file of a repository the folder is in ("/")."""
        base = posixpath.basename(words[0].text)
        texts = [word.text for word in words[1:]]

        def option(*names: str) -> str | None:
            for i, text in enumerate(texts):
                for name in names:
                    if text == name and i + 1 < len(texts):
                        return texts[i + 1]
                    if text.startswith(name + ("=" if name.startswith("--") else "")) and text != name:
                        return text[len(name) :].removeprefix("=")
            return None

        if base in ("tar", "bsdtar"):
            return option("-C", "--directory") or "."
        if base == "unzip":
            return option("-d") or "."
        if base == "patch":
            return option("-d", "--directory") or "."
        if base == "cpio":
            return "."
        if base == "git":
            rest = list(texts)
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
            if rest and rest[0] in _GIT_WRITES:
                return "/"
        return None

    @staticmethod
    def _clone_folder(words: list[_Word]) -> str | None:
        """The folder `git clone REPO [DIR]` makes: DIR, or the repository's name from REPO (`.git` dropped), under
        the `-C` folder if one is given."""
        if posixpath.basename(words[0].text) != "git":
            return None
        texts = [word.text for word in words[1:]]
        base = None
        while texts and texts[0].startswith("-"):
            if texts[0] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env") and len(texts) > 1:
                base = (posixpath.join(base, texts[1]) if base else texts[1]) if texts[0] == "-C" else base
                texts = texts[2:]
            else:
                if texts[0].startswith("-C") and len(texts[0]) > 2:  # `-C/srv`: the folder attached
                    base = posixpath.join(base, texts[0][2:]) if base else texts[0][2:]
                texts = texts[1:]
        if not texts or texts[0] != "clone":
            return None
        positional: list[str] = []
        rest = texts[1:]
        while rest:
            text, rest = rest[0], rest[1:]
            if text == "--":
                positional += rest
                break
            if text in _GIT_CLONE_VALUED:
                rest = rest[1:]
            elif (text.startswith("--") and "=" in text) or text in _GIT_CLONE_SWITCHES:
                continue
            elif not text.startswith("--") and text[:2] in _GIT_CLONE_VALUED:
                continue  # `-bmain`, `-j4`: the value attached
            elif text.startswith("-"):
                # An option wheelgap doesn't know (or an abbreviation, or short options run together) may take the
                # next word as its value, so which word is the folder isn't known.
                return "$(git clone)"
            else:
                positional.append(text)
        if not positional:
            return None
        if len(positional) > 1:
            folder = positional[1]
        else:
            name = posixpath.basename(positional[0].rstrip("/").rpartition(":")[2] or positional[0])
            folder = name.removesuffix(".git") or "."
        return posixpath.join(base, folder) if base and not folder.startswith("/") else folder

    def _path_entry(self, value: str, where: str, cwd: str | None = "/") -> tuple[str, str] | None:
        """What a bare pip, python or uv is once PATH is `value` (see self.path)."""
        for entry in value.split(":"):
            if entry in ("$PATH", "${PATH}"):
                return self.path  # the earlier PATH, from here on
            if "$" in entry:
                return "unknown", f"{where} puts {entry}, a value wheelgap doesn't know, first on the PATH"
            if entry.startswith("/") or cwd is not None:
                entry = posixpath.normpath(posixpath.join(cwd or "/", entry))
            if entry in _IMAGE_PYTHON_DIRS or (not self.image_read and entry in _BIN_DIRS):
                return None
            if entry in ("/usr/local/sbin", "/usr/sbin", "/sbin"):
                continue  # no Python is installed in these
            if posixpath.basename(entry) == "bin" and posixpath.dirname(entry) in self.venvs:
                return "venv", posixpath.dirname(entry)
            return "unknown", f"{where} puts {entry} first on the PATH"
        return "unknown", f"{where} sets a PATH without the image's Python"

    def _python(self, name: str, base: str, cwd: str | None, shown: str, stop) -> str | None:  # type: ignore[no-untyped-def]
        """The X.Y of the Python a pip, python or uv command runs (None: the image's own), or an error if wheelgap
        can't tell, or if it isn't the Python this run checks."""
        version = None
        if "/" in name:
            folder = posixpath.dirname(posixpath.dirname(posixpath.normpath(posixpath.join(cwd or "/", name))))
            if posixpath.basename(posixpath.dirname(name)) == "bin" and folder in self.venvs:
                version = self.venvs[folder]
            elif posixpath.dirname(name) not in (_IMAGE_PYTHON_DIRS if self.image_read else _BIN_DIRS):
                where = "/usr/local/bin" if self.image_read else "/usr/bin, /usr/local/bin"
                stop(
                    f"`{shown}`: --dockerfile-inputs doesn't know which Python {name} belongs to (only pip, "
                    f"python -m pip and uv on the PATH or in {where}, or in a virtual environment `python -m venv` "
                    "made on an earlier line, are read)"
                )
        elif self.path is not None and self.path[0] == "unknown":
            stop(f"`{shown}`: {base} may not be the image's own, since {self.path[1]}")
        elif self.path is not None:
            version = self.venvs[self.path[1]]
        if m := _VERSIONED_RE.fullmatch(base):
            version = m.group(1)
        if version is not None and (self.pythons is None or any(python != version for python in self.pythons)):
            checked = ", ".join(self.pythons) if self.pythons else "a Python that isn't known"
            stop(
                f"`{shown}` installs for Python {version}, and this run checks {checked}: run pip with the image's "
                f"own Python, or check with -p {version}"
            )
        return version

    def check_untouched(self, number: int, host: Path, target: str | None, seen: int) -> None:
        """A requirements file an install line reads (`host`, at `target` in the image if that is known) must be the
        file COPY put there: a command before the install that wasn't read, and that names the file, a glob that
        matches it or a folder it is in, may have changed it."""
        for line, word, cwd in self.mentions[:seen]:
            named = host.name in word
            if not named and target is not None and (word.startswith("/") or cwd is not None):
                path = posixpath.normpath(posixpath.join(cwd or "/", word))
                named = fnmatch.fnmatchcase(target, path) or target.startswith(path.rstrip("/") + "/")
            if named:
                names = "may change files anywhere" if word == "/" else f"names {word}"
                raise DockerfileError(
                    f"line {number}: {host.name} may have been changed by line {line}, which {names} and "
                    "isn't read by --dockerfile-inputs"
                )

    @staticmethod
    def _and_or_lists(commands: list[_Command]) -> list[str | None]:
        """For each command, why it may not run or may fail unnoticed: its and-or list (2.9.3) has a `||`, it is
        part of a pipeline, or it runs in the background."""
        reasons: list[str | None] = [None] * len(commands)
        # After `&&` in a list that `;`, `&` or a new line ends: if the command before it fails, it is skipped and the
        # RUN goes on, so the build can succeed without it. (Only the RUN's last list fails the build that way.)
        lists: list[list[int]] = []
        for index, command in enumerate(commands):
            if command.nested:
                continue
            if lists and command.before in ("&&", "||", "|"):
                lists[-1].append(index)
            else:
                lists.append([index])
        skipped: list[str | None] = [None] * len(commands)
        for members in lists[:-1]:
            for index in members[1:]:
                if commands[index].before == "&&":
                    skipped[index] = (
                        "after && in a list that isn't the RUN's last, so it is skipped if a command before it fails"
                    )
        start = 0
        for index, command in enumerate(commands):
            if index and command.before not in ("&&", "||", "|"):
                start = index
            reason = None
            if command.before == "||" or command.after == "||":
                reason = "in a list with ||"
            elif command.before == "|" or command.after == "|":
                reason = "part of a pipeline"
            elif command.after == "&":
                reason = "run in the background"
            if reason:
                for other in range(start, len(commands)):
                    if other > start and commands[other].before not in ("&&", "||", "|"):
                        break
                    reasons[other] = reasons[other] or reason
        # A `||` later in the list also covers the commands before it.
        for index in range(len(commands) - 2, -1, -1):
            if commands[index + 1].before in ("&&", "||", "|") and reasons[index + 1] and not reasons[index]:
                reasons[index] = reasons[index + 1]
        return [reason or skip for reason, skip in zip(reasons, skipped, strict=True)]

    def _opaque_structure(self, number: int, commands: list[_Command], what: str, stop) -> None:  # type: ignore[no-untyped-def]
        """A RUN with a structure wheelgap doesn't split: an error if any word names an installer, else a warning."""
        for command in commands:
            for word in command.words:
                base = posixpath.basename(word.text)
                if _PIP_RE.fullmatch(base) or _PYTHON_RE.fullmatch(base) or base in _INSTALLERS or base == "uv":
                    stop(
                        f"this RUN names {base} inside `{what}`, which --dockerfile-inputs doesn't read: "
                        "it can't tell what is installed"
                    )
        self.report.warn(number, f"a `{what}` command list")

    def _classify(self, number, words, cwd, uv_system, stop, stdin=False):  # type: ignore[no-untyped-def]
        """(class, detail) for one simple command: ("install", _Install), ("warning", what it runs), or a class it is
        passed over as. A command that installs Python packages in a way that isn't read is an error (`stop`)."""
        first = words[0]
        shown = _command_shown(words)
        if not first.exact:
            return "warning", f"`{shown}`, a command name wheelgap can't resolve"
        name = first.text
        base = posixpath.basename(name)
        pythonish = _PIP_RE.fullmatch(base) or _PYTHON_RE.fullmatch(base)
        texts = [word.text for word in words[1:]]
        if (pythonish or base == "uv") and (index := _install_index_option(texts, uv=True)):
            # Not the words after an index option: a URL may hold credentials even where redact() can't tell.
            shown = f"{_shown(name, 60)} … {index}"
        if (_PIP_RE.fullmatch(base) and texts[:1] and texts[0] in _PIP_PROBES) or (
            _PYTHON_RE.fullmatch(base)
            and (
                texts in [[probe] for probe in _PYTHON_PROBES]
                or (texts[:2] == ["-m", "pip"] and texts[2:3] and texts[2] in _PIP_PROBES)
            )
        ):
            return "pip", ""  # `python --version`, `pip list`: nothing is installed, whichever Python it is
        version = self._python(name, base, cwd, shown, stop) if pythonish else None
        if "/" in name and posixpath.dirname(name) not in _BIN_DIRS and not pythonish:
            if base in _INSTALLERS or base == "uv":
                stop(
                    f"`{shown}`: --dockerfile-inputs doesn't know which Python {name} belongs to (only pip, "
                    "python -m pip and uv on the PATH, or in a virtual environment `python -m venv` made on an "
                    "earlier line, are read)"
                )
            return "warning", f"`{shown}`, a script or program at a path"
        args = words[1:]
        if _PIP_RE.fullmatch(base):
            return self._into(self._pip(number, args, False, uv_system, shown, stop), self._environment(name, cwd))
        if _PYTHON_RE.fullmatch(base):
            while args and args[0].text in ("-u", "-B", "-E", "-s", "-I"):
                args = args[1:]
            if not args and stdin:  # `python < scripts/install.py`, `cat setup.py | python3`
                return "warning", f"`{shown}`, a Python script from its input, which wheelgap doesn't look into"
            if not args or args[0].text in ("-V", "--version", "-VV"):
                return "shell", ""
            option = args[0].text if args[0].exact else None
            if option is not None and option.startswith("-m") and (len(option) > 2 or len(args) > 1):
                module = option[2:] or (args[1].text if args[1].exact else None)
                rest = args[1:] if len(option) > 2 else args[2:]
                if module == "pip":
                    kind, detail = self._pip(number, rest, False, uv_system, shown, stop)
                    if isinstance(detail, _Install):
                        detail.module = True
                    return self._into((kind, detail), self._environment(name, cwd))
                if module == "uv":
                    return self._into(self._uv(number, rest, uv_system, shown, stop), None)  # see `uv` below
                if module in ("venv", "virtualenv"):
                    folders = [word for word in rest if not word.text.startswith("-")]
                    if len(folders) == 1 and folders[0].exact and (cwd is not None or folders[0].text.startswith("/")):
                        folder = posixpath.normpath(posixpath.join(cwd or "/", folders[0].text))
                        self.venvs[folder] = version
                        if any(word.text == "--clear" for word in rest):  # emptied: a new environment
                            self.cleared[folder] = self.cleared.get(folder, 0) + 1
                    return "venv", ""
                if module == "ensurepip":
                    return "installer-tools", "pip"
                if module == "compileall":
                    return "shell", ""
                return "warning", f"`{shown}`, a Python module wheelgap doesn't look into"
            if option is None or option.startswith("-"):
                return "warning", f"`{shown}`, Python code wheelgap doesn't look into"
            if posixpath.basename(option) == "setup.py":
                stop(
                    f"`{_command_shown(words, option)}` installs or builds a project from its setup.py, which "
                    "--dockerfile-inputs doesn't read"
                )
            if posixpath.basename(option) == "get-pip.py":
                return "installer-tools", "pip"
            return "warning", f"`{_command_shown(words, option)}`, a Python script wheelgap doesn't look into"
        if base == "uv":
            if self.path is not None:  # uv pip install --system installs for the first Python on the PATH
                self._python("python", "python", cwd, shown, stop)
            # --system passes over a venv's Python on the PATH (uv 0.13.1, -v: "Ignoring Python interpreter at
            # `/venv/bin/python`: system interpreter required"), so it installs for the image's own.
            return self._into(self._uv(number, args, uv_system, shown, stop), None)
        if base in _INSTALLERS:
            if [word.text for word in args] in (["--version"], ["-V"], ["--help"]):
                return "shell", ""
            stop(f"`{shown}`: {base} installs Python packages in a way --dockerfile-inputs doesn't read")
        if base in (".", "source") and len(args) == 1 and args[0].exact and args[0].text.endswith("/bin/activate"):
            return "venv", ""
        if base in _SHELLS or base in (".", "source", "eval", "make", "xargs"):
            script = next((word.text for word in args if word.exact and not word.text.startswith("-")), None)
            # A script file by its path, never a command string (`bash -lc '…'`), which may hold anything.
            code = any(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", text) for text in texts)
            named = (script,) if script and base in (*_SHELLS, ".", "source") and not code and " " not in script else ()
            return "warning", f"`{_command_shown(words, *named)}`, which runs commands wheelgap can't see"
        if base == "find" and any(word.text in ("-exec", "-execdir", "-ok", "-okdir") for word in args):
            return "warning", f"`{shown}`, which runs commands wheelgap can't see"
        if base not in _READ_COMMANDS | _NO_HIDDEN_COMMANDS | _SYSTEM_COMMANDS and _HIDDEN_INSTALL_RE.search(
            " ".join(word.text for word in args)
        ):
            # Programs that run what their arguments say (`node -e`, `sed 'e …'`, `npm exec -- pip install`);
            # echo and the other read-only commands only print it.
            return "warning", f"`{shown}`, which names an installer in its arguments"
        if base in ("awk", "gawk", "mawk", "nawk") and any("system" in word.text or "|" in word.text for word in args):
            return "warning", f"`{shown}`, which can run commands wheelgap can't see"
        if base in _SYSTEM_COMMANDS and self._local_package(base, [word.text for word in args]):
            # A package file from the build, not the distribution's archive: its files and scripts aren't known.
            return "warning", f"`{shown}`, which installs a package file wheelgap can't see into"
        if base in _SYSTEM_COMMANDS:
            for word in args:
                if (m := _SYSTEM_PYTHON_RE.fullmatch(word.text)) and m.group(1) not in _SYSTEM_PYTHON_TOOLS:
                    self.report.system_python.append((number, word.text))
            return "system-packages", ""
        if base in _SHELL_COMMANDS or base == "find":
            return "shell", ""
        texts = [word.text for word in args]
        empty = False
        if base in ("npm", "corepack") and cwd is not None and (resolved := _npm_install_folder(texts, cwd)):
            folder, explicit = resolved
            # Without an explicit prefix npm's project is the nearest folder up the tree with a package.json, so
            # one in any folder above the working folder is the project's own code too.
            folders = [folder] if explicit else list(_up_the_tree(folder))
            empty = not any(
                _may_carry_package_json(self.copies, self.dirs, each, self.mentions, self.created) for each in folders
            )
        if spelling := _project_script(base, texts, stdin, empty):
            return "project-scripts", (spelling, shown)
        if base in _PROGRAMS:
            return "programs", base
        return "warning", f"`{shown}`, a program wheelgap doesn't know"

    def _environment(self, name: str, cwd: str | None) -> str | None:
        """The venv a pip, python or uv command (`name` as written) installs into, or None for the image's own Python,
        as _python reads it: a venv's bin/NAME, else the venv whose bin the PATH puts first."""
        if "/" in name:
            folder = posixpath.dirname(posixpath.dirname(posixpath.normpath(posixpath.join(cwd or "/", name))))
            if posixpath.basename(posixpath.dirname(name)) != "bin" or folder not in self.venvs:
                return None
        elif self.path is not None and self.path[0] == "venv":
            folder = self.path[1]
        else:
            return None
        return f"{folder}#{self.cleared[folder]}" if folder in self.cleared else folder

    @staticmethod
    def _into(classified: tuple[str, object], env: str | None) -> tuple[str, object]:
        """`classified`, with the environment set on an install."""
        kind, detail = classified
        if isinstance(detail, _Install):
            detail.env = env
        return kind, detail

    def _uv(self, number, args, uv_system, shown, stop):  # type: ignore[no-untyped-def]
        texts = [word.text for word in args]
        if texts[:1] == ["pip"]:
            return self._pip(number, args[1:], True, uv_system, shown, stop)
        if texts[:1] == ["sync"]:
            return self._uv_sync(number, args[1:], shown, stop)
        if texts in (["--version"], ["-V"], ["self", "version"], ["cache", "clean"], ["cache", "prune"]):
            return "shell", ""
        stop(
            f"`{shown}` isn't read by --dockerfile-inputs: of uv's commands, only `uv pip install --system -r FILE` "
            "and `uv sync --locked` or `--frozen` are"
        )

    def _uv_sync(self, number, args, shown, stop):  # type: ignore[no-untyped-def]
        """`uv sync ARGS`: `uv sync --locked` or `--frozen` (so the lock copied into the image is what is
        installed), optionally with the other flags _UV_FLAGS reads at "sync", each once unless uv repeats it."""
        if unknown := next((word for word in args if not word.exact), None):
            if both := next((name for name in self.ambiguous if re.search(rf"\$\{{?{name}\b", unknown.text)), None):
                stop(
                    f"`{shown}`: {both} is set by an ENV and then by the ARG on line {self.ambiguous[both]}, and "
                    "builders differ on which value a RUN sees (BuildKit the ARG's, the classic builder the ENV's)"
                )
            stop(
                f"`{shown}`: {_shown(unknown.text, 60)} isn't a value --dockerfile-inputs can read (a variable "
                "with no value in "
                "the Dockerfile, a command substitution or a glob)"
            )
        read, other = _read_uv_flags([word.text for word in args], "sync")
        if problem := _uv_flags_problem(read):
            stop(f"`{shown}`: {problem}")
        if other:
            word = other[0]
            if not word.startswith("-"):  # not named: it may be a URL (`shown` quotes it, redacted by _shown)
                what = "a word that isn't a flag"
            elif (flag := _UV_FLAG_NAMES.get(word.partition("=")[0])) is not None and "sync" in flag.where:
                what = f"{word.partition('=')[0]} without a value uv takes ({flag.takes})"
            else:
                what = word.partition("=")[0]
            valued = [flag.names[0] for flag in _UV_FLAGS if "sync" in flag.where and flag.value is not None]
            stop(
                f"`{shown}`: {what} isn't read here: only `uv sync --locked` or `--frozen` is read by "
                f"--dockerfile-inputs, optionally with {_uv_flags_listed('sync', ('--locked', '--frozen'))} "
                f"({', '.join(valued[:-1])} and {valued[-1]} with a value uv takes), and other flags may change "
                "what is installed"
            )
        seen = {flag.names[0] for flag, _, _ in read}
        if ("--locked" in seen) == ("--frozen" in seen):
            stop(
                f"`{shown}`: `uv sync` needs exactly one of --locked or --frozen to be read, or the lock in the "
                "build context may not be what it installs"
            )
        return "install", _Install(
            True,
            [],
            [],
            False,
            [],
            None,
            None,
            sync=True,
            sync_no_dev="--no-dev" in seen,
            no_python_downloads="--no-python-downloads" in seen,
            uv_flags=tuple(flag.names[0] for flag, _, _ in read),
        )

    def _pip(self, number, args, uv, uv_system, shown, stop):  # type: ignore[no-untyped-def]
        """`pip ARGS` or `uv pip ARGS`."""
        tool = "uv pip" if uv else "pip"
        # Flags before the subcommand, as in `pip --no-cache-dir install` or `uv pip --color never install`.
        pre_install: list[tuple[_UvFlag, str, str | None]] = []
        if uv:
            texts = [word.text for word in args]
            i = 0
            while i < len(texts) and (found := _uv_flag(texts, i, "pip")):
                pre_install.append((found[0], texts[i].partition("=")[0], found[2]))
                i += found[1]
            args = args[i:]
        else:
            while args and args[0].text in _PIP_GLOBAL_FLAGS:
                args = args[1:]
        if not args:
            return "shell", ""
        subcommand = args[0].text if args[0].exact else None
        if subcommand in ("--version", "-V", "list", "freeze", "check", "show", "cache", "help", "debug", "tree"):
            return "pip", ""  # nothing is installed, and nothing is read
        if subcommand == "uninstall" and _uninstalls_installer_tools(args[1:], uv):
            return "pip", ""  # `pip uninstall -y pip`: removes the installer, not a package wheelgap answers for
        if subcommand != "install":
            stop(
                f"`{tool} {_shown(args[0].text, 40)}`: only `install` is read of {tool}'s commands, and this one may "
                "change what is installed"
            )
        if uv:
            for level in (pre_install, _read_uv_flags([word.text for word in args[1:]], "install")[0]):
                if problem := _uv_flags_problem(level):
                    stop(f"`{shown}`: {problem}")
        # An unquoted name[extra] is a glob to the shell, which leaves it as written unless a file of that very
        # shape (the name plus one letter of the extras) is in the folder: read as the requirement it spells, once
        # read_install has checked that the folder holds no such file (_Install.globs).
        for i, word in enumerate(args):
            if word.brackets and _requirement_name(word.text) is None and ("/" in word.text or word.text[:1] == "."):
                if word.text.startswith(("-e", "--editable")) or (i and args[i - 1].text in ("-e", "--editable")):
                    stop(
                        f"{tool} install -e {word.text.removeprefix('--editable=').removeprefix('-e')}: an editable "
                        "install of a project folder isn't read by --dockerfile-inputs yet: only requirements files "
                        "and requirements by name are"
                    )
                _command_line_requirement(number, tool, word.text)  # a project folder or a file: says so
        rest = [word.text for word in args]
        if index := _install_index_option(rest[1:], uv):
            # The static PyTorch exception never reaches this path. A rejected URL may include credentials
            # or shell syntax (for example ? is a glob), so refuse by option name before echoing unknown words.
            stop(
                f"{tool} install {index}: this line installs from another index or a folder of files, "
                "where the files can differ from PyPI's, and --dockerfile-inputs only checks PyPI"
            )
        globs = tuple(word.text for word in args if word.brackets and _requirement_name(word.text) is not None)
        args = [_Word(word.text) if word.text in globs else word for word in args]
        if unknown := next((word for word in args if not word.exact), None):
            if both := next((name for name in self.ambiguous if re.search(rf"\$\{{?{name}\b", unknown.text)), None):
                stop(
                    f"`{shown}`: {both} is set by an ENV and then by the ARG on line {self.ambiguous[both]}, and "
                    "builders differ on which value a RUN sees (BuildKit the ARG's, the classic builder the ENV's)"
                )
            stop(
                f"`{shown}`: {_shown(unknown.text, 60)} isn't a value --dockerfile-inputs can read (a variable "
                "with no value in "
                "the Dockerfile, a command substitution or a glob)"
            )
        rest = [word.text for word in args]
        # Only installer tools, and no file: the installer's own set-up. A flag's value (`--progress-bar off`) isn't a
        # name, and a value the installer doesn't take leaves the flag among the names, for _pip_install_files to
        # refuse.
        named: list[str] = []
        has_files = False  # a -r or -c FILE: not only installer tools
        uv_flags: tuple[str, ...] = ()
        if uv:
            read, named = _read_uv_flags(rest[1:], "install")
            uv_flags = tuple(flag.names[0] for flag, _, _ in read)
            has_files = any(name in ("-r", "-c") for name in uv_flags)
        i = 1
        while not uv and i < len(rest):
            if width := _read_flag_words(rest, i):
                i += width
                continue
            if rest[i] not in ("--prefer-binary", "--no-deps"):
                named.append(rest[i])
            i += 1
        tools = [_requirement_name(text) for text in named]
        if named and not has_files and all(tool_name in _INSTALLER_TOOLS for tool_name in tools):
            if any(tool_name == "pip" and _not_newest(text) for tool_name, text in zip(tools, named, strict=True)):
                # A pip other than the newest may pick other files (older pips don't know newer manylinux tags).
                return "warning", f"`{shown}`, which installs a pip version wheelgap doesn't answer for"
            return "installer-tools", " ".join(dict.fromkeys(tools))
        if not uv and rest[1:] in (["."], ["--no-cache-dir", "."], [".", "--no-cache-dir"]):
            return "install", _Install(False, [], [], False, [], None, None, project=True)
        files, constraints, prefer_binary, names, no_deps, upgrade = _pip_install_files(number, rest, uv, uv_system)
        return "install", _Install(
            uv,
            files,
            constraints,
            prefer_binary,
            names,
            None,
            None,
            globs=globs,
            no_deps=no_deps,
            upgrade=upgrade,
            uv_flags=uv_flags,
        )


def _env_pairs(
    keyword: str, args: str, build_args: Mapping[str, str], global_defaults: Mapping[str, str]
) -> list[tuple[str, str | None, bool]] | None:
    """(name, value, unset) for each variable an ENV or ARG instruction sets: the value if it is a literal wheelgap
    can read, else None; `unset` for an ARG that gets no value at all. None if the instruction isn't one wheelgap
    splits with certainty (an escape other than `\\ ` in an unquoted ENV, a quote in a name, `ENV --flag`).

    ENV follows parseNameVal in parser/line_parsers.go: `ENV NAME value...` when the first word has no `=`, else
    `NAME=value` words. ARG follows dispatchArg in dockerfile2llb/convert.go: a --build-arg value, else the default,
    else the global ARG's value when the name is declared before the first FROM.
    https://github.com/moby/buildkit/blob/dd75b4955087a5a2d52188d6ce25b509b323280e/frontend/dockerfile/parser/line_parsers.go
    """
    if args.startswith("--") or not args:
        return None
    if "\\" in args and (
        keyword != "ENV" or any(c in args for c in "\"'$") or re.search(r"\\[^ \t]", args) or args.endswith("\\")
    ):
        return None
    try:
        words = _ShellLexer(args, raw_quotes=False, raw_escapes=False).words()
        raw = _ShellLexer(args, raw_quotes=True, raw_escapes=True).words()
    except (_LexError, RecursionError):
        return None
    if not words or len(words) != len(raw):
        return None

    def literal(value: str, written: str) -> str | None:
        return None if "$" in written else value

    name_re = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
    pairs: list[tuple[str, str | None, bool]] = []
    if keyword == "ENV" and "=" not in words[0]:
        legacy = re.split(r"[ \t]+", args, maxsplit=1)
        if len(legacy) < 2 or not name_re.fullmatch(legacy[0]):
            return None
        expanded = _expand_word(legacy[1].strip(), {})
        if expanded is None:
            return None
        return [(legacy[0], literal(expanded[0], legacy[1]), False)]
    for word, written in zip(words, raw, strict=True):
        name, equals, value = word.partition("=")
        if not name_re.fullmatch(name) or not written.startswith(name) or (keyword == "ENV" and not equals):
            return None
        if keyword == "ENV":
            pairs.append((name, literal(value, written), False))
        elif name in build_args:
            pairs.append((name, build_args[name], False))
        elif equals:
            pairs.append((name, literal(value, written), False))
        elif name in global_defaults:
            pairs.append((name, global_defaults[name], False))
        else:
            pairs.append((name, None, True))
    return pairs


def _env_written_names(keyword: str, args: str) -> set[str] | None:
    """Names an ENV or ARG may set, even when its values cannot be read."""
    if not args or args.startswith("--"):
        return None
    name_re = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
    first = re.split(r"[ \t]+", args, maxsplit=1)
    if keyword == "ENV" and len(first) == 2 and name_re.fullmatch(first[0]):
        return {first[0]}
    if "$" in args or "<" in args or args.endswith("\\"):
        return None
    try:
        words = _ShellLexer(args, raw_quotes=True, raw_escapes=True).words()
    except (_LexError, RecursionError):
        return None
    names: set[str] = set()
    for word in words:
        name, equals, _ = word.partition("=")
        if not name_re.fullmatch(name) or (keyword == "ENV" and not equals):
            return None
        names.add(name)
    return names or None


def _key_has_variable(keyword: str, args: str) -> bool:
    """Whether an ENV or ARG names a variable with a `$`, as in `ENV $N=value`, `ENV ${N}_URL=value`, `ARG $N=value`
    or the legacy `ENV $N value`; True when wheelgap can't split it to tell."""
    first = re.split(r"[ \t]+", args.strip(), maxsplit=1)[0]
    if keyword == "ENV" and "=" not in first:
        return "$" in first
    try:
        raw = _ShellLexer(args, raw_quotes=True, raw_escapes=False).words()
    except (_LexError, RecursionError):
        return "$" in args
    return any("$" in word.partition("=")[0] for word in raw)


def _written_value(args: str, name: str, keyword: str = "ENV") -> str | None:
    """The value an ENV or ARG gives `name`, as written (quotes and variables kept), or None if wheelgap can't tell."""
    try:
        words = _ShellLexer(args, raw_quotes=True, raw_escapes=True).words()
    except (_LexError, RecursionError):
        return None
    if keyword == "ENV" and words and "=" not in words[0]:
        return " ".join(words[1:]) if words[0] == name and len(words) > 1 else None
    values = [word.partition("=")[2] for word in words if word.partition("=")[0] == name]
    return values[0] if len(values) == 1 else None  # named twice (`ARG A=$X A=$Y`): which one wheelgap can't tell


def _not_newest(text: str) -> bool:
    """Whether a requirement may exclude the newest release (a pin or an upper bound)."""
    try:
        requirement = Requirement(text)
    except InvalidRequirement:
        return True
    return any(spec.operator not in (">=", ">") for spec in requirement.specifier)


# ENV names that make Python use what a folder holds, and the ones that move where pip reads its config files.
_PYTHON_PATH_VARIABLES = frozenset({"PATH", "PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME", "PYTHONUSERBASE"})
_CONFIG_VARIABLES = frozenset({"HOME", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS"})


def _within(path: str, folders: set[str] | tuple[str, ...]) -> bool:
    """Whether `path` is one of `folders`, holds one, or is inside one."""
    return any(
        path == folder or folder.startswith(path.rstrip("/") + "/") or path.startswith(folder.rstrip("/") + "/")
        for folder in folders
    )


def _config_dirs(name: str, folders: list[str]) -> set[str]:
    """The folders pip reads a config file from when ENV `name` is `folders`."""
    if name == "HOME":
        return {posixpath.join(folder, sub) for folder in folders for sub in (".config/pip", ".pip")}
    return {posixpath.join(folder, "pip") for folder in folders}


def _names_config(text: str) -> bool:
    return any(word in text for word in _CONFIG_WORDS)


_ARCHIVE_SUFFIXES = (
    ".whl",
    ".zip",
    ".tar.gz",
    ".tgz",
    ".tar",
    ".tar.bz2",
    ".tbz",
    ".tar.xz",
    ".txz",
    ".tlz",
    ".tar.lz",
)
_PIP_INDEX_FLAGS = ("-i", "-f", "--index-url", "--extra-index-url", "--find-links", "--no-index", "--trusted-host")
_UV_INDEX_FLAGS = (*_PIP_INDEX_FLAGS, "--index", "--default-index", "--index-strategy")
PYTORCH_INDEX = "download.pytorch.org"
_PYTORCH_URL = re.compile(rf"https://{re.escape(PYTORCH_INDEX)}(?:/[A-Za-z0-9_./-]*)?", re.IGNORECASE | re.ASCII)
_LITERAL_REQUIREMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!=~,-]*", re.ASCII)
# A -r FILE on the PyTorch line: a plain path, not quoted, a variable or a glob (those take the line's usual refusal).
_LITERAL_FILE = re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./-]*", re.ASCII)


def _install_index_option(words: list[str], uv: bool) -> str | None:
    """The first index flag, never its value (which could carry credentials)."""
    for word in words:
        option = word.split("=", 1)[0]
        if option in (_UV_INDEX_FLAGS if uv else _PIP_INDEX_FLAGS):
            return option
        if word.startswith(("-i", "-f")) and not word.startswith("--"):
            return word[:2]
    return None


def _pytorch_requirements(
    args: str, *, uv_system: bool = False
) -> tuple[bool, list[str], list[str], tuple[str, ...], bool] | None:
    """The narrow exception is one literal, shell-form RUN pip install (NAME... or -r FILE) or uv pip install
    NAME... with a single PyTorch index option."""
    words = re.split(r"[ \t]+", args.strip(" \t"))
    is_uv = False
    i = 2
    if words[:2] == ["uv", "pip"]:
        is_uv = True
        pre_install: list[tuple[_UvFlag, str, str | None]] = []
        while i < len(words) and (found := _uv_flag(words, i, "pip")):
            pre_install.append((found[0], words[i].partition("=")[0], found[2]))
            i += found[1]
        if words[i : i + 1] != ["install"] or _uv_flags_problem(pre_install) is not None:
            return None
        i += 1
    elif words[:2] != ["pip", "install"]:
        return None
    names: list[str] = []
    has_index = False
    other: list[str] = []
    while i < len(words):
        if not is_uv and (skip := _read_flag_words(words, i)):
            i += skip
            continue
        word = words[i]
        i += 1
        option, equals, url = word.partition("=")
        if option in ("--index-url", "--extra-index-url"):
            if not equals and i < len(words):
                url = words[i]
                i += 1
            if has_index or not _PYTORCH_URL.fullmatch(url):
                return None
            has_index = True
        else:
            other.append(word)
            if not is_uv and word in ("-r", "--requirement") and i < len(words):
                # Keep the original value adjacent so a later flag can't be removed from an invalid -r pair.
                other.append(words[i])
                i += 1
    if not has_index:
        return None
    uv_flags: tuple[str, ...] = ()
    no_deps = False
    if is_uv:
        read, other = _read_uv_flags(other, "install")
        if _uv_flags_problem(read) is not None:
            return None
        uv_flags = tuple(flag.names[0] for flag, _, _ in read)
        # -U and --reinstall would also replace what earlier, checked lines installed, from PyTorch's index.
        if any(name in ("-r", "-c", "--upgrade", "--reinstall", "--reinstall-package") for name in uv_flags):
            return None
        if not (uv_system or "--system" in uv_flags):
            return None
        no_deps = "--no-deps" in uv_flags
    files: list[str] = []
    j = 0
    while j < len(other):
        word = other[j]
        j += 1
        if not is_uv and word.startswith(("-r", "--requirement")):
            if word in ("-r", "--requirement"):
                req_file = other[j] if j < len(other) else ""
                j += 1
            elif word.startswith("--requirement="):
                req_file = word.removeprefix("--requirement=")
            elif word.startswith("--"):
                return None  # --requirements, say: not one of pip's spellings read here
            else:
                req_file = word.removeprefix("-r")
            if not _LITERAL_FILE.fullmatch(req_file):
                return None
            files.append(req_file)
        elif (
            _LITERAL_REQUIREMENT.fullmatch(word)
            and _requirement_name(word) is not None
            and not word.lower().endswith(_ARCHIVE_SUFFIXES)
        ):
            names.append(word)
        else:
            return None
    return (is_uv, files, names, uv_flags, no_deps) if (names or files) else None


def _command_line_requirement(number: int, tool: str, text: str) -> str:
    """A word of `pip install` that isn't an option or an option's value, as the requirement it is, or a
    DockerfileError saying what else it is. pip reads a word as a path when it has a path separator or starts
    with a dot, and as a file when it ends like an archive (`_looks_like_path` and `_get_url_from_path` in pip
    26.2's req/constructors.py); a bare name is a requirement even when a folder of that name exists."""
    if text.startswith("-"):
        flags = _UV_FLAGS_READ if tool == "uv pip" else _PIP_FLAGS_READ
        for_uv = " for uv" if tool == "uv pip" else ""
        raise DockerfileError(f"line {number}: {tool} install {text}: --dockerfile-inputs only reads {flags}{for_uv}")
    local = "/" in text or "\\" in text or text.startswith(".") or text.lower().endswith(_ARCHIVE_SUFFIXES)
    if local and "://" not in text:
        raise DockerfileError(
            f"line {number}: {tool} install {text}: a project folder or a file is installed here, which "
            "--dockerfile-inputs doesn't read yet: only requirements files and requirements by name are"
        )
    try:
        requirement = Requirement(text)
    except InvalidRequirement:
        requirement = None
    if requirement is None or requirement.url or "://" in text:
        raise DockerfileError(
            f"line {number}: {tool} install: a URL or something that isn't a requirement is installed here, which "
            "--dockerfile-inputs doesn't read (the text is left out, since a URL may hold credentials)"
        )
    return text


def _pip_install_files(
    number: int, rest: list[str], uv: bool, uv_system: bool
) -> tuple[list[str], list[str], bool, list[str], bool, bool]:
    """(the -r FILEs, the -c FILEs, whether --prefer-binary is given, the requirements named on the line, whether
    --no-deps is given, whether --upgrade/-U is given) of the words of a `pip install ...` or `uv pip install ...`
    command, from `install` on, with flags that don't change what the installer picks. `uv_system` says
    UV_SYSTEM_PYTHON is set, which uv reads as --system."""
    tool = "uv pip" if uv else "pip"
    for word in rest[1:]:
        option = word.split("=", 1)[0]
        if option in ("-e", "--editable"):
            raise DockerfileError(
                f"line {number}: {tool} install {option}: an editable install of a project folder isn't read by "
                "--dockerfile-inputs yet: only requirements files and requirements by name are"
            )
    names: list[str] = []
    files: list[str] = []
    constraints: list[str] = []
    prefer_binary = False
    no_deps = False
    upgrade = False
    system = uv_system
    if uv:
        # uv's own flags (_UV_FLAGS): a pip flag is read on a uv line only where uv has it with the same meaning.
        # uv spells the two file options --requirements and --constraints, and takes pip's spellings too.
        read, words = _read_uv_flags(rest[1:], "install")
        for flag, _, value in read:
            name = flag.names[0]
            if name == "-r" and value is not None:
                files.append(value)
            elif name == "-c" and value is not None:
                constraints.append(value)
            system = system or name == "--system"
            no_deps = no_deps or name == "--no-deps"
            upgrade = upgrade or name == "--upgrade"
        names = [_command_line_requirement(number, tool, text) for text in words]
    i = 1
    while not uv and i < len(rest):
        if rest[i] in ("-r", "--requirement") and i + 1 < len(rest) and not rest[i + 1].startswith("-"):
            files.append(rest[i + 1])
            i += 2
        elif rest[i] in ("-c", "--constraint") and i + 1 < len(rest) and not rest[i + 1].startswith("-"):
            constraints.append(rest[i + 1])
            i += 2
        elif rest[i] == "--no-deps":
            no_deps = True
            i += 1
        elif rest[i] in ("--upgrade", "-U"):
            upgrade = True
            i += 1
        elif width := _read_flag_words(rest, i):
            i += width
        elif rest[i] == "--prefer-binary":
            prefer_binary = True
            i += 1
        else:
            names.append(_command_line_requirement(number, tool, rest[i]))
            i += 1
    if not files and not names:
        raise DockerfileError(f"line {number}: {tool} install names nothing to install")
    if names and constraints:
        raise DockerfileError(
            f"line {number}: {tool} install -c FILE with requirements on the command line isn't read by "
            "--dockerfile-inputs yet: put them in a requirements file"
        )
    if uv and not system:
        raise DockerfileError(
            f"line {number}: uv pip install needs --system (or ENV UV_SYSTEM_PYTHON=1) for --dockerfile-inputs"
        )
    # uv picks the format of `-r FILE` by its name: pylock.toml is a lock, a .py file is a script with inline
    # metadata, and pyproject.toml, setup.py, setup.cfg and extensionless files are read in other ways again. A .txt
    # or .in file is a requirements file to uv and to wheelgap alike. The same names are asked of a `-c FILE`.
    # https://github.com/astral-sh/uv/blob/0.13.1/crates/uv-requirements/src/sources.rs (from_local_requirements_file)
    if uv:
        for option, named in (("-r", files), ("-c", constraints)):
            if other := next((file for file in named if not file.endswith(_UV_REQUIREMENTS_SUFFIXES)), None):
                raise DockerfileError(
                    f"line {number}: uv pip install {option} {other}: uv reads a file by its name (a lock, a script, "
                    "a project), and --dockerfile-inputs only reads requirements files named *.txt or *.in for uv"
                )
    return files, constraints, prefer_binary, names, no_deps, upgrade


def _read_with(
    host: Path, constraint_paths: tuple[Path, ...], line_files: tuple[Path, ...], dependencies: bool
) -> tuple[object, ...]:
    """What wheelgap reads from a requirements file installed with these -c and -r files: each requirement's
    release and the files pip may take for it (and for its dependencies), whether pip may look beyond PyPI, and with
    --deps the constraints on the dependencies it resolves."""
    source = parse_requirements(host, constraint_paths, line_files)
    control = source.format_control
    return (
        None
        if control is None
        else [
            sorted(control.no_binary),
            sorted(control.only_binary),
            sorted(control.all_releases),
            sorted(control.only_final),
            control.prefer_binary is not None,
        ],
        [
            (p.key, p.version, p.spec, p.no_binary, p.only_binary, p.prereleases, p.error, p.skip)
            for p in source.packages
        ],
        source.pypi_only,
        source.index_options,
        source.deps_blockers,
        (source.constraint_specs, source.marker_constraint_specs) if dependencies else None,
    )


def dockerfile_requirements(
    path: Path,
    build_args: Mapping[str, str] | None = None,
    context: Path | None = None,
    *,
    includes: dict[tuple[int, Path], tuple[Path, ...]] | None = None,
    constraints: dict[Path, tuple[Path, ...]] | None = None,
    dependencies: bool = False,
    uv_installs: set[tuple[int, Path]] | None = None,
    uv_syncs: dict[tuple[int, Path], tuple[bool, Path, str | None, Path | None]] | None = None,
    report: InputsReport | None = None,
    pythons: Sequence[str] | None = None,
    line_files: dict[Path, tuple[Path, ...]] | None = None,
) -> list[tuple[int, Path]]:
    """(line, requirements file) for each `pip install -r FILE` the RUN lines of the Dockerfile's final stage run.

    The answer is the packages of the install lines wheelgap can read, not everything the image holds. FILE is
    followed back through the WORKDIR and COPY instructions before it to a file in the build context, taken to be the
    Dockerfile's folder (or `context` if given). Every command of every RUN is classified (_RunReader): an install
    that is read; a command that can't install Python packages with pip or uv, passed over and listed by class in
    `report`; a command wheelgap can't see into (a script, make, a program it doesn't know), passed over with a
    warning in `report` that the caller must show; or one that installs in a way that isn't read, or that may change
    what a read install fetches, which is a DockerfileError naming its line, never a guess. The same holds for ADD,
    COPY --from, a SHELL that isn't sh or bash, an ENV or ARG that sets a PIP_ or UV_ variable off the harmless
    list, a pip config file, a final stage built on an earlier stage, and a `# syntax=` frontend other than
    docker/dockerfile.

    `constraints`, if given, is filled with each requirements file's `-c` files, to pass to load_inputs, and
    `line_files` with all the `-r` files of its install line, in order (pip reads them into one install, so the
    option lines of each count for all: parse_requirements);
    `dependencies` says the check will follow dependencies (--deps), which --prefer-binary then can't be read for.
    The Docker ignore file is read (dockerignore.context_rules): a file its rules leave out of the build
    context, whether FILE or one it includes, is a DockerfileError naming the rule, and is never read. A -r or -c
    inside a `-r FILE` or a `-c FILE` is followed only when a COPY puts that same file where pip looks for it in the
    image (_check_includes); `includes`, if given, is filled with the files each (line, FILE) includes, for the
    requirements files and the constraints files alike.

    `RUN uv pip install --system -r FILE` is read too (with -c FILE and the flags in _UV_FLAGS_READ, and the
    documented `COPY --from=ghcr.io/astral-sh/uv /uv /uvx DEST/`), through the same lookup and checks. `uv_installs`
    must be given for it, and collects the (line, file) pairs uv installs: the caller checks those by uv's rules, not
    pip's. Unpinned uv requirements are read using uv resolution safeguards.
    When wheelgap cannot establish the release uv would select, it reports
    an unknown result instead of guessing. Dependency resolution with --deps
    remains unsupported for uv installation lines.

    A copied uv.toml or pyproject.toml with uv settings (_copies_uv_config),
    a requirements file not named *.txt or *.in, and a -r inside a
    constraints file (which uv reads as constraints) remain errors.

    `RUN uv sync --locked` or `--frozen` (with the optional flags `_uv_sync` reads) is read too: the uv.lock and
    pyproject.toml it reads in its working folder are followed back to the build context like -r FILE is, the lock
    becomes the (line, file) pair the caller checks as `wheelgap uv.lock` does, and `uv_syncs`, which must be given,
    collects each (line, lock) pair's (--no-dev, the pyproject.toml it was resolved with, the Python its copied
    .python-version pins or None, that file or None). The project must sit in the folder the line runs in (uv
    searches ancestors too, which isn't read), the lock and pyproject.toml must come from beside each other in the
    build context (the lock's selection is read from a pyproject.toml beside it on disk), a second `uv sync` line, a
    copied uv.toml or [tool.uv] table, a .python-version one an earlier RUN writes or a COPY puts above the
    project's folder, a copied .python-versions, a .python-version in uv's config folder, a copied .venv, a pin that
    isn't a CPython X.Y, X.Y.Z or X.Yt, a requires-python the sync's Python doesn't satisfy, and
    UV_PROJECT_ENVIRONMENT are all DockerfileError, naming the line.
    """
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as e:
        byte = f"0x{e.object[e.start]:02x}"
        raise DockerfileError(f"{path}: not UTF-8 (byte {byte} at offset {e.start}), pass -p/-t instead") from None
    context_dir = context if context is not None else path.parent
    context_label = str(context) if context is not None else "the Dockerfile's folder"
    try:
        return _dockerfile_requirements(
            text,
            context_dir,
            path.name,
            build_args,
            dockerfile_dir=path.parent,
            context_label=context_label,
            includes=includes,
            constraints=constraints,
            dependencies=dependencies,
            uv_installs=uv_installs,
            uv_syncs=uv_syncs,
            report=report,
            pythons=tuple(pythons) if pythons is not None else None,
            line_files=line_files,
        )
    except DockerfileError as e:
        number, _, message = str(e).removeprefix("line ").partition(": ")
        if number.isdecimal():  # `path:line: message`, as editors and CI logs link it
            raise DockerfileError(f"{path}:{number}: {message}") from None
        raise DockerfileError(f"{path}: {e}") from None


def _satisfies(pin: str | None, spec: str | None) -> bool:
    """Whether an installed release `pin` (None: not known) may satisfy the range `spec` (None: any release), as pip
    checks an installed version: pre-releases included."""
    if pin is None or not spec:
        return True
    try:
        return SpecifierSet(spec).contains(Version(pin), prereleases=True)
    except (InvalidSpecifier, InvalidVersion):
        return True


def _uv_only_settings(source: Source) -> list[str]:
    """The uv settings a pyproject.toml read applies that `pip install .` ignores: they'd change which release or
    which index a row is answered for, or whether it may use a wheel."""
    found = []
    if source.exclude_newer is not None or source.exclude_newer_package or source.exclude_newer_unread:
        found.append("exclude-newer")
    rules = source.uv_rules
    if rules is not None:
        if rules.sources:
            found.append("[tool.uv.sources]")
        found.extend(rules.policy.settings_on())
        index = rules.package_index
        if index.default or index.no_index or index.extra:
            found.append("an index setting")
    return found


def _dockerfile_requirements(
    text: str,
    context: Path,
    name: str,
    build_args: Mapping[str, str] | None,
    dockerfile_dir: Path | None = None,
    context_label: str = "the Dockerfile's folder",
    includes: dict[tuple[int, Path], tuple[Path, ...]] | None = None,
    constraints: dict[Path, tuple[Path, ...]] | None = None,
    dependencies: bool = False,
    uv_installs: set[tuple[int, Path]] | None = None,
    uv_syncs: dict[tuple[int, Path], tuple[bool, Path, str | None, Path | None]] | None = None,
    report: InputsReport | None = None,
    pythons: tuple[str, ...] | None = None,
    line_files: dict[Path, tuple[Path, ...]] | None = None,
) -> list[tuple[int, Path]]:
    df_dir = dockerfile_dir if dockerfile_dir is not None else context
    try:
        ignore_rules = dockerignore.context_rules(context, df_dir / name)
    except dockerignore.IgnoreError as e:
        raise DockerfileError(str(e)) from None
    lines = [line.rstrip("\r") for line in text.split("\n")]
    if _escape_char(lines) != "\\":
        raise DockerfileError("--dockerfile-inputs only reads Dockerfiles with the default \\ escape")
    syntax = _syntax_directive(lines)
    # A digest-pinned docker/dockerfile reads FROM, WORKDIR, COPY and RUN as any version does; a heredoc under it is
    # refused by _parse_froms, as plain --dockerfile refuses it.
    if _heredoc_rules(syntax) is None and not (syntax and _DOCKERFILE_DIGEST_RE.fullmatch(syntax)):
        raise DockerfileError(
            f"# syntax={syntax}: --dockerfile-inputs only reads Dockerfiles for docker/dockerfile frontends"
        )
    instructions: list[tuple[int, str]] = []
    bodies: dict[int, list[str]] = {}
    try:
        froms, global_args = _parse_froms(text, build_args, instructions=instructions, bodies=bodies)
    except HeredocSyntaxError as e:  # -p and -t don't say which lines are instructions
        raise DockerfileError(f"line {e.line}: {e.for_inputs()}") from None
    if report is None:
        report = InputsReport()
    if _heredoc_rules(syntax) is None:  # a digest-pinned docker/dockerfile: any version, so any `<<` may be a heredoc
        for number, instruction in instructions:
            if _heredoc_args(instruction, "\\") is not None:
                raise DockerfileError(
                    f"line {number}: # syntax={syntax} may read the heredocs in {_shown(instruction.strip(), 60)!r} "
                    "differently from docker/dockerfile 1.16 and later, which wheelgap follows"
                )
    if not froms:
        raise DockerfileError("no FROM line found")
    final_line = froms[-1][0]
    image_read = True  # an official python image, whose own Python is in /usr/local/bin
    official = False  # the official python image: no WORKDIR of its own
    windows = False  # a Windows image, whose RUN lines run in cmd /S /C, not sh
    bash_env: int | None = None  # the line of an ENV or ARG that sets BASH_ENV, which bash -c runs first
    image_python: str | None = None  # the final image's own Python, when its image is read
    try:
        # The errors plain --dockerfile gives for the FROM lines come first.
        base_image, base_platform, _, _, _ = _final_from(text, build_args)
        try:
            final_image = parse_image(base_image, base_platform)
            image_python = final_image.python
            windows = final_image.platform.startswith("win")
            official = _image_name(base_image) in IMAGE_NAMES
        except UnknownImageError:
            image_read = False
    except UnknownImageError:
        image_read = False  # the caller has -p/-t for an image wheelgap can't read (it raised this error otherwise)
    chain = _stage_chain(froms, global_args)
    from_lines = {number for number, _ in froms}
    starts = {number: index for index, (number, _) in enumerate(instructions) if number in from_lines}
    ends = sorted(starts.values())
    # The instructions of each stage of the chain, the base stage first, with a None where a stage starts.
    stream: list[tuple[int, str] | None] = []
    for from_line in chain:
        start = starts[from_line]
        end = next((index for index in ends if index > start), len(instructions))
        stream += [None, *instructions[start + 1 : end]]
    # A stage starts in its image's WorkingDir, or "/" when the image sets none (convert.go at dd75b49 runs
    # dispatchWorkdir only `if d.image.Config.WorkingDir != ""`, and an llb.State's dir defaults to "/"). The official
    # python images, and the debian, buildpack-deps and alpine images they are built FROM, set none; for any other
    # image it isn't known. A stage built FROM another starts in that stage's folder, as the chain is read here.
    workdir: str | None = "/" if official else None
    workdir_error: str | None = None
    run_error: str | None = None  # an instruction that changes how a later RUN installs
    dirs = {"/"}
    copies: list[_Copy] = []
    found: dict[Path, int] = {}
    used_constraints: dict[Path, tuple[Path, ...]] = {}
    used_line_files: dict[Path, tuple[Path, ...]] = {}
    installed_by_uv: dict[Path, bool] = {}
    sync_line: int | None = None  # the `uv sync` line read, for refusing a second one
    # (venv or None, package key) -> (line, file, pin or None) of the install that put the package there: what a
    # later install in the same environment finds already installed.
    earlier: dict[tuple[str | None, str], tuple[int, str, str | None]] = {}
    # In the same Python environment the installer may keep a build from the uninspected index.
    pytorch_installs: dict[str | None, dict[str, int]] = {}

    def copied_requirements(file: str, option: str, uv: bool, install: _Install) -> Path:
        """The file in the build context that `-r FILE` or `-c FILE` on the RUN at `number` reads in the image, for
        pip or (`uv`) for uv pip."""
        if "://" in file:  # a URL is fetched, not copied: refused here, and redacted like any quoted text (#952)
            raise DockerfileError(
                f"line {number}: {option} {file} is a URL, which --dockerfile-inputs doesn't read: a requirements "
                "file is read from the build context"
            )
        if file.startswith("/"):
            target = posixpath.normpath(file)
        elif install.cwd is None:
            raise DockerfileError(
                install.cwd_error
                or f"line {number}: {option} {file} is relative, but no WORKDIR with an absolute path comes before it"
            )
        else:
            target = posixpath.normpath(posixpath.join(install.cwd, file))
        if mount := next((m for m in install.mounts if (target + "/").startswith(m.rstrip("/") + "/")), None):
            raise DockerfileError(
                f"line {number}: a cache or tmpfs mount over {mount} covers {target} while this RUN runs, so the "
                "install may read another file than the one COPY put there"
            )
        host = _find_copied_file(copies, target, context, number, ignore_rules)
        # A constraints file's includes are verified as a requirements file's are: a -r inside it is read as
        # requirements (pip's rule), so those packages are installed, and a -c inside it constrains them all.
        nested = _check_includes(
            host, target, copies, context, number, ignore_rules, uv=uv, constraints_file=option == "-c"
        )
        if uv and (other := next((file for file in nested if file.suffix not in _UV_REQUIREMENTS_SUFFIXES), None)):
            raise DockerfileError(
                f"line {number}: {host.name} includes {other.name}, and --dockerfile-inputs only reads requirements "
                "files named *.txt or *.in for uv"
            )
        if uv:
            for read in (host, *nested):
                _refuse_uv_option_lines(read, number)
        for read in (host, *nested):
            reader.check_untouched(number, read, target if read == host else None, install.seen)
        if includes is not None:
            includes[number, host] = nested
        return host

    def copied_project_file(name: str, install: _Install) -> Path:
        """The file in the build context that an install reads as name in the folder it runs in."""
        assert install.cwd is not None
        target = posixpath.normpath(posixpath.join(install.cwd, name))
        if mount := next((m for m in install.mounts if (target + "/").startswith(m.rstrip("/") + "/")), None):
            raise DockerfileError(
                f"line {number}: a cache or tmpfs mount over {mount} covers {target} while this RUN runs, so the "
                "install may read another file than the one COPY put there"
            )
        host = _find_copied_file(copies, target, context, number, ignore_rules)
        reader.check_untouched(number, host, target, install.seen)
        return host

    def check_glob(glob: str, install: _Install) -> None:
        """An unquoted `name[extra]` is read as written only when the folder the install runs in can't hold a name
        the glob matches (`sixa` for `six[a]`, which the shell would put in its place)."""
        quote = f"quote it ('{glob}') so the shell leaves it as it is"
        folder = install.cwd
        why = None
        if folder is None:
            why = "the folder it runs in isn't known"
        elif not image_read:
            why = f"the image may have files in {folder}"
        elif (folder != "/" or not official) and (folder == "/" or folder.split("/")[1] in _IMAGE_FOLDERS):
            why = f"{folder} is a folder of the image, which may hold files"
        if why is None and folder is not None:
            if copy := next((c for c in copies if c.foreign is not None and _within(c.dest, {folder})), None):
                why = f"the COPY --from={copy.foreign} on line {copy.line} may put files in {folder}"
        if why is None and folder is not None:
            for line, word, cwd in [*reader.mentions[: install.seen], *reader.created[: install.created]]:
                if word.startswith("/") or cwd is not None:
                    path = posixpath.normpath(posixpath.join(cwd or "/", word))
                    if path == folder or folder.startswith(path.rstrip("/") + "/"):
                        why = f"line {line} may put files in {folder}"
                        break
                    if posixpath.dirname(path) == folder and (
                        fnmatch.fnmatchcase(posixpath.basename(path), glob) or re.search(r"[*?\[]", path)
                    ):
                        why = f"line {line} may put {posixpath.basename(path)} in {folder}"
                        break
                elif posixpath.basename(word) and fnmatch.fnmatchcase(posixpath.basename(word), glob):
                    why = f"line {line} may create {word}"
                    break
        if why is None:
            assert folder is not None
            root = [(name, None) for name in _OFFICIAL_ROOT] if folder == "/" else []
            for name, copy_line in [*root, *_names_in_folder(copies, dirs, folder)]:
                if fnmatch.fnmatchcase(name, glob):
                    by = (
                        f"the COPY on line {copy_line}"
                        if copy_line is not None
                        else "the image"
                        if name in _OFFICIAL_ROOT
                        else "a WORKDIR"
                    )
                    raise DockerfileError(
                        f"line {number}: {glob} is a glob to the shell, and {by} puts {name} in {folder}, "
                        f"which it matches, so pip would install {name}: {quote}"
                    )
            return
        raise DockerfileError(f"line {number}: {glob} is a glob to the shell, and {why}: {quote}")

    python_dirs: dict[str, tuple[int, list[str]]] = {}  # ENV PYTHONPATH and the others: (line, their folders)
    reader = _RunReader(report, pythons, image_read, copies, dirs)
    env: dict[str, str] = {}  # the ENV and ARG values wheelgap knows, as the shell of a RUN sees them
    # UV_PYTHON_DOWNLOADS set by an ENV or ARG to a value that turns Python downloads off, or to one wheelgap can't
    # tell (`ENV UV_PYTHON_DOWNLOADS=$DL` with DL unknown). Kept apart from env, which forgets a value it can't read.
    downloads_off_env = False
    uv_system = False  # ENV UV_SYSTEM_PYTHON=1: uv reads it as --system
    uv_value_errors: dict[str, str] = {}  # ENV and ARG UV_ settings whose values uv refuses, for a uv install
    uv_settings: dict[str, str] = {}  # the UV_ settings an ENV or ARG put in the environment, with where
    # PYTHONPATH, PYTHONUSERBASE and PYTHONHOME as the last ENV or ARG set them: (line, entries as written, or None)
    startup_env: dict[str, tuple[int, list[str] | None]] = {}
    arg_values: dict[str, bool] = {}  # the names in env that an ARG set, and whether --build-arg gave the value
    bash = False  # SHELL ["/bin/bash", "-c"]: `&>` is a redirect, not `&`
    env_names: set[str] = set()  # the names an ENV set
    # Values that follow from what BuildKit expands an ARG with no value to: "" when the base image doesn't set the
    # name (the ARG never reaches the state's environment, dispatchArg in dockerfile2llb/convert.go, so the image's
    # value would stay), so `ENV UV_NO_CACHE=$MODE` after `ARG MODE` may be "", and so may `ENV M2=$MODE`. In a stage
    # built FROM another one, a parent's ARG is "" in the first reading and keeps the parent's value in the second
    # (see the stage boundary below). A UV_ value is refused if uv refuses it under either reading, but a reading is
    # never taken as the value: the image may set the name.
    assumed: tuple[dict[str, str], dict[str, str]] = ({}, {})
    valued: set[str] = set()  # names an ENV, or an ARG of this stage, gave a value, known or not
    stage_args: set[str] = set()  # names an ARG of this stage gave a value
    carried: set[str] = set()  # a parent stage's ARGs, which an `ARG NAME` with no value leaves as they were
    global_defaults = global_args.defaults if not global_args.unreadable else {}

    installs_read: list[tuple[int, int]] = []  # (line, how many InputsReport.scripts come before it) per install read

    def kept_versions(
        install: _Install,
        constraint_paths: tuple[Path, ...],
        hosts: tuple[Path, ...],
        project: tuple[Path, list[Package]] | None = None,
    ) -> None:
        """Note each unpinned requirement of the install (in its -r files, or named on the line) that an earlier
        install in the same environment already put there. Without --upgrade, pip and uv keep an installed version
        that satisfies the requirement (pip 26.3 and uv 0.13: `Requirement already satisfied`), so the build may
        never fetch the newest release wheelgap checks. Then remember what this install leaves installed."""
        tool = "uv pip" if install.uv else "pip"
        # (package, where it is required, what an earlier-install note calls it, whether a note may name it)
        own: list[tuple[Package, str, str, bool]] = [
            (pkg, pkg.origin or host.name, pkg.origin or host.name, True)
            for host in hosts
            if install.uv or not _PIP_PYLOCK_NAME_RE.fullmatch(host.name)  # a pylock is a lock, not requirements
            for pkg in parse_requirements(host, constraint_paths, hosts).packages
        ]
        # A name beside -r files also gets the -c lines inside them (sources.parse_named_requirements), which may pin
        # it: noted only on a line that names packages alone.
        own += [(requirement_to_package(name, ""), name, f"{tool} install {name}", not hosts) for name in install.names]
        if project is not None:
            host, packages = project
            own += [(pkg, host.name, host.name, True) for pkg in packages]
        if not install.uv and any(_PIP_PYLOCK_NAME_RE.fullmatch(host.name) for host in hosts):
            # pip installs a lock's own versions over what is there (pip 26.3), and the lock isn't read here.
            for key in [key for key in earlier if key[0] == install.env]:
                del earlier[key]
        # pip resolves every requirement of the line on one package together (-r files and names alike): a pin
        # anywhere on the line, or a range the earlier release falls outside, decides what is installed.
        by_key: dict[str, list[tuple[Package, str, str, bool]]] = {}
        for entry in own:
            by_key.setdefault(entry[0].key, []).append(entry)
        for package, entries in by_key.items():
            key = (install.env, package)
            if package in pytorch_installs.get(install.env, {}):
                earlier.pop(key, None)  # don't say a PyPI version was checked for this requirement
                continue
            before = earlier.get(key)
            pkgs = [pkg for pkg, _, _, _ in entries]
            pin = next((pkg.version for pkg in pkgs if pkg.version is not None), None)
            if any(pkg.markers for pkg in pkgs) or (
                before is not None and pin is None and not all(may for _, _, _, may in entries)
            ):
                # A marker (installed or not by the target) or a name a -c line inside a -r file may pin: what
                # this line leaves installed isn't known.
                earlier.pop(key, None)
            elif install.upgrade or pin is not None or any(pkg.skip is not None for pkg in pkgs) or before is None:
                # Upgraded, pinned (installed as written), a URL or path, or new here: this line's.
                earlier[key] = (number, entries[0][2], pin)
            elif not all(_satisfies(before[2], pkg.spec) for pkg in pkgs):
                earlier[key] = (number, entries[0][2], None)  # the earlier pin is replaced by the newest match
            else:
                report.notes.append(
                    (
                        number,
                        "kept-version",
                        f"{pkgs[0].name} is already installed by line {before[0]} ({before[1]}); {tool} keeps that "
                        f"version if it satisfies {entries[0][1]}, and wheelgap checked the newest release",
                    )
                )

    def read_sync(install: _Install) -> None:
        """`uv sync --locked`/`--frozen`: the uv.lock in its working folder is the input, found the way -r FILE is."""
        nonlocal sync_line
        if install.unseen:
            # As for a pip install: a line wheelgap can't see into may change what this sync reads or the Python
            # and uv it runs.
            line, what = report.unseen[0]
            where = "on the same line" if line == number else f"on line {number}"
            raise DockerfileError(
                f"line {line}: this line {what}, and wheelgap can't see into it. It comes before the install "
                f"{where}, and may change what that install fetches or the pip and Python it runs, so "
                "--dockerfile-inputs doesn't answer (such a line is only passed over, with a warning, after the "
                "last install it reads)"
            )
        installs_read.append((number, install.scripts))
        if uv_syncs is None:  # the caller doesn't check a sync's lock by uv's rules
            raise DockerfileError(f"line {number}: `uv sync` isn't read here")
        if sync_line is not None:
            raise DockerfileError(
                f"line {number}: a second `uv sync` line isn't read yet (the one on line {sync_line} is)"
            )
        if install.cwd is None:
            raise DockerfileError(install.cwd_error or f"line {number}: `uv sync` runs in a folder that isn't known")
        project = install.cwd
        ancestors = {project}
        while project != "/":
            project = posixpath.dirname(project)
            ancestors.add(project)
        if "UV_PROJECT_ENVIRONMENT" in env:
            raise DockerfileError(
                f"line {number}: ENV UV_PROJECT_ENVIRONMENT is set, and `uv sync` may then install into an "
                "environment with a Python --dockerfile-inputs doesn't know"
            )
        # A .python-version, a .venv uv would reuse, or a config file changes which Python and packages the sync
        # gets. A copied .python-version in the project's folder is read and its pin checked as the sync's Python;
        # one above it, one created earlier, a .python-versions (uv 0.13.9 reads its first version), the global pin
        # `uv python pin --global` writes in its user config folder ($XDG_CONFIG_HOME/uv or ~/.config/uv — any
        # folder called uv counts) and a copied .venv are errors, as they were. A .venv a plain `python -m venv`
        # makes is not one (reader.venvs knows its Python is the image's).
        pins = (".python-version", ".python-versions")

        def pin_folder(folder: str) -> bool:
            return folder in ancestors or posixpath.basename(folder) == "uv"

        for line, word, cwd in reader.mentions[: install.seen]:
            if word.startswith("/") or cwd is not None:
                path = posixpath.normpath(posixpath.join(cwd or "/", word))
                put = posixpath.basename(path) in pins and pin_folder(posixpath.dirname(path))
            else:
                put = posixpath.basename(word) in pins
            if put:
                raise DockerfileError(
                    f"line {line}: this line may put a {posixpath.basename(word)} where `uv sync` on line {number} "
                    "reads it, which may make uv use another Python than the one checked"
                )
        if copy_line := _copied_name(copies, (".python-versions",), pin_folder, ignore_rules):
            raise DockerfileError(
                f"line {copy_line}: a .python-versions in the project's folder (or uv's config folder) may make "
                f"`uv sync` on line {number} use another Python than the one checked"
            )
        if copy_line := _copied_name(
            copies, (".python-version",), lambda folder: posixpath.basename(folder) == "uv", ignore_rules
        ):
            raise DockerfileError(
                f"line {copy_line}: a .python-version in uv's config folder may make `uv sync` on line {number} "
                "use another Python than the one checked"
            )
        pin: str | None = None
        pin_file: Path | None = None
        if copy_line := _copied_name(copies, (".venv",), lambda folder: folder == install.cwd, ignore_rules):
            raise DockerfileError(
                f"line {copy_line}: a .venv in the project's folder may give `uv sync` on line {number} an "
                "environment with a Python --dockerfile-inputs doesn't know"
            )
        if refused := next(
            (
                (copy, why)
                for copy in copies
                if (why := _copies_uv_config(copy, context, ignore_rules, "uv sync")) is not None
            ),
            None,
        ):
            copy, why = refused
            raise DockerfileError(f"line {copy.line}: {why}")
        uv_lock = copied_project_file("uv.lock", install)
        pyproject = copied_project_file("pyproject.toml", install)
        if uv_lock in found and not installed_by_uv[uv_lock]:
            raise DockerfileError(
                f"line {number}: {uv_lock.name} is installed by pip on line {found[uv_lock]} and by `uv sync` "
                "here, which --dockerfile-inputs doesn't read"
            )
        if pyproject != uv_lock.with_name("pyproject.toml"):
            raise DockerfileError(
                f"line {number}: `uv sync` reads uv.lock and pyproject.toml from one folder, and "
                "--dockerfile-inputs reads the pyproject.toml beside the lock in the build context: "
                f"{uv_lock.relative_to(context)} and {pyproject.relative_to(context)} aren't beside each other"
            )
        # The lock check (sources._uv_build_restrictions) applies a uv.toml beside the lock on disk. One a COPY
        # brings was refused above; one left out of the image (not copied, or left out by .dockerignore) isn't
        # read by `uv sync` there, so checking with it would answer for settings the image doesn't have.
        beside = uv_lock.with_name("uv.toml")
        if beside.is_file() and _uv_config_reason(beside, "uv.toml", "uv.toml", "uv sync"):
            raise DockerfileError(
                f"line {number}: {beside.relative_to(context).as_posix()} sits beside the lock in the build context "
                "but no COPY brings it beside the lock in the image, so `uv sync` there doesn't read it, and "
                "wheelgap's lock check would apply its settings"
            )
        # With no uv settings beside the lock, the lock check applies the nearest ones above its folder on disk, as uv
        # does (sources._find_uv_settings). A COPY that brings uv settings was refused above, so the image has none
        # of them above the project, and checking with them would answer for settings `uv sync` there doesn't read.
        if (above := uv_lock_settings_above(uv_lock)) is not None:
            config, keys = above
            try:
                shown = Path(os.path.relpath(config, context.absolute())).as_posix()
            except ValueError:  # another drive on Windows
                shown = str(config)
            raise DockerfileError(
                f"line {number}: {shown} sets {', '.join(keys)} in a folder above the lock on disk, which wheelgap's "
                "lock check would apply, but no COPY brings it into the image, so `uv sync` there doesn't read it"
            )
        # uv 0.13.9 reads the .python-version in the project's folder, and with none there one in a folder above it
        # only up to the workspace root (one above a plain project is ignored), so a pin in the sync's folder is
        # read, resolved like the lock (an ignore rule that leaves it out of a copied folder means the image has
        # none there), and one copied above it is refused, as which project roots the workspace isn't read.
        target = posixpath.join(install.cwd, ".python-version")
        if mount := next((m for m in install.mounts if (target + "/").startswith(m.rstrip("/") + "/")), None):
            raise DockerfileError(
                f"line {number}: a cache or tmpfs mount over {mount} covers {target} while this RUN runs, so "
                "the install may read another file than the one COPY put there"
            )
        pin_file = _copied_file_or_none(copies, target, context, number, ignore_rules, ignored_is_absent=True)
        if pin_file is None and (
            copy_line := _copied_name(
                copies, (".python-version",), lambda folder: folder in ancestors and folder != install.cwd, ignore_rules
            )
        ):
            raise DockerfileError(
                f"line {copy_line}: a .python-version in a folder above the project's may make `uv sync` on line "
                f"{number} use another Python than the one checked (uv reads it when that folder is the workspace "
                "root, which --dockerfile-inputs doesn't read)"
            )
        if pin_file is not None:
            try:
                written = pin_file.read_bytes().decode("utf-8-sig").splitlines()[0].strip()
            except (OSError, UnicodeDecodeError, IndexError) as exc:
                raise DockerfileError(f"line {number}: {pin_file.name} can't be read for its pin: {exc}") from exc
            if re.fullmatch(r"\d+\.\d+(\.\d+)?t?", written) is None:
                raise DockerfileError(
                    f"line {number}: {pin_file.relative_to(context).as_posix()} pins {written!r}, which isn't a "
                    "CPython version (X.Y, X.Y.Z or X.Yt) --dockerfile-inputs can check"
                )
            pin = written
        # uv fetches a Python the pin names only when downloads are on: UV_PYTHON_DOWNLOADS is auto, automatic,
        # true or 1 (auto by default). With them off (the flag, or an ENV, ARG or RUN-line setting that says
        # otherwise) uv can only use the image's own Python, so a pin for another one makes the sync fail where
        # wheelgap answered for it.
        downloads_off = install.no_python_downloads or "UV_PYTHON_DOWNLOADS" in reader.ambiguous or downloads_off_env
        if pin is not None and downloads_off:
            pin_xy = re.fullmatch(r"(\d+\.\d+)(\.\d+)?(t?)", pin)
            assert pin_xy is not None  # checked above
            # The image's patch release isn't known, so a patch pin can't be shown to be the one uv finds in it.
            if image_python is None or pin_xy[2] or pin_xy[1] + pin_xy[3] != image_python:
                raise DockerfileError(
                    f"line {number}: `uv sync` gets Python {pin} from its .python-version, but downloads are off "
                    "here (--no-python-downloads, or UV_PYTHON_DOWNLOADS other than auto, automatic, true or 1), and "
                    f"the image's own Python is {image_python or 'not known'}, so uv may not get Python {pin}"
                )
        try:
            project_table = tomllib.loads(pyproject.read_bytes().decode("utf-8-sig")).get("project")
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise DockerfileError(f"line {number}: {pyproject.name} can't be read for requires-python: {exc}") from exc
        requires = project_table.get("requires-python") if isinstance(project_table, dict) else None
        if requires is not None:
            try:
                specifier = SpecifierSet(requires) if isinstance(requires, str) else None
            except InvalidSpecifier:
                specifier = None
            if specifier is None:
                raise DockerfileError(
                    f"line {number}: pyproject.toml's requires-python ({requires}) isn't a valid specifier"
                )
            sync_pythons = [pin] if pin is not None else list(pythons or ())
            if not sync_pythons:
                raise DockerfileError(
                    f"line {number}: pyproject.toml needs Python {requires} for `uv sync`, but which Python the "
                    "check is for isn't known"
                )
            for python in sync_pythons:
                if Version(python.removesuffix("t")) not in specifier:
                    if pin is not None:
                        raise DockerfileError(
                            f"line {number}: pyproject.toml needs Python {requires} for `uv sync`, but the "
                            f".python-version pins {python}"
                        )
                    raise DockerfileError(
                        f"line {number}: pyproject.toml needs Python {requires} for `uv sync`, and uv would use "
                        f"another Python than the {python} checked"
                    )
        installed_by_uv[uv_lock] = True
        used_constraints[uv_lock] = ()
        used_line_files[uv_lock] = ()
        if includes is not None:
            includes[number, uv_lock] = ()
        uv_syncs[number, uv_lock] = (install.sync_no_dev, pyproject, pin, pin_file)
        found.setdefault(uv_lock, number)
        sync_line = number
        # An unread COPY or ADD before the one that copies FILE may still put a pip config file in the image.
        if unread := next((copy for copy in copies if copy.error), None):
            raise DockerfileError(f"line {unread.line}: {unread.error}")

    def read_project(install: _Install) -> None:
        if install.cwd is None:
            raise DockerfileError(install.cwd_error or f"line {number}: pip install . needs a known working folder")
        if dependencies:
            raise DockerfileError(f"line {number}: pip install . checks only direct project dependencies; drop --deps")
        try:
            host = copied_project_file("pyproject.toml", install)
        except DockerfileError as e:
            if "isn't copied from the build context" in str(e) and any(
                name in ("setup.py", "setup.cfg") for name, _ in _names_in_folder(copies, dirs, install.cwd)
            ):
                raise DockerfileError(
                    f"{e}; projects that use setup.py or setup.cfg without pyproject.toml aren't read"
                ) from None
            raise
        if host in found and host not in report.projects:
            raise DockerfileError(
                f"line {number}: {host.name} was already read in another format on line {found[host]}"
            )
        try:
            source = load_file(host, kind="pyproject")
        except (SourceError, OSError, UnicodeError) as e:
            error = str(e).removeprefix(f"{host}: ")
            if error.startswith("no [project] table"):
                error += "; Poetry metadata outside [project] isn't read"
            raise DockerfileError(f"line {number}: pip install .: pyproject.toml: {error}") from None
        if source.pyproject_groups_only:
            raise DockerfileError(f"line {number}: pip install .: pyproject.toml has no [project] table")
        if uv_only := _uv_only_settings(source):
            # The pyproject reader answers as uv would (wheelgap pyproject.toml); pip ignores these settings, so the
            # rows would show uv's answer for an install pip makes.
            raise DockerfileError(
                f"line {number}: pip install .: pyproject.toml has uv settings that pip ignores "
                f"({', '.join(uv_only)}), so wheelgap can't answer as pip installs it"
            )
        report.projects.add(host)
        report.notes.append(
            (
                number,
                "local-project",
                "pip install . reads the direct dependencies in pyproject.toml; "
                "the project's own wheel and its isolated build requirements aren't checked",
            ),
        )
        found.setdefault(host, number)
        installed_by_uv[host] = False
        used_constraints[host] = ()
        used_line_files[host] = ()
        if includes is not None:
            includes[number, host] = ()
        if previous := pytorch_installs.get(install.env):
            report.pytorch_files.setdefault(host, {}).update(previous)
        kept_versions(install, (), (), (host, source.packages))

    def read_install(install: _Install) -> None:
        if run_error:
            raise DockerfileError(run_error)
        if reader.config_error:
            raise DockerfileError(reader.config_error)
        if install.uv and reader.uv_config_error:
            raise DockerfileError(reader.uv_config_error)
        if error := next(
            (e for n, e in uv_value_errors.items() if _uv_reads(n, install) and n not in install.uv_run), None
        ):
            raise DockerfileError(error)
        settings = uv_settings | dict.fromkeys(install.uv_env, "on this RUN")
        if install.uv and (problem := _uv_env_problem(install.uv_flags, settings)):
            raise DockerfileError(f"line {number}: {problem}")
        if install.sync:
            read_sync(install)
            return
        if install.pytorch and dependencies:
            raise DockerfileError(
                f"line {number}: --deps can't check an install using {PYTORCH_INDEX}, whose packages may change "
                "the dependency set; drop --deps to check the other lines"
            )
        if install.no_deps and dependencies:
            tool = "uv pip" if install.uv else "pip"
            raise DockerfileError(
                f"line {number}: {tool} install --no-deps installs no dependencies, and --deps would check "
                "them: drop --deps"
            )
        if install.unseen:
            # A line wheelgap can't see into may change what this install fetches (a requirements file, a pip config
            # file, PIP_ settings) or the pip and Python it runs: no answer is given. One after the last install
            # can't change what the read installs fetch, so it is only a warning.
            line, what = report.unseen[0]
            where = "on the same line" if line == number else f"on line {number}"
            raise DockerfileError(
                f"line {line}: this line {what}, and wheelgap can't see into it. It comes before the install "
                f"{where}, and may change what that install fetches or the pip and Python it runs, so "
                "--dockerfile-inputs doesn't answer (such a line is only passed over, with a warning, after the "
                "last install it reads)"
            )
        # After the lines it can't see into, which say why first: code Python runs at start-up, before pip.
        startup: dict[str, tuple[str, list[str] | None]] = {
            name: (f"by the ENV or ARG on line {line}", entries) for name, (line, entries) in startup_env.items()
        }
        for name, entries in install.python_env.items():
            where, before = startup.get(name, ("", []))
            startup[name] = (
                f"{where + ' and ' if where else ''}on this RUN",
                None if entries is None or before is None else [*before, *entries],
            )
        if problem := _python_path_problem(
            number,
            startup,
            install.cwd,
            copies,
            reader.folder_writes[: install.writes],
            reader.mentions[: install.seen],
        ):
            raise DockerfileError(problem if problem.startswith("line ") else f"line {number}: {problem}")
        if dependencies and install.scripts:
            # As for a COPY --from before an install: what the project's code installed first, pip keeps, and with
            # --deps that changes the dependency set the install fetches. The command is quoted in full, as the
            # warning quotes it: the first word or two can't say which part of the line was meant.
            line, _, shown_command, _, _ = report.scripts[0]
            where = "on the same line" if line == number else f"on line {number}"
            raise DockerfileError(
                f"line {line}: this line runs `{shown_command}`, which runs the project's own code and may install "
                f"Python packages before the install {where}; with --deps they change what that install fetches"
            )
        installs_read.append((number, install.scripts))
        foreign = [
            copy for copy in copies if copy.foreign is not None and not copy.uv_binaries and _may_hold_packages(copy)
        ]
        if dependencies and foreign:
            # pip keeps a package the copy brought if it satisfies a requirement, and that older copy's own
            # dependencies then decide what else is fetched: the set --deps follows isn't known.
            raise DockerfileError(
                f"line {foreign[0].line}: COPY --from={foreign[0].foreign} may bring installed packages, which pip "
                f"keeps, and with --deps their dependencies change what the install on line {number} fetches"
            )
        if install.module and (
            shadow := next(
                (
                    c
                    for c in foreign
                    if install.cwd is None
                    or c.dest == install.cwd
                    or (posixpath.dirname(c.dest) == install.cwd and _importable(posixpath.basename(c.dest)))
                ),
                None,
            )
        ):
            # `python -m pip` puts the working folder first on sys.path: a pip (or a module pip imports) copied
            # there is the one that runs.
            raise DockerfileError(
                f"line {shadow.line}: COPY --from={shadow.foreign} may put files in "
                f"{install.cwd or 'the working folder'}, and `python -m pip` on line {number} imports from that "
                "folder first, so it may run another pip"
            )
        uv = install.uv
        if uv and (
            refused := next(
                ((copy, why) for copy in copies if (why := _copies_uv_config(copy, context, ignore_rules)) is not None),
                None,
            )
        ):
            copy, why = refused
            raise DockerfileError(f"line {copy.line}: {why}")
        if uv and dependencies:
            # A dependency is a range, resolved here by pip's rules (see the pins asked for below).
            raise DockerfileError(
                f"line {number}: uv pip install isn't read with --deps: wheelgap follows dependencies as pip "
                "resolves them, and uv can pick other versions"
            )
        if install.project:
            if unread := next((copy for copy in copies if copy.error), None):
                raise DockerfileError(f"line {unread.line}: {unread.error}")
            read_project(install)
            return
        constraint_paths = tuple(copied_requirements(file, "-c", uv, install) for file in install.constraints)
        if constraint_paths and constraints is None:  # never read the requirements without their constraints
            raise DockerfileError(f"line {number}: pip install -c FILE isn't read here")
        hosts = tuple(copied_requirements(file, "-r", uv, install) for file in install.files)
        if len(hosts) > 1:
            # pip reads every -r file of the line into one install, so each file's option lines count for the
            # others' requirements: never read one file without the rest.
            if line_files is None:
                raise DockerfileError(f"line {number}: pip install with more than one -r FILE isn't read here")
            if not uv and (lock := next((host for host in hosts if _PIP_PYLOCK_NAME_RE.fullmatch(host.name)), None)):
                # pip picks a lock's files with the --no-binary and --only-binary of the line's requirements files,
                # in either order (pip 26.3: "No binaries permitted for fastlib"), which the pylock.toml reader
                # doesn't follow.
                raise DockerfileError(
                    f"line {number}: pip install -r {lock.name} with other -r files: pip picks the lock's files "
                    "with the options of the line's requirements files, which --dockerfile-inputs doesn't read: "
                    "install the lock on a line of its own"
                )
        for host in hosts:
            if host in report.projects:
                raise DockerfileError(
                    f"line {number}: {host.name} was already read as project metadata on line {found[host]}"
                )
            # Read as load_inputs will read it: with the line's -c files and its other -r files, and through every
            # include, so a requirement in an included file (or in a -r inside a constraints file) counts, and a
            # requirement that only a constraint pins with == counts as pinned.
            unpinned = (
                [p for p in parse_requirements(host, constraint_paths, hosts).packages if not p.version]
                if install.prefer_binary and not dependencies
                else []
            )
            if install.prefer_binary and (dependencies or unpinned):
                where = host.name
                if unpinned and unpinned[0].origin != host.name:
                    where = f"{unpinned[0].origin} (read with {host.name})"
                # With it pip takes an older release that has a wheel over a newer one that has none, and
                # wheelgap checks the newest release a requirement allows: only a pin gives both the same one.
                raise DockerfileError(
                    f"line {number}: pip install --prefer-binary makes pip pick an older release that has a "
                    f"wheel, so it's only read when every requirement in {where} is pinned with == "
                    "and --deps isn't used"
                )
            if host in found and used_constraints[host] != constraint_paths:
                raise DockerfileError(
                    f"line {number}: {host.name} is installed again with other -c files than on line "
                    f"{found[host]}, which --dockerfile-inputs doesn't read"
                )
            if (
                host in found
                and used_line_files[host] != hosts
                and _read_with(host, constraint_paths, used_line_files[host], dependencies)
                != _read_with(host, constraint_paths, hosts, dependencies)
            ):
                # The other -r files' options change what pip picks for this file's requirements, and wheelgap
                # checks each file once.
                raise DockerfileError(
                    f"line {number}: {host.name} is installed again with other -r files than on line "
                    f"{found[host]}, whose option lines change what pip picks for it, which --dockerfile-inputs "
                    "doesn't read"
                )
            if host in found and installed_by_uv[host] != uv:
                raise DockerfileError(
                    f"line {number}: {host.name} is installed by pip on one line and by uv on another (line "
                    f"{found[host]}), which --dockerfile-inputs doesn't read"
                )
            if uv:
                if uv_installs is None:  # never check a file uv installs by pip's rules
                    raise DockerfileError(f"line {number}: uv pip install -r FILE isn't read here")
                uv_installs.add((number, host))
            installed_by_uv[host] = uv
            used_constraints[host] = constraint_paths
            used_line_files.setdefault(host, hosts)
            found.setdefault(host, number)
        for glob in install.globs:
            check_glob(glob, install)
        if install.pytorch:
            if lock := next((host for host in hosts if _PIP_PYLOCK_NAME_RE.fullmatch(host.name)), None):
                # pip installs a lock as a lock, not as requirements, and the PyTorch reading is for requirements.
                raise DockerfileError(
                    f"line {number}: pip install -r {lock.name} with a PyTorch index option isn't read by "
                    "--dockerfile-inputs: only a requirements file is"
                )
            report.pytorch_lines.append(number)
            current = pytorch_installs.setdefault(install.env, {})
            for name in install.names:
                current[requirement_to_package(name, "").key] = number
            for host in hosts:
                for pkg in parse_requirements(host, constraint_paths, hosts).packages:
                    current[pkg.key] = number
        if previous := pytorch_installs.get(install.env):
            for host in hosts:
                report.pytorch_files.setdefault(host, {}).update(previous)
            for name in install.names:
                key = requirement_to_package(name, "").key
                if key in previous:
                    report.pytorch_named.setdefault(number, {})[key] = previous[key]
        if install.names:
            loose = [
                name for name in install.names if requirement_to_package(name, "").version is None
            ]  # with a marker or extras, a pin is still a pin
            if install.prefer_binary and (dependencies or loose):
                raise DockerfileError(
                    f"line {number}: pip install --prefer-binary makes pip pick an older release that has a "
                    "wheel, so it's only read when every requirement on the line is pinned with == "
                    "and --deps isn't used"
                )
            # A lock sets no options for the names beside it.
            files = tuple(host for host in hosts if uv or not _PIP_PYLOCK_NAME_RE.fullmatch(host.name))
            # One entry per RUN line and installer: `pip install a && pip install b` names a and b on the line, unless
            # the installs read different -r files, whose options count for their own install's names only.
            if (
                report.named
                and report.named[-1][0] == number
                and report.named[-1][2] == uv
                and report.named_files[-1] == files
            ):
                report.named[-1][1].extend(install.names)
            else:
                report.named.append((number, list(install.names), uv))
                report.named_files.append(files)
        kept_versions(install, constraint_paths, hosts)
        # An unread COPY or ADD before the one that copies FILE may still put a pip config file in the image.
        if unread := next((copy for copy in copies if copy.error), None):
            raise DockerfileError(f"line {unread.line}: {unread.error}")

    number = final_line
    for item in stream:
        if item is None:
            # A new stage of the chain, built FROM the one just read. Its files, WORKDIR, ENV and SHELL are the
            # parent's. Whether the parent's ARGs are still set depends on the BuildKit version (newer ones carry
            # them over: `ds.buildArgs = append(ds.buildArgs, ds.base.buildArgs...)` in dockerfile2llb/convert.go),
            # so their values are forgotten: an install that needs one is an error, not a guess. A UV_ value made
            # from one is refused if uv refuses it either as "" or as the parent's value.
            parent_args = stage_args - env_names
            for name in parent_args:
                value = env.get(name, assumed[1].get(name))
                assumed[0][name] = ""
                if value is None:
                    assumed[1].pop(name, None)
                else:
                    assumed[1][name] = value
            carried |= parent_args
            valued -= parent_args
            stage_args.clear()
            for name in arg_values:
                env.pop(name, None)
            if "UV_PYTHON_DOWNLOADS" in arg_values:
                downloads_off_env = True  # its value is forgotten: it may be off
            arg_values.clear()
            continue
        number, instruction = item
        parts = re.split(r"[ \t\v\f\r]+", instruction, maxsplit=1)
        keyword, args = parts[0].upper(), (parts[1].strip() if len(parts) > 1 else "")
        if keyword == "ONBUILD" and number < final_line:
            # A trigger of a stage the final stage builds on runs in the stage built FROM it.
            raise DockerfileError(
                f"line {number}: ONBUILD in a stage the final stage builds on isn't read by --dockerfile-inputs"
            )
        if keyword == "WORKDIR":
            if not re.fullmatch(r"[A-Za-z0-9_./-]+", args, re.ASCII):
                workdir, workdir_error = None, f"line {number}: WORKDIR {args}: only a literal path is read ({_PLAIN})"
            elif args.startswith("/"):
                workdir, workdir_error = posixpath.normpath(args), None
            elif workdir is not None:
                workdir = posixpath.normpath(posixpath.join(workdir, args))
            if workdir is not None:
                _add_dir(dirs, workdir)
        elif keyword == "COPY":
            copies.append(copy := _read_copy(number, args, workdir, dirs, context, context_label, ignore_rules))
            if (
                copy.foreign is None
                and copy.error is None
                and (
                    landed := _copy_over_python(
                        copy,
                        python_dirs.get("PATH", (0, []))[1],
                        python_dirs.get("PYTHONPATH", (0, []))[1],
                        reader.venvs,
                    )
                )
            ):
                # As a RUN's write there is (_over_python): it may be the pip, Python or uv a later install runs,
                # or code Python runs at start-up (a .pth file, sitecustomize) that changes what pip does.
                report.unseen.append((number, f"copies {_shown(landed, 80)}, which a later pip, Python or uv may use"))
            if _copies_config(copy, _PIP_CONFIG_NAMES, context, ignore_rules) or (
                copy.foreign is not None and _within(copy.dest, reader.config_dirs)
            ):
                run_error = f"line {number}: a pip config file may change what pip installs"
            if copy.foreign is not None and _may_hold_packages(copy):
                what = f"COPY --from={copy.foreign} {' '.join(copy.foreign_paths)} {copy.dest}"
                report.copied.append((number, what))
                if named := next(
                    ((var, line) for var, (line, folders) in python_dirs.items() if _within(copy.dest, set(folders))),
                    None,
                ):
                    # PYTHONPATH and friends were set before: Python now uses what this brings (patch B).
                    report.unseen.append(
                        (number, f"copies files into a folder ENV {named[0]} on line {named[1]} names ({what})")
                    )
                if _over_image_python(copy.dest) or _within(copy.dest, tuple(reader.venvs)):
                    # It may put another pip or Python in place of the one a later install runs.
                    report.unseen.append((number, f"copies files over the image's Python or pip ({what})"))
            elif copy.foreign is not None:
                report.passed("copy-from", number)
        elif keyword == "ADD":
            copies.append(_Copy(number, (), "", False, "ADD isn't read by --dockerfile-inputs, use COPY"))
        elif keyword == "SHELL":
            # RUN lines are split by the POSIX shell's rules, which sh, dash, ash and bash share for what is read
            # (bash's own expansions, brace lists and process substitution, are never taken as plain words).
            if not _SHELL_RE.fullmatch(args):
                run_error = (
                    f"line {number}: SHELL {_shown(args, 60)} changes how RUN lines run: --dockerfile-inputs only "
                    "reads sh, dash, ash and bash run with -c (and -e, -u, -x, -o pipefail)"
                )
            bash = re.match(r'\[\s*"(?:/bin/|/usr/bin/)?bash"', args) is not None
        elif keyword in ("ENV", "ARG"):
            if re.search(r"(?<![A-Za-z0-9_])BASH_ENV(?![A-Za-z0-9_])", args):
                bash_env = number
            before = dict(env)  # an ENV's values are expanded with the values before it
            assumed_before = tuple(dict(world) for world in assumed)
            pairs = _env_pairs(keyword, args, build_args or {}, global_defaults)
            if pairs is None:
                # Forget only the names the instruction may have changed.
                names = _env_written_names(keyword, args)
                if names is None:
                    env.clear()
                    for world in assumed:
                        world.clear()
                else:
                    for name in names:
                        env.pop(name, None)
                        for world in assumed:
                            world.pop(name, None)
                if re.search(r"(?<![A-Za-z0-9_])(?:PIP|UV)_", args):
                    run_error = f"line {number}: an {keyword} setting PIP_ or UV_ variables changes what pip installs"
                elif _key_has_variable(keyword, args):
                    # BuildKit expands an ENV or ARG key too (expandKvp, ArgCommand.Expand): `ENV $N=…` with
                    # N=PIP_INDEX_URL sets PIP_INDEX_URL.
                    run_error = (
                        f"line {number}: this {keyword} names its variable with a variable, so it may set any of them, "
                        "PIP_ and UV_ settings too, and change what pip or uv installs"
                    )
                if "PATH" in args:
                    # An ENV or ARG wheelgap can't split that may set PATH: read its value as written if it can.
                    written = _written_value(args, "PATH") if keyword == "ENV" else None
                    expanded_path = _expand_word(written, before) if written is not None else None
                    reader.path = (
                        reader._path_entry(expanded_path[0], f"ENV PATH on line {number}")
                        if expanded_path is not None
                        else ("unknown", f"the {keyword} on line {number} may change PATH")
                    )
                continue
            for name, value, unset in pairs:
                if keyword == "ARG":
                    before = dict(env)
                    assumed_before = tuple(dict(world) for world in assumed)
                arg_values.pop(name, None)
                if keyword == "ARG" and value is not None:
                    arg_values[name] = name in (build_args or {})
                if unset and name not in env and name not in valued and name not in carried:
                    for world in assumed:
                        world[name] = ""
                if not unset:
                    valued.add(name)
                    carried.discard(name)
                    if keyword == "ARG":
                        stage_args.add(name)
                    for world in assumed:
                        world.pop(name, None)
                if unset:
                    # An ARG with no default and no --build-arg isn't in the RUN's environment (dispatchArg).
                    if _installer_setting(name):
                        report.notes.append(
                            (
                                number,
                                "arg-unset",
                                f"ARG {name} has no default, so the build is read as run without --build-arg "
                                f"{name}: a build that passes it may install other files",
                            )
                        )
                    continue
                if name.startswith("UV_"):
                    uv_settings[name] = f"by the {keyword} on line {number}"
                own_value = value  # before an ENV of the same name makes it ambiguous
                if keyword == "ARG" and name in env_names:
                    # BuildKit puts an ARG with a value in the environment over an earlier ENV of the same name
                    # (dispatchArg: `d.state.AddEnv` in dockerfile2llb/convert.go); the classic builder keeps the
                    # ENV. Which one a RUN sees depends on the builder, so the value isn't known.
                    reader.ambiguous[name] = number
                    value = None
                if keyword == "ENV":
                    env_names.add(name)
                    reader.ambiguous.pop(name, None)
                if value is None:
                    env.pop(name, None)
                else:
                    env[name] = value
                # A value written with a variable (`ENV UV_NO_CACHE=$MODE`, `ARG M2=${MODE}`), as each reading of
                # `assumed` expands it.
                written = _written_value(args, name, keyword) if own_value is None else None
                if written is not None:
                    for world, world_before in zip(assumed, assumed_before, strict=True):
                        if (res := _expand_word(written, {**world_before, **before})) is not None and not res[1]:
                            world[name] = res[0]
                if name == "UV_PYTHON_DOWNLOADS":
                    downloads = value
                    if downloads is None and keyword == "ENV" and name not in reader.ambiguous:
                        written = _written_value(args, name)
                        res = _expand_word(written, before) if written is not None else None
                        downloads = res[0] if res is not None and not res[1] else None
                    downloads_off_env = downloads is None or downloads.lower() not in _UV_DOWNLOADS_ON
                if name == "PATH":
                    written = _written_value(args, name) if keyword == "ENV" else None
                    res = _expand_word(written, before) if written is not None else None
                    reader.path = (
                        reader._path_entry(res[0], f"ENV PATH on line {number}")
                        if res is not None
                        else ("unknown", f"the {keyword} on line {number} sets PATH")
                    )
                if name in _PYTHON_PATH_VARIABLES or name in _CONFIG_VARIABLES:
                    had_unknown = False
                    if keyword == "ENV":
                        raw_written = _written_value(args, name)
                        res = _expand_word(raw_written, before) if raw_written is not None else None
                        written = res[0] if res is not None else None
                        had_unknown = res is not None and res[1]
                    else:
                        written = _expand_known(value, before) if value is not None else None
                        had_unknown = written is not None and "$" in written
                    if name in _STARTUP_PATH_VARIABLES:
                        # Its entries as written, for _python_path_problem: `$NAME` left as written is its own unset
                        # value, which BuildKit expands to "" (an empty entry: the working folder); any other `$` or
                        # a value that can't be read is unknown.
                        own = (f"${name}", f"${{{name}}}") if had_unknown else ()
                        prior = startup_env.get(name, (0, []))[1]  # [] when never set: `$NAME` is then ""
                        entries = (
                            None
                            if written is None or (prior is None and any(e in own for e in written.split(":")))
                            else [x for e in written.split(":") for x in (prior or [""] if e in own else [e])]
                        )
                        known = entries is not None and not any("$" in e for e in entries)
                        startup_env[name] = (number, entries if known and name not in reader.ambiguous else None)
                    folders = [
                        posixpath.normpath(entry)
                        for entry in (written or "").split(":")
                        if entry.startswith("/") and "$" not in entry
                    ]
                    foreign = [copy for copy in copies if copy.foreign is not None and not copy.uv_binaries]
                    if name in _CONFIG_VARIABLES:
                        # pip reads a config file from under these: a copied folder there may bring one.
                        if written is None or len(folders) != len((written or "").split(":")):
                            run_error = (
                                f"line {number}: {keyword} {name} moves where pip reads its config, to a folder "
                                "wheelgap can't tell"
                            )
                        reader.config_dirs.update(_config_dirs(name, folders))
                        if config := next((c for c in foreign if _within(c.dest, reader.config_dirs)), None):
                            run_error = (
                                f"line {number}: {keyword} {name} makes pip read its config from a folder the COPY "
                                f"--from={config.foreign} on line {config.line} brought, which may hold a pip.conf"
                            )
                    else:
                        # For a COPY --from after this ENV. An entry wheelgap can't expand (`$BASE/deps` with BASE an
                        # ARG with no value, which BuildKit expands to "") may be any folder: "/" covers them all.
                        unknown = any(
                            "$" in entry and entry not in (f"${name}", f"${{{name}}}")  # not its own earlier value
                            for entry in (written or "").split(":")
                        )
                        python_dirs[name] = (number, ["/"] if unknown else folders)
                    if name not in _CONFIG_VARIABLES and (
                        hit := next(
                            ((c, f) for f in folders for c in foreign if _within(c.dest, {f}) or _within(f, {c.dest})),
                            None,
                        )
                    ):
                        copy, folder = hit
                        what = (
                            f"{keyword} {name} names {folder}, which the COPY --from={copy.foreign} on line "
                            f"{copy.line} brought"
                        )
                        report.copied.append((number, what))
                        report.unseen.append((number, f"uses files copied from another stage or image ({what})"))
                if _installer_setting(name):
                    # The value is left out: an index URL may hold credentials.
                    run_error = f"line {number}: {keyword} {name} may change what pip or uv installs"
                elif name in _UV_VALUES:
                    # `ENV UV_LINK_MODE=$UV_LINK_MODE` passes an ARG on: check the value it expands to. After an ENV
                    # of the same name, an ARG's own value may be the one a RUN sees, so it is checked too.
                    seen = own_value
                    if (
                        seen is None
                        and (written := _written_value(args, name, keyword)) is not None
                        and (res := _expand_word(written, before)) is not None
                        and not res[1]
                    ):
                        seen = res[0]
                    # A value made from an ARG with no value is also checked under each reading of `assumed`, but
                    # only to refuse it: the base image may set that name (BuildKit then expands the image's value),
                    # so a reading never counts as known and never replaces a refused value.
                    readings = [seen] if seen is not None else [world.get(name) for world in assumed]
                    problems = (_uv_value_problem(name, reading) for reading in readings)
                    if (problem := next((p for p in problems if p is not None), None)) is not None:
                        uv_value_errors[name] = f"line {number}: {keyword} {problem}"
                    elif seen is None and not any(name in world for world in assumed):
                        # A name nothing in the stage declares or unreadable quoting may expand to "" or a value uv
                        # refuses. Keep an earlier explicit refusal on the same setting.
                        uv_value_errors.setdefault(
                            name,
                            f"line {number}: {keyword} {name} is set to a value wheelgap can't read, "
                            "which uv may refuse",
                        )
                    elif seen is not None and name not in reader.ambiguous:
                        uv_value_errors.pop(name, None)  # a later value uv takes replaces the refused one
                    # An unknown value keeps an earlier refusal: it may be that value passed on.
                    if name == "UV_SYSTEM_PYTHON":
                        uv_system = name not in reader.ambiguous and (seen or "").lower() in _UV_TRUE
        elif keyword == "RUN":
            if windows and not _PLAIN_ARGS_RE.fullmatch(_args_after_flags(args, "\\").strip()):
                raise DockerfileError(
                    f"line {number}: on a Windows image this RUN runs in cmd /S /C, whose quoting, variables and "
                    f"operators --dockerfile-inputs doesn't read: only one plain command per RUN is ({_PLAIN})"
                )
            if bash and bash_env is not None:
                raise DockerfileError(
                    f"line {number}: bash runs the file ENV BASH_ENV on line {bash_env} names before this RUN, and "
                    "--dockerfile-inputs can't see into it"
                )
            body = "\n".join(bodies.get(number, []))
            reader.uv_names = set(uv_settings)
            for install in reader.read(
                number, instruction, args, env, workdir, workdir_error, uv_system, arg_values, bash, body
            ):
                read_install(install)
    # A command that runs the project's own code may run pip: a warning in its place. One before an install may also
    # change what that install fetches, which the warning says; it doesn't stop the answer, as #657 decided (stopping
    # at every `npm ci && npm run build` would refuse most full-stack Dockerfiles), but the answer isn't complete.
    for index in reversed(range(len(report.scripts))):
        line, _, shown_command, warnings_at, unseen_at = report.scripts[index]
        later = next((install_line for install_line, before in installs_read if before > index), None)
        if later is None:
            what = f"`{shown_command}`, which runs scripts wheelgap can't see into"
            report.unseen.insert(unseen_at, (line, f"runs {what}"))
        else:
            where = "on the same line" if later == line else f"on line {later}"
            what = (
                f"`{shown_command}`, which runs the project's own code before the install {where}, and may change "
                "what it installs"
            )
        report.warnings.insert(warnings_at, (line, what))
    # A system package installed after the last install can't be one pip keeps instead of fetching.
    del report.system_python[reader.system_before :]
    if not found and not report.named:
        unseen = ""
        if report.warnings:
            where = ", ".join(str(line) for line, _ in report.warnings)
            unseen = f" (it has commands wheelgap can't see into, which may install some: line {where})"
        elif report.copied:
            where = ", ".join(str(line) for line, _ in report.copied)
            unseen = f" (it copies files from another stage or image, which may hold some: line {where})"
        stages = "" if len(chain) == 1 else f", like the {len(chain) - 1} it builds on,"
        raise DockerfileError(
            f"the final stage (line {final_line}){stages} has no `RUN pip install` that --dockerfile-inputs can read"
            + unseen
        )
    if constraints is not None:
        constraints.update(used_constraints)
    if line_files is not None:
        line_files.update(used_line_files)
    return [(number, host) for host, number in found.items()]
