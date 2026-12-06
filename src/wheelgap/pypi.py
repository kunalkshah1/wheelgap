"""Fill in distribution filenames from the PyPI JSON API."""

from __future__ import annotations

import ast
import base64
import contextlib
import gzip
import hashlib
import http.client
import io
import json
import math
import os
import posixpath
import re
import socket
import ssl
import string
import tarfile
import threading
import time
import tokenize
import tomllib
import unicodedata
import urllib.error
import urllib.request
import warnings
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import as_completed
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import IO
from urllib.parse import quote, unquote, urlparse, urlsplit, urlunsplit

from packaging import tags
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version

from . import __version__, cache
from ._download_pool import DownloadPool
from .cutoff import UploadTimeError, before_cutoff, describe
from .sources import Package, SourceError, uv_ignores_python_rejection

DEFAULT_INDEX = "https://pypi.org/pypi"
_clock = time.monotonic  # deadlines are _clock() values; tests replace it


def index_url() -> str:
    # An empty value (a CI variable that isn't set) means the default, not a relative URL.
    return (os.environ.get("WHEELGAP_INDEX_URL") or DEFAULT_INDEX).rstrip("/")


def check_index_url(*, simple_index_hint: str = "To use a simple index, pass --index-url instead.") -> None:
    """Fail early, with a hint, for an index URL that can't work (pip's simple-index form)."""
    base = index_url()
    if base.endswith("/simple"):
        host = urlsplit(base).hostname or "the index"
        raise SourceError(
            f"WHEELGAP_INDEX_URL points at a simple index ({host}); wheelgap needs the JSON API, "
            f"e.g. https://pypi.org/pypi. {simple_index_hint}"
        )


def _retry_after(e: urllib.error.HTTPError) -> float | None:
    try:
        value = float(e.headers.get("Retry-After", "")) if e.headers else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) and value >= 0 else None


class RedirectRefused(urllib.error.URLError):
    """An https:// request was redirected to a URL that isn't https://."""


class _HTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse to follow redirects that downgrade https:// to plain http:// (or another scheme)."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urlparse(req.full_url).scheme == "https" and urlparse(newurl).scheme != "https":
            fp.close()
            raise RedirectRefused(f"refused redirect from {req.full_url} to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# Each connection registers its socket here while a deadline watches the request (see _deadline_watch).
_watched: ContextVar[tuple[float, list[socket.socket]] | None] = ContextVar("wheelgap_watched", default=None)


def _shut(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)  # the plain socket's: SSLSocket.shutdown drops its state


def _register(sock: socket.socket) -> None:
    """Put a new socket under the current deadline watch, if any; shut it at once if the deadline has passed (a
    connection a redirect opens late)."""
    if (watch := _watched.get()) is not None:
        deadline, socks = watch
        socks.append(sock)
        if _clock() >= deadline:
            _shut(sock)


class _WatchedSSLSocket(ssl.SSLSocket):
    """Registered before its TLS handshake: wrapping detaches the plain socket registered at connect."""

    def do_handshake(self, block: bool = False) -> None:
        _register(self)
        super().do_handshake(block)


def _watching(cls):
    """A connection class whose sockets _deadline_watch can shut down: from the moment they exist, so before a
    proxy's CONNECT answer and the TLS handshake. Name resolution comes before there is a socket, so it's bound only
    by the resolver's own timeouts."""

    class Watched(cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            create = self._create_connection

            def create_watched(*args, **kwargs):
                sock = create(*args, **kwargs)
                _register(sock)
                return sock

            self._create_connection = create_watched
            context = getattr(self, "_context", None)
            if isinstance(context, ssl.SSLContext):  # a context of this connection's own (http.client makes one)
                context.sslsocket_class = _WatchedSSLSocket

    return Watched


_WATCHED = {cls: _watching(cls) for cls in (http.client.HTTPConnection, http.client.HTTPSConnection)}


class _WatchedConnections:
    """Opens connections that _deadline_watch can shut down."""

    def do_open(self, http_class, req, **http_conn_args):
        return super().do_open(_WATCHED.get(http_class, http_class), req, **http_conn_args)  # type: ignore[misc]


class _HTTPHandler(_WatchedConnections, urllib.request.HTTPHandler):
    pass


class _HTTPSHandler(_WatchedConnections, urllib.request.HTTPSHandler):
    pass


_OPENER = urllib.request.build_opener(_HTTPSRedirectHandler, _HTTPHandler, _HTTPSHandler)


@contextmanager
def _deadline_watch(deadline: float | None) -> Iterator[None]:
    """Shut the request's connection down once `deadline` (a _clock() value) passes, and raise DeadlineExceeded:
    a socket timeout can't stop a server that sends a byte now and then, inside one readline of the headers."""
    if deadline is None:
        yield
        return
    socks: list[socket.socket] = []
    token = _watched.set((deadline, socks))

    def shut_all() -> None:
        for sock in socks:
            _shut(sock)

    timer = threading.Timer(max(0.0, deadline - _clock()), shut_all)
    timer.daemon = True
    timer.start()
    try:
        yield
    except Exception:
        if _clock() >= deadline:
            raise DeadlineExceeded from None
        raise
    finally:
        timer.cancel()
        _watched.reset(token)


def _request(req: urllib.request.Request, timeout: float, attempts: int, read):
    """Send `req`, retrying only what can succeed later: 429, 5xx and dropped connections."""
    last: Exception | None = None
    for attempt in range(attempts):
        delay = 0.5 * 2**attempt
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                return read(resp)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise  # 404, 403, 410...: asking again won't help
            last = e
            delay = _retry_after(e) or delay
        except RedirectRefused:
            raise  # asking again gets the same redirect
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, ConnectionError) as e:
            last = e  # includes connection resets and truncated responses
        if attempt + 1 < attempts:
            time.sleep(min(delay, 10.0))
    raise last  # type: ignore[misc]


class ResponseTooLarge(ValueError):
    """A capped fetch_json response (after gzip decoding, if it was gzipped) was over the cap."""


def _read_capped(resp, max_bytes: int) -> bytes:
    encoding = (resp.headers.get("Content-Encoding") or "identity").strip().lower()
    if encoding not in ("identity", "gzip"):
        raise ValueError(f"unexpected Content-Encoding {encoding}")  # only gzip was offered
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=resp) as f:  # decoded as it's read, and no further than the cap
            body = f.read(max_bytes + 1)
    else:
        body = resp.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ResponseTooLarge(f"response over {max_bytes} bytes")
    return body


def fetch_json(
    url: str, timeout: float = 20.0, attempts: int = 4, max_bytes: int | None = None, deadline: float | None = None
) -> dict:
    """GET a JSON document (see _request for what is retried).

    With max_bytes, for documents that can be large: the server may send it gzipped (decoded as it's read), and a body
    over max_bytes raises ResponseTooLarge (not retried) after reading no more than max_bytes + 1 bytes of it.
    With `deadline` (a _clock() value), the request is cut off then (DeadlineExceeded): see _deadline_watch."""
    headers = {"User-Agent": f"wheelgap/{__version__}", "Accept": "application/json"}
    with _deadline_watch(deadline):
        if max_bytes is None:
            return _request(urllib.request.Request(url, headers=headers), timeout, attempts, json.load)
        headers["Accept-Encoding"] = "gzip"
        req = urllib.request.Request(url, headers=headers)
        return _request(req, timeout, attempts, lambda resp: json.loads(_read_capped(resp, max_bytes)))


def fetch_text(
    url: str, max_bytes: int, timeout: float = 20.0, attempts: int = 4, deadline: float | None = None
) -> str:
    """GET a small text document, such as a wheel's PEP 658 metadata file (see _request for what is retried). With
    `deadline` (a _clock() value), the request is cut off then (DeadlineExceeded): see _deadline_watch."""
    headers = {"User-Agent": f"wheelgap/{__version__}", "Accept-Encoding": "gzip"}
    req = urllib.request.Request(url, headers=headers)
    with _deadline_watch(deadline):
        return _request(req, timeout, attempts, lambda resp: _read_capped(resp, max_bytes).decode("utf-8", "replace"))


# A project's JSON API page lists every file of every release: grpcio's is about 10 MB, numpy's about 4 MB.
RELEASES_MAX_BYTES = 32 * 1024 * 1024


def fetch_releases(key: str, timeout: float = 10.0, deadline: float | None = None) -> dict:
    """--suggest: the `releases` mapping (version -> file list) of the project page `{index}/{key}/json`, where `key`
    is the canonical name. Tried once, and capped at RELEASES_MAX_BYTES; ValueError when the answer has no release
    list (a mirror may leave it out)."""
    data = fetch_json(
        f"{index_url()}/{quote(key)}/json",
        timeout=timeout,
        attempts=1,
        max_bytes=RELEASES_MAX_BYTES,
        deadline=deadline,
    )
    releases = data.get("releases") if isinstance(data, dict) else None
    if not isinstance(releases, dict):
        raise ValueError("no release list")
    return releases


# --fix: the list of wheels wheelgap publishes for releases PyPI has no wheel for (see gapwheels.py).
GAP_WHEELS_URL = "https://wheelgap.github.io/wheels/data/gap-wheels.json"
GAP_WHEELS_MAX_BYTES = 4 * 1024 * 1024


def fetch_gap_wheels(timeout: float = 10.0) -> dict:
    """--fix: the whole gap wheel list, in one request that names no package. Tried twice, and capped at
    GAP_WHEELS_MAX_BYTES; the caller checks every entry (gapwheels.parse)."""
    return fetch_json(GAP_WHEELS_URL, timeout=timeout, attempts=2, max_bytes=GAP_WHEELS_MAX_BYTES)


def _plain(url: str) -> bool:
    """Printable ASCII with no spaces: nothing a terminal would act on, nothing that splits the line."""
    return url.isascii() and url.isprintable() and " " not in url


# project_urls labels, normalised as PyPI does for its well-known labels (PEP 753, _normalise_label), in order of
# preference: "Issue-Tracker", "issue_tracker" and "Issue Tracker" are all "issuetracker". Only whole labels match:
# "Known issues" ("knownissues") is usually a docs page listing problems, not a place to ask for a wheel.
_ISSUE_KEYS = (
    "issues",
    "issuetracker",
    "bugtracker",
    "tracker",
    "bugs",
    "bugreports",
    "issuereports",
    "issue",
    "bug",
    "githubissues",
    "gitlabissues",
)
_REPO_KEYS = ("source", "sourcecode", "code", "repository", "homepage", "home")
_GITHUB_RESERVED_PATHS = frozenset(
    {
        "about",
        "apps",
        "collections",
        "explore",
        "features",
        "login",
        "marketplace",
        "notifications",
        "orgs",
        "pricing",
        "search",
        "settings",
        "site",
        "sponsors",
        "topics",
        "users",
        "enterprise",
        "security",
        "trending",
        "readme",
        "contact",
        "join",
        "signup",
    }
)
_LABEL_DROP = str.maketrans("", "", string.punctuation + string.whitespace)


def _normalise_label(label: str) -> str:
    """PEP 753's label normalisation: lowercase, with punctuation and whitespace removed."""
    return label.translate(_LABEL_DROP).lower()


# Top-level GitLab routes that are site pages, not a group or user (gitlab.com/explore/projects is not a project).
_GITLAB_RESERVED_PATHS = frozenset(
    {
        "-",
        ".well-known",
        "admin",
        "api",
        "assets",
        "dashboard",
        "explore",
        "files",
        "groups",
        "help",
        "import",
        "jwt",
        "login",
        "oauth",
        "profile",
        "projects",
        "public",
        "s",
        "search",
        "sitemap",
        "snippets",
        "uploads",
        "users",
        "v2",
    }
)

# Top-level Codeberg (Forgejo) routes that are site pages, not a user or organization.
_CODEBERG_RESERVED_PATHS = frozenset(
    {
        "-",
        "admin",
        "api",
        "assets",
        "attachments",
        "avatars",
        "explore",
        "issues",
        "milestones",
        "notifications",
        "org",
        "pulls",
        "repo",
        "user",
    }
)


def extract_issues_url(project_urls: dict[str, str] | None, homepage: str | None = None) -> str | None:
    """Extract an HTTPS issue tracker URL from PyPI metadata.

    Reads `project_urls` with labels normalised as PEP 753 does (so `Issue-Tracker` and `bug_tracker` count),
    preferring issue tracker keys (Issues, Bug Tracker, Tracker).
    Falls back to a GitHub, GitLab, or Codeberg Source/Homepage URL with its issue path added.
    Refuses any URL that is not an https:// URL, and any with a character that isn't printable ASCII: the URL comes
    from the package's own metadata and is printed to a terminal, where an escape sequence could rewrite the output.
    """
    # Every URL under each normalised label, in metadata order: two labels can normalise alike ("Issues" and
    # "issues"), and the first valid one wins, not just the first one.
    by_label: dict[str, list[str]] = {}
    if project_urls and isinstance(project_urls, dict):
        for k, v in project_urls.items():
            if isinstance(k, str) and isinstance(v, str):
                by_label.setdefault(_normalise_label(k), []).append(v)
        for target_key in _ISSUE_KEYS:
            for url in by_label.get(target_key, []):
                candidate = url.strip()
                if not candidate:
                    continue
                try:
                    parsed = urlsplit(candidate)
                except ValueError:  # "https://[github.com/x": urlsplit refuses a bracketed host; try the next URL
                    continue
                # No userinfo: https://github.com@evil.example/ reads as GitHub but opens evil.example.
                if parsed.scheme == "https" and parsed.netloc and "@" not in parsed.netloc and _plain(candidate):
                    return candidate

    repo_candidates: list[str] = []
    for rk in _REPO_KEYS:
        repo_candidates.extend(by_label.get(rk, []))
    if homepage and isinstance(homepage, str):
        repo_candidates.append(homepage)

    for cand in repo_candidates:
        if not cand:
            continue
        candidate = cand.strip()
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            continue
        host = parsed.netloc.lower()
        if parsed.scheme != "https" or not parsed.netloc or "@" in parsed.netloc or not _plain(candidate):
            continue

        # A browser decodes %2e and treats a backslash as a slash, so either could turn the link into a site page.
        if "%" in parsed.path or "\\" in parsed.path:
            continue
        segments = [s for s in parsed.path.strip("/").split("/") if s]
        if any(s in (".", "..") for s in segments):
            continue

        if host in ("github.com", "www.github.com"):
            if len(segments) >= 2:
                owner, repo = segments[0], segments[1].removesuffix(".git")
                if owner.lower() in _GITHUB_RESERVED_PATHS:
                    continue
                return f"https://github.com/{owner}/{repo}/issues"
        elif host == "codeberg.org":
            if len(segments) == 2:
                owner, repo = segments[0], segments[1].removesuffix(".git")
                if owner.lower() in _CODEBERG_RESERVED_PATHS or not repo:
                    continue
                return f"https://codeberg.org/{owner}/{repo}/issues"
        elif host == "gitlab.com":
            # A project path can be nested (group/subgroup/project), so only `/-/` marks where it ends.
            # Without one, only owner/repo is taken as a project.
            project = segments[: segments.index("-")] if "-" in segments else segments
            if "-" not in segments and len(project) != 2:
                continue
            if len(project) < 2 or project[0].lower() in _GITLAB_RESERVED_PATHS:
                continue
            project[-1] = project[-1].removesuffix(".git")
            if not project[-1]:
                continue
            return f"https://gitlab.com/{'/'.join(project)}/-/issues"

    return None


# --explain --build-info reads sdists (see build.py). Past any of these caps an sdist gives no answer.
SDIST_MAX_BYTES = 64 * 1024 * 1024  # downloaded (numpy's sdist is 19 MiB)
SDIST_MAX_UNPACKED = 512 * 1024 * 1024  # of tar unpacked from them
SDIST_MAX_HEADER = 64 * 1024  # one pax or GNU long-name header, which tarfile reads whole into memory
SDIST_MAX_HEADERS = 4 * 1024 * 1024  # all of them in one sdist (global pax headers pile up)
PYPROJECT_MAX_BYTES = 1024 * 1024
SETUP_PY_MAX_BYTES = 1024 * 1024
# Compiled-language source/header suffixes and build manifests whose presence anywhere in an sdist rules out
# claiming "no compiled-language files in the sdist" (extensions checked case-insensitively on the basename).
_COMPILED_SUFFIXES = frozenset(
    {
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".h",
        ".hh",
        ".hpp",
        ".hxx",
        ".pyx",
        ".pxd",
        ".pxi",
        ".rs",
        ".f",
        ".f90",
        ".go",
        ".cu",
        ".m",
        ".mm",
        ".s",
        ".asm",
        ".i",
        ".swg",
        ".c++",
        ".f77",
        ".f95",
        ".f03",
        ".f08",
        ".for",
        ".ftn",
        ".pyf",
        ".cuh",
        ".sip",
        ".src",
        ".zig",
        ".nim",
        ".d",
        # Prebuilt binaries: something compiled them, and the build may use them.
        ".so",
        ".pyd",
        ".dll",
        ".dylib",
        ".a",
        ".lib",
        ".o",
        ".obj",
    }
)
# A source template (`.c.in`) is compiled once filled in; a bundled archive may hold anything.
_TEMPLATE_SUFFIXES = frozenset({".in", ".tp", ".tmpl", ".template"})
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar", ".zip", ".whl", ".egg")
# setup.cfg settings that run commands or build extensions (setuptools reads cmdclass and setup_requires there).
# (`attr:` may import the package, and `command_packages` adds commands.)
_SETUP_CFG_BUILD = re.compile(r"cmdclass|setup_requires|ext_modules|libraries|attr:|command_packages", re.IGNORECASE)
_VERSIONED_SO = re.compile(r"\.so(\.\d+)+$")  # libfoo.so.1
_AST_LOCK = threading.Lock()  # warnings.catch_warnings isn't thread-safe, and lookups run in threads
_BUILD_MANIFESTS = frozenset({"cargo.toml", "cmakelists.txt", "meson.build", "binding.gyp"})
_SETUP_COMPILED = re.compile(
    r"ext_modules|ext-modules|\bExtension\b|add_extension|cffi_modules|rust_extensions|mypycify|cythonize|build_ext"
)
# A setup.py that imports anything but these, or runs code it builds or finds, may compile in a module wheelgap
# doesn't read (`from setup_impl import run`), so the sdist pass is unsure of it.
_SETUP_IMPORTS = frozenset(
    {"__future__", "setuptools", "distutils", "os", "sys", "io", "re", "codecs", "pathlib", "glob", "json", "warnings"}
)
_SETUP_DYNAMIC = re.compile(
    r"\bexec\w*|\beval\b|__import__|\brunpy\b|\bimportlib\b|\bsubprocess\b|\bsystem\b|popen|spawn|ccompiler"
    r"|new_compiler|run_setup|build_clib|cmdclass|setup_requires"
)
# Build hooks Hatch and PDM run from the sdist's root, and hatch.toml's build hooks, which may compile.
_ROOT_HOOKS = frozenset({"hatch_build.py", "pdm_build.py", "hatch.toml"})
_sdist_pure: ContextVar[list[bool | None] | None] = ContextVar("_sdist_pure", default=None)
_HEADER_TYPES = (tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK, tarfile.XHDTYPE, tarfile.XGLTYPE, b"X")
_MEMBER_TYPES = (
    *(tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE, tarfile.DIRTYPE),
    *(tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE),
)


class SdistRefused(Exception):
    """No answer from this sdist: past a cap, unreadable, or pip could read another pyproject.toml from it than
    wheelgap would (or would refuse to unpack it). `verified`: the download matched its sha256, or declared itself
    too big, so the answer won't change and may be cached."""

    def __init__(self, reason: str, verified: bool = False):
        super().__init__(reason)
        self.reason, self.verified = reason, verified


class SdistHashMismatch(Exception):
    """The download isn't the file whose sha256 the lock or the index gave."""


class DeadlineExceeded(Exception):
    """The time allowed for reading sdists ran out."""


class _Limited:
    """A read-only stream over `inner`, read one network read at a time (read1, when it has one) so that the
    deadline is checked between any two. Raises SdistRefused past `cap` bytes; `digest` sees every byte."""

    def __init__(self, inner, cap: int, deadline: float | None = None, digest=None):
        self._read = getattr(inner, "read1", inner.read)
        self._left, self._deadline, self._digest = cap, deadline, digest

    def read(self, n: int = -1) -> bytes:
        """`n` bytes, fewer only at the end of the stream (gzip reads its 2-byte magic number in one call)."""
        want = self._left + 1 if n < 0 else min(n, self._left + 1)
        chunks: list[bytes] = []
        got = 0
        while got < want:
            if self._deadline is not None and _clock() > self._deadline:
                raise DeadlineExceeded
            chunk = self._read(want - got)
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
            if n < 0:
                break
        data = b"".join(chunks)
        if len(data) > self._left:
            raise SdistRefused("too big")
        self._left -= len(data)
        if self._digest is not None:
            self._digest.update(data)
        return data


class _TarInfo(tarfile.TarInfo):
    """Refuses what tarfile would otherwise hold in memory whatever its size: pax and GNU long-name headers past
    SDIST_MAX_HEADER each or SDIST_MAX_HEADERS in all, and the map of a sparse file (sdists have none)."""

    def _proc_member(self, tar):
        if self.type in _HEADER_TYPES:
            tar.wheelgap_header_bytes = getattr(tar, "wheelgap_header_bytes", 0) + self.size
            if self.size > SDIST_MAX_HEADER or tar.wheelgap_header_bytes > SDIST_MAX_HEADERS:
                raise SdistRefused("header too big")
        if self.type == tarfile.GNUTYPE_SPARSE:
            raise SdistRefused("sparse file")
        return super()._proc_member(tar)  # type: ignore[misc]

    def _proc_gnusparse_00(self, *args):  # pax sparse formats
        raise SdistRefused("sparse file")

    _proc_gnusparse_01 = _proc_gnusparse_10 = _proc_gnusparse_00


def _escapes(member: tarfile.TarInfo, parts: list[str], top: str) -> bool:
    """Whether a link points outside the unpacked sdist, which pip refuses (tarfile's data filter)."""
    if member.issym():
        if member.linkname.startswith("/"):
            return True
        target = posixpath.normpath(posixpath.join(posixpath.dirname("/".join(parts)) or ".", member.linkname))
    else:  # a hard link names an archive member; pip strips the top folder from it as from names
        lead, _, rest = member.linkname.lstrip("/").partition("/")
        if lead != top:  # (one to the top folder itself names no earlier file: see _root_pyproject)
            return True
        target = posixpath.normpath(rest)
    return target == ".." or target.startswith("../")


def _windows_alias(part: str) -> bool:
    """A name Windows may read as another: a trailing dot or space is dropped, and `:` opens a stream. That covers
    `..` too, whose target pip may not even unpack into. (`~`, of short 8.3 names, is checked in _root_pyproject.)"""
    return part.endswith((".", " ")) or ":" in part


SDIST_MAX_NAMES = 16 * 1024 * 1024  # characters of retained names, including implied folders
SDIST_MAX_NAME_COUNT = 100_000  # names kept in each of paths, files and links: bounds their overhead for short names


def _fold_name(part: str) -> str:
    """A name as the clash check compares it: case-folded, in NFD, without format characters (HFS+ ignores some)."""
    if part.isascii():
        return part.lower()
    return "".join(c for c in unicodedata.normalize("NFD", part.casefold()) if unicodedata.category(c) != "Cf")


def _root_pyproject(stream: _Limited) -> bytes | None:
    """The pyproject.toml pip finds at the root of the unpacked sdist, read from an uncompressed tar stream, or None.

    pip's untar_file (pip 26.3) strips the one folder every member shares, and the last member for a path wins.
    Wherever pip could end up with another file than this one, or would fail, this raises SdistRefused:
    - more than one top folder, a file in place of the top folder, or a member under pyproject.toml/;
    - a name with a backslash, or one Windows reads as another, `..` included (see _windows_alias);
    - a short (8.3) name that could be pyproject.toml's (`PYPROJ~1.TOM`), or a `~` anywhere in an sdist with links;
    - a non-ASCII name right in the top folder: HFS+ ignores some code points (U+200C to U+200F and others), so
      `pyproject.toml` with one of them added is pyproject.toml there;
    - a link out of the sdist, a hard link to anything but an earlier file named exactly so, a member written
      through a link, a device, or a member type pip doesn't know;
    - links together with non-ASCII names: macOS folds case and Unicode forms in ways a comparison here can't follow
      (ASCII lower-casing is exact, and no non-ASCII name folds to pyproject.toml);
    - a path that is both a file and a folder (explicitly or by a deeper member), its names compared as macOS
      would (see _fold_name), or a file named `.`: pip fails to unpack those;
    - more than SDIST_MAX_NAME_COUNT names in any of the sets kept, or SDIST_MAX_NAMES characters of them;
    - a pyproject.toml that isn't one plain file named exactly `<top>/pyproject.toml`, with one content.
    The whole tar is read, but only that file is kept, and the names of earlier files (for hard links).
    """
    top: str | None = None
    links: set[str] = set()  # lower-cased paths of links seen so far
    files: set[str] = set()  # names of the files so far, as written, for hard links (tarfile looks them up)
    paths: dict[str, bool] = {}  # folded paths (see _fold_name), including implied folders; True for a folder
    kept = 0
    has_link = non_ascii = tilde = False
    found: bytes | None = None
    compiled = setup_uncertain = False
    setup_data: bytes | None = None
    with tarfile.open(fileobj=stream, mode="r|", tarinfo=_TarInfo, encoding="utf-8") as tar:  # type: ignore[call-overload]
        while (member := tar.next()) is not None:
            tar.members.clear()  # stream mode keeps every header otherwise
            if member.type not in _MEMBER_TYPES:
                raise SdistRefused("a member type pip doesn't know")
            if "\\" in member.name or "\\" in member.linkname:  # a separator on Windows only
                raise SdistRefused("backslash in a name")
            non_ascii = non_ascii or not (member.name + member.linkname).isascii()
            tilde = tilde or "~" in member.name + member.linkname
            name = member.name.lstrip("/")
            lead, _, rest = name.partition("/")
            if not lead or top not in (None, lead):
                raise SdistRefused("not one top folder")
            top = lead
            parts = [p for p in rest.split("/") if p not in ("", ".")]
            if any(_windows_alias(p) for p in (lead, *parts)):
                raise SdistRefused("a name Windows reads as another")
            if len(parts) == 1 and "~" in parts[0] and parts[0].lower().endswith(".tom"):
                raise SdistRefused("a short name Windows may read as pyproject.toml")
            if len(parts) == 1 and "~" in parts[0] and parts[0].lower().endswith(".py"):
                setup_uncertain = True
            if len(parts) == 1 and not parts[0].isascii():
                raise SdistRefused("a non-ASCII name next to pyproject.toml")
            if not parts and not member.isdir():
                raise SdistRefused("a file in place of the top folder")
            if parts and not member.isdir() and rest.rstrip("/").rsplit("/", 1)[-1] == ".":
                raise SdistRefused("a file named `.`")  # pip opens the folder itself for writing
            lowered = [p.lower() for p in parts]
            if "pyproject.toml" in lowered[:-1]:
                raise SdistRefused("a member under pyproject.toml")
            path = "/".join(lowered)
            if any("/".join(lowered[:i]) in links for i in range(1, len(parts) + 1)):
                raise SdistRefused("a member written through a link")
            # macOS folds case and Unicode forms and ignores some format characters, so the clash check uses a
            # coarser key than `lowered`: on Linux that refuses a few sdists pip could unpack, never the reverse.
            folded = [_fold_name(p) for p in parts]
            for i in range(1, len(parts) + 1):
                parent = "/".join(folded[:i])
                folder = i < len(parts) or member.isdir()
                if parent in paths and paths[parent] != folder:
                    raise SdistRefused("a path is both a file and a folder")
                if parent not in paths:
                    paths[parent] = folder
                    kept += len(parent)
                    if kept > SDIST_MAX_NAMES or max(len(paths), len(files), len(links)) > SDIST_MAX_NAME_COUNT:
                        raise SdistRefused("too many members")
            if member.issym() or member.islnk():
                if _escapes(member, parts, lead):
                    raise SdistRefused("a link out of the sdist")
                if member.islnk() and member.linkname.lstrip("/") not in files:
                    raise SdistRefused("a hard link to no earlier file of that name")
                has_link = True
                if path not in links:
                    kept += len(path)
                links.add(path)
            elif member.isdev():
                raise SdistRefused("a device")
            elif member.isreg() and name not in files:
                kept += len(name)
                files.add(name)
            if kept > SDIST_MAX_NAMES or max(len(paths), len(files), len(links)) > SDIST_MAX_NAME_COUNT:
                raise SdistRefused("too many members")
            if has_link and (non_ascii or tilde):
                raise SdistRefused("links with non-ASCII names or a `~`")
            if not member.isdir() and parts:
                leaf = lowered[-1]
                stem, suffix = posixpath.splitext(leaf)
                if suffix in _TEMPLATE_SUFFIXES:
                    suffix = posixpath.splitext(stem)[1]
                if leaf in _BUILD_MANIFESTS or suffix in _COMPILED_SUFFIXES or _VERSIONED_SO.search(leaf):
                    compiled = True
                if (len(parts) == 1 and leaf in _ROOT_HOOKS) or leaf.endswith(_ARCHIVE_SUFFIXES):
                    setup_uncertain = True
                if path == "setup.cfg":
                    if (
                        member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        or rest != "setup.cfg"
                        or member.size > SETUP_PY_MAX_BYTES
                    ):
                        setup_uncertain = True
                    else:
                        f = tar.extractfile(member)
                        if _SETUP_CFG_BUILD.search((f.read() if f else b"").decode("utf-8", "replace")):
                            setup_uncertain = True
                if path == "setup.py":
                    if (
                        member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        or rest != "setup.py"
                        or member.size > SETUP_PY_MAX_BYTES
                    ):
                        setup_uncertain = True
                    else:
                        f = tar.extractfile(member)
                        data = f.read() if f else b""
                        if setup_data is not None and data != setup_data:
                            setup_uncertain = True
                        else:
                            setup_data = data
            if path != "pyproject.toml":
                continue
            if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or rest != "pyproject.toml":
                raise SdistRefused("pyproject.toml isn't a plain file named so")
            if member.size > PYPROJECT_MAX_BYTES:
                raise SdistRefused("pyproject.toml too big")
            f = tar.extractfile(member)
            data = f.read() if f else b""
            if found is not None and data != found:
                raise SdistRefused("two different pyproject.toml")
            found = data
    if compiled:
        pure: bool | None = False
    elif top is None or setup_uncertain:
        pure = None
    elif setup_data is None:
        pure = True
    else:
        try:
            # setuptools reads setup.py with its coding line (tokenize.open): only UTF-8 is read here.
            encoding, _ = tokenize.detect_encoding(io.BytesIO(setup_data).readline)
            pure = _setup_py_pure(setup_data.decode("utf-8-sig")) if encoding in ("utf-8", "utf-8-sig") else None
        except (SyntaxError, UnicodeDecodeError):
            pure = None
    if (box := _sdist_pure.get()) is not None:
        box.append(pure)
    return found


def _setup_py_pure(text: str) -> bool | None:
    """False when setup.py builds an extension, None when it may do so somewhere wheelgap doesn't read (a module it
    imports, a command class, a process it starts), else True. The text is parsed, never run."""
    if _SETUP_COMPILED.search(text):
        return False
    if _SETUP_DYNAMIC.search(text):
        return None
    try:
        with _AST_LOCK, warnings.catch_warnings(action="ignore"):  # no SyntaxWarning for '\d' on stderr
            tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            return None  # a command class (a build_py subclass) may run anything
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                return None  # a module of its own
            names = [node.module or ""]
        else:
            continue
        if any(name.split(".")[0] not in _SETUP_IMPORTS for name in names):
            return None
    return True


def fetch_sdist_inspect(
    url: str, sha256: str | None = None, deadline: float | None = None, timeout: float = 10.0
) -> tuple[dict | None, bool | None, bool]:
    """(parsed pyproject.toml at the root of the .tar.gz sdist or None, whether a clean tar pass saw no compiled-
    language files or extension-building `setup.py` or None if uncertain, whether the download matched `sha256`).

    The whole sdist is streamed in memory, never to disk, and hashed to the end before any answer counts. Raises
    SdistRefused for no answer (see _root_pyproject, and the SDIST_MAX_* caps), SdistHashMismatch,
    DeadlineExceeded past `deadline`, or the network error. One attempt only, with no retries, and https only, with
    fetch_json's redirect rules. .zip sdists aren't read (ValueError).
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.path.endswith(".tar.gz"):
        raise ValueError("only https:// .tar.gz sdists are read")
    req = urllib.request.Request(url, headers={"User-Agent": f"wheelgap/{__version__}"})
    if deadline is not None:
        timeout = max(0.1, min(timeout, deadline - _clock()))

    def read(resp) -> tuple[tuple[bytes | None, bool | None], bool]:
        headers = getattr(resp, "headers", None)
        declared = headers.get("Content-Length", "") if headers is not None else ""
        if declared.isdigit() and int(declared) > SDIST_MAX_BYTES:
            # The server says so: no need to download it. Kept (cached) only for a download with a sha256 to check.
            raise SdistRefused("too big", verified=sha256 is not None)
        digest = hashlib.sha256()
        packed = _Limited(resp, SDIST_MAX_BYTES, deadline, digest)
        refused: SdistRefused | None = None
        inspected: tuple[bytes | None, bool | None] = (None, None)
        pure_box: list[bool | None] = []
        token = _sdist_pure.set(pure_box)
        try:
            with gzip.GzipFile(fileobj=packed, mode="rb") as unpacked:  # type: ignore[call-overload]
                raw = _root_pyproject(_Limited(unpacked, SDIST_MAX_UNPACKED, deadline))
                inspected = (raw, pure_box[0] if pure_box else None)
        except SdistRefused as e:
            refused = e
        except (tarfile.TarError, gzip.BadGzipFile, zlib.error) as e:
            refused = SdistRefused(f"not a .tar.gz ({type(e).__name__})")
        except (RecursionError, MemoryError) as e:  # headers nested too deep, or too much of them
            refused = SdistRefused(type(e).__name__)
        finally:
            _sdist_pure.reset(token)
        if sha256 is None:  # nothing to check the bytes against: an answer, but not one to keep
            if refused is not None:
                raise refused
            return inspected, False
        while packed.read(1 << 16):  # the rest of the file, for the hash (SdistRefused past the cap: unverified)
            pass
        if digest.hexdigest() != sha256.lower():
            raise SdistHashMismatch
        if refused is not None:
            refused.verified = True
            raise refused
        return inspected, True

    with _deadline_watch(deadline):
        (raw, pure), verified = _request(req, timeout, 1, read)
    if raw is None:
        return None, pure, verified
    try:  # as pip reads it: UTF-8 text with universal newlines
        return tomllib.loads(raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")), pure, verified
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SdistRefused(f"invalid pyproject.toml ({type(e).__name__})", verified) from None


def fetch_sdist_pyproject(
    url: str, sha256: str | None = None, deadline: float | None = None, timeout: float = 10.0
) -> tuple[dict | None, bool]:
    """(the parsed pyproject.toml at the root of the .tar.gz sdist at `url`, as pip reads it, or None if it has none;
    whether the download matched `sha256`, so the answer can be cached).

    See `fetch_sdist_inspect` for streaming caps, hash verification, and exceptions.
    """
    pyproject, _, verified = fetch_sdist_inspect(url, sha256, deadline, timeout)
    return pyproject, verified


SIMPLE_JSON = "application/vnd.pypi.simple.v1+json"
# HTML is accepted at a token q so an HTML-only index answers with HTML (and a clear error) instead of a 406.
SIMPLE_ACCEPT = f"{SIMPLE_JSON}, text/html;q=0.01"
LOOPBACK = ("localhost", "127.0.0.1", "::1")


class IndexFormatError(Exception):
    """The index answered, but not with the JSON simple API. Carries only the host, never the URL."""

    def __init__(self, host: str):
        super().__init__(f"{host} only serves the HTML simple API; wheelgap needs the JSON form (PEP 691)")


def split_credentials(url: str) -> tuple[str, str | None]:
    """('https://user:tok@host/simple') -> ('https://host/simple', 'Basic ...').

    The secret leaves the URL here, so nothing downstream can print it.
    """
    if not url.strip():
        raise SourceError("--index-url is empty (is a CI variable unset?)")
    try:
        parts = urlsplit(url)
        host, port, user, password = parts.hostname, parts.port, parts.username, parts.password
    except ValueError:
        raise SourceError("--index-url is not a valid URL") from None  # don't echo it back
    if parts.scheme not in ("http", "https") or not host:
        raise SourceError("--index-url must be an http(s) URL")
    if parts.scheme == "http" and host not in LOOPBACK:
        raise SourceError("--index-url must use https (plain http is only allowed for localhost)")
    netloc = f"[{host}]" if ":" in host else host
    if port:
        netloc += f":{port}"
    clean = urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
    auth = None
    if user is not None or password is not None:
        raw = f"{unquote(user or '')}:{unquote(password or '')}".encode()
        auth = "Basic " + base64.b64encode(raw).decode()
    return clean, auth


def fetch_simple(url: str, auth: str | None = None, timeout: float = 20.0, attempts: int = 4) -> dict:
    """GET a PEP 691 project page. `auth` is an Authorization header value (see split_credentials)."""
    req = urllib.request.Request(url, headers={"User-Agent": f"wheelgap/{__version__}", "Accept": SIMPLE_ACCEPT})
    if auth:
        # Sent on this request only: urllib doesn't copy unredirected headers onto a redirect,
        # so the token can't follow a redirect to another host.
        req.add_unredirected_header("Authorization", auth)
    host = urlsplit(url).hostname or "index"

    def read(resp):
        kind = resp.headers.get_content_type()
        if kind != "application/json" and not kind.endswith("+json"):
            raise IndexFormatError(host)  # text/html: PEP 503 only
        return json.load(resp)

    return _request(req, timeout, attempts, read)


def _is_yanked(entry: dict) -> bool:
    y = entry.get("yanked", False)  # PEP 592/691: true, or a reason string
    return y is True or isinstance(y, str)


def _parse_filename(filename: str):
    try:
        if filename.endswith(".whl"):
            name, version, *_ = parse_wheel_filename(filename)
        else:
            name, version = parse_sdist_filename(filename)
    except (InvalidWheelFilename, InvalidSdistFilename, InvalidVersion):
        return None  # skip files that don't parse
    return name, version


def _group_by_version(data: object, key: str) -> dict[Version, list[dict]]:
    if not isinstance(data, dict):
        raise ValueError("not an object")
    target = canonicalize_name(key)
    grouped: dict[Version, list[dict]] = {}
    for entry in _files(data.get("files")):
        parsed = _parse_filename(entry["filename"])
        if parsed and parsed[0] == target:
            grouped.setdefault(parsed[1], []).append(entry)
    return grouped


def fill_simple(
    pkg: Package, base: str, auth: str | None, python: str | None = None, pythons: tuple[str, ...] = ()
) -> Package:
    pkg.resolutions = {}  # a refresh must not retain answers from the previous response
    if pkg.exclude_newer is not None:
        pkg.error = "exclude-newer needs upload times, which wheelgap reads only from PyPI's JSON API, not --index-url"
        return pkg
    try:
        data = fetch_simple(f"{base}/{quote(pkg.key)}/", auth)
    except urllib.error.HTTPError as e:
        pkg.error = "not on index" if e.code == 404 else f"HTTP {e.code}"
        return pkg
    except IndexFormatError as e:
        pkg.error = str(e)
        return pkg
    except Exception as e:  # never put str(e) here: it can contain the URL
        pkg.error = f"lookup failed ({type(e).__name__})"
        return pkg
    return _resolve_pythons(pkg, pythons, lambda p, py: _fill_simple_data(p, data, py), python)


def _fill_simple_data(pkg: Package, data: dict, python: str | None) -> Package:
    try:
        grouped = _group_by_version(data, pkg.key)
        if pkg.version:  # pinned: that release's files; yanked ones are kept but marked (PEP 592)
            entries = grouped.get(Version(pkg.version))
            if not entries:
                pkg.error = f"version {pkg.version} not on index"
                return pkg
            live_entries = [e for e in entries if _supports_python(e, python, "requires-python")]
            rejected_entries = [e for e in entries if not _supports_python(e, python, "requires-python")]
            pkg.files = [e["filename"] for e in live_entries]
            pkg.yanked = frozenset(e["filename"] for e in live_entries if _is_yanked(e))
            pkg.python_rejected_yanked = frozenset(e["filename"] for e in rejected_entries if _is_yanked(e))
            pkg.requires_python_rejected = {
                e["filename"]: f"requires Python {e['requires-python']}" for e in rejected_entries
            }
            return pkg

        if pkg.uv_resolution:
            refusal = _uv_range_refusal(pkg, grouped, "requires-python", python)
            if refusal is not None:
                pkg.error = refusal
                return pkg

        # A range, or no pin: the newest matching release that isn't fully yanked. As in fill(), a range only
        # counts files whose Requires-Python admits `python`.
        ranged = pkg.uv_resolution or pkg.spec or pkg.hashes or pkg.prereleases is not None

        def usable(e: dict) -> bool:
            return not _is_yanked(e) and (not ranged or _supports_python(e, python, "requires-python"))

        live = {v: kept for v, es in grouped.items() if (kept := [e for e in es if usable(e)])}
        spec = SpecifierSet(pkg.spec or "")
        if pkg.hashes:
            # As on the JSON path, rank releases with a listed hash ahead of all others.
            # Filter the range first, so a matching hash outside the range doesn't exclude its releases.
            allowed = {
                v: es
                for v, es in live.items()
                if spec.contains(v, prereleases=True) and any(_sha256(e) in pkg.hashes for e in es)
            }
            live = allowed or live
        chosen = max(spec.filter(live, prereleases=pkg.prereleases), default=None)
        if chosen is None:
            final = " final" if pkg.prereleases is False else ""
            if pkg.spec:
                pkg.error = (
                    f"no{final} release matches {pkg.spec}"
                    + (f" for Python {python}" if python else "")
                    + _MERGED_REFUSAL * pkg.merged_ranges
                )
            elif pkg.prereleases is not None and grouped:
                pkg.error = f"no{final} release" + (f" for Python {python}" if python else "")
            else:
                pkg.error = "not on index"
            return pkg
        pkg.version, pkg.version_from_index = str(chosen), True
        filtered = _filter_hashes(pkg, live[chosen])
        if filtered is None:
            return pkg
        pkg.files = [e["filename"] for e in filtered]

        # The releases pip falls back to where the chosen one has no file for a target (#929): the others the range
        # allows, counting only files whose Requires-Python admits `python`, as pip does when it falls back. On a uv
        # line, by uv's Requires-Python rule (the upper bound ignored), and resolved per Python for a bare name too.
        def fallback(e: dict) -> bool:
            # A file the index gives no sha256 for isn't left out: pip checks it after the download (_filter_hashes).
            if _is_yanked(e) or (pkg.hashes and _sha256(e) not in (None, *pkg.hashes)):
                return False
            if not ranged:
                return True
            if pkg.uv_resolution:
                return _uv_takes_python(e, python, "requires-python")
            return _supports_python(e, python, "requires-python")

        others = {
            v: names
            for v, es in grouped.items()
            if v != chosen and (names := [e["filename"] for e in es if fallback(e)])
        }
        keep_pre = _fallback_prereleases(pkg.spec or "", pkg.prereleases, pkg.uv_resolution)
        pkg.older_files = [f for v in spec.filter(others, prereleases=keep_pre) for f in others[v]]
    except (ValueError, TypeError, KeyError, AttributeError):  # InvalidVersion is a ValueError
        pkg.error = "unexpected response from the index"
    return pkg


def _files(entries: object) -> list[dict]:
    if not isinstance(entries, list) or not all(
        isinstance(e, dict) and isinstance(e.get("filename"), str) for e in entries
    ):
        raise ValueError("unexpected file list")
    return entries


def _supports_python(entry: dict, python: str | None, key: str = "requires_python") -> bool:
    """Missing or invalid Requires-Python metadata imposes no restriction. PEP 691 spells the key requires-python."""
    requires = entry.get(key)
    if python is None or not isinstance(requires, str):
        return True
    try:
        # A real interpreter is on a later patch release than x.y.0 (pip compares sys.version_info[:3]),
        # so `>=3.8.1` must admit 3.8 and `!=3.9.0` must admit 3.9: compare against a late patch.
        return SpecifierSet(requires).contains(f"{python}.99")
    except InvalidSpecifier:
        return True


def _uv_takes_python(entry: dict, python: str | None, key: str = "requires_python") -> bool:
    """uv's Requires-Python rule for a file: pip's, except that only the lower bound counts."""
    if _supports_python(entry, python, key):
        return True
    requires = entry.get(key)
    return python is not None and isinstance(requires, str) and uv_ignores_python_rejection(requires, python)


def _requires_python_problem(requires: object) -> str | None:
    """Why uv's Requires-Python rule can't be applied to a file's metadata, or None. None (not declared) is fine."""
    if requires is None:
        return None
    if not isinstance(requires, str):
        return "invalid Requires-Python metadata"
    try:
        for clause in SpecifierSet(requires):
            bound = Version(clause.version.removesuffix(".*"))
            if clause.operator in {">", ">=", "==", "===", "~="} and (
                bound.is_prerelease or bound.is_postrelease or bound.local is not None or bound.epoch
            ):
                return "unsupported Requires-Python lower bound"
    except (InvalidSpecifier, InvalidVersion):
        return "invalid Requires-Python metadata"
    return None


def _no_file_for_python(entries: list[dict], python: str | None, no_binary: bool, only_binary: bool) -> bool:
    """Whether plainly no file of a release installs on CPython `python`, on any platform: every file is a wheel
    whose tags name other Pythons (or, under --no-binary, isn't an sdist). False when it can't be told."""
    if python is None:
        return False
    try:
        major, minor = (int(part) for part in python.removesuffix("t").split(".")[:2])
    except ValueError:
        return False
    interpreter = f"cp{major}{minor}"
    # Either build of CPython: the default ABI or the free-threaded one.
    abis = [interpreter + ("m" if (major, minor) < (3, 8) else ""), interpreter + "t"]
    supported = {
        (tag.interpreter, tag.abi)
        for tag in (
            *tags.cpython_tags((major, minor), abis, ["any"]),
            *tags.compatible_tags((major, minor), interpreter, ["any"]),
        )
    }
    for entry in entries:
        filename = entry["filename"]
        if filename.endswith(".whl"):
            try:
                wheel = parse_wheel_filename(filename)[3]
            except InvalidWheelFilename:
                return False
            if not no_binary and any((tag.interpreter, tag.abi) in supported for tag in wheel):
                return False
            continue
        try:
            parse_sdist_filename(filename)
        except (InvalidSdistFilename, InvalidVersion):
            return False  # not a file this can read: maybe installable
        if not only_binary:
            return False
    return True


def _uv_range_refusal(
    pkg: Package,
    releases: object,
    python_key: str,
    python: str | None = None,
) -> str | None:
    """Refuse uv ranges unless pip and uv agree on the selected release and files."""
    prefix = f"uv pip install: {pkg.name}{pkg.spec or ''}: "
    # Hash restrictions can change which release the installer selects.
    # Until uv's hash-constrained resolution is modeled, refuse the range
    # rather than checking a potentially different release.
    if pkg.hashes or pkg.other_hashes:
        return prefix + "hash-constrained uv range resolution is unsupported: hashes may change the selected release"

    if not isinstance(releases, dict):
        return prefix + "cannot check the range without a complete release list"

    constraint = SpecifierSet(pkg.spec or "")

    # An explicit pre-release constraint needs uv's separate pre-release
    # selection policy, which this PR does not implement.
    for clause in constraint:
        try:
            named = Version(clause.version.removesuffix(".*"))
        except InvalidVersion:
            return prefix + "unsupported version specifier"
        if named.is_prerelease:
            return prefix + "specifier explicitly names a pre-release"

    pip_candidates: dict[Version, list[dict]] = {}
    uv_candidates: dict[Version, list[dict]] = {}
    # Requires-Python metadata uv's rule can't be applied to, by release: it only matters for a release at or above
    # pip's pick, which uv could take instead.
    metadata_problems: dict[Version, str] = {}
    matching_prerelease = False

    for text, entries in releases.items():
        try:
            version = Version(str(text))
        except InvalidVersion:
            continue

        if not constraint.contains(version, prereleases=True):
            continue

        try:
            live = [entry for entry in _files(entries) if not _is_yanked(entry)]
        except ValueError:
            return prefix + "incomplete release metadata"

        if not live:
            continue

        # An unselected pre-release does not invalidate a stable selection.
        if version.is_prerelease:
            matching_prerelease = True
            continue

        pip_files: list[dict] = []
        uv_files: list[dict] = []

        for entry in live:
            requires = entry.get(python_key)
            if version not in metadata_problems and (problem := _requires_python_problem(requires)):
                metadata_problems[version] = problem

            pip_accepts = _supports_python(entry, python, python_key)
            uv_accepts = pip_accepts or _uv_takes_python(entry, python, python_key)

            if pip_accepts:
                pip_files.append(entry)
            if uv_accepts:
                uv_files.append(entry)

        if pip_files:
            pip_candidates.setdefault(version, []).extend(pip_files)
        if uv_files:
            uv_candidates.setdefault(version, []).extend(uv_files)

    pip_selected = max(
        constraint.filter(pip_candidates, prereleases=pkg.prereleases),
        default=None,
    )
    for version in sorted(metadata_problems):
        if pip_selected is None or version >= pip_selected:
            return prefix + f"{metadata_problems[version]} for {version}"

    # uv passes over a release with no file this Python can install (only wheels for other Pythons) and takes the
    # next one, so such a release above pip's pick doesn't make the picks differ. pip's own pick is left to the
    # file check.
    uv_choices = sorted(constraint.filter(uv_candidates, prereleases=pkg.prereleases), reverse=True)
    while (
        uv_choices
        and uv_choices[0] != pip_selected
        and _no_file_for_python(uv_candidates[uv_choices[0]], python, pkg.no_binary, pkg.only_binary)
    ):
        uv_choices.pop(0)
    uv_selected = uv_choices[0] if uv_choices else None

    if pip_selected != uv_selected:
        if uv_selected is not None:
            pip_answer = (
                f"pip would install {pip_selected}"
                if pip_selected is not None
                else "pip would find no matching release"
            )
            return (
                prefix
                + f"Requires-Python: uv may install {pkg.name} {uv_selected}, "
                + f"whose Requires-Python leaves out {python}; {pip_answer}"
            )
        return prefix + (f"uv would find no matching release; pip would install {pip_selected}")

    if uv_selected is None:
        if matching_prerelease:
            return prefix + "a pre-release may be selected; uv pre-release resolution is unsupported"
        return None

    # Missing metadata on a selected distribution prevents us from
    # establishing whether the index response is complete
    # Explicit None is permitted and represents no declared restriction.
    if any(python_key not in entry for entry in uv_candidates[uv_selected]):
        return prefix + f"missing Requires-Python metadata for selected release {uv_selected}"

    pip_names = {entry["filename"] for entry in pip_candidates[uv_selected]}
    uv_names = {entry["filename"] for entry in uv_candidates[uv_selected]}

    if pip_names != uv_names:
        return (
            prefix
            + f"Requires-Python: pip and uv select {uv_selected}, but "
            + f"uv admits additional files for Python {python}"
        )

    return None


def _newest_matching(
    data: dict,
    spec: str,
    python: str | None = None,
    exclude_newer: datetime | None = None,
    hashes: frozenset[str] = frozenset(),
    prereleases: bool | None = None,
) -> tuple[str, list[dict]] | None:
    """The newest matching release with non-yanked files supporting `python`, when supplied. With a requirement's
    `hashes`, the newest such release that has a file with a listed sha256, if any release has one. `prereleases` is
    the requirements file's release control (Package.prereleases), passed to the filter as pip passes it."""
    releases = data.get("releases")
    if not isinstance(releases, dict) and prereleases is not None:
        raise ValueError("no release list")  # the latest release may not be the one --pre or --only-final picks
    if not isinstance(releases, dict):
        # A mirror without the (deprecated) release list: fall back to the latest, if it matches.
        info, latest = data.get("info"), None
        if isinstance(info, dict):
            latest = info.get("version")
        live = [
            e
            for e in before_cutoff(_files(data.get("urls", [])), exclude_newer)
            if not e.get("yanked") and _supports_python(e, python)
        ]
        if isinstance(latest, str) and _in_spec(latest, spec) and live:
            return latest, live
        raise ValueError("no release list")  # reported as unknown, not as "can't install"
    constraint = SpecifierSet(spec)
    usable = {}
    for text, entries in releases.items():
        try:
            version = Version(text)
            files = _files(entries)
        except (InvalidVersion, ValueError):
            continue
        if not constraint.contains(version, prereleases=True):
            continue
        live = [e for e in before_cutoff(files, exclude_newer) if not e.get("yanked") and _supports_python(e, python)]
        if live:
            usable[version] = (text, live)
    if hashes and any(_sha256(e) in hashes for _, live in usable.values() for e in live):
        # pip filters the files of every release the range allows by --hash before it picks one, and ranks a file
        # with a listed hash first (filter_unallowed_hashes and _sort_key in pip/_internal/index/package_finder.py):
        # pip 26.3 installs demo 1.0 for `demo>=0.5 --hash=sha256:<1.0's wheel>` with demo 2.0 on the index.
        usable = {v: (t, live) for v, (t, live) in usable.items() if any(_sha256(e) in hashes for e in live)}
    chosen = max(constraint.filter(usable, prereleases=prereleases), default=None)
    return usable[chosen] if chosen is not None else None


def _other_matching_files(
    data: dict,
    spec: str,
    python: str | None,
    exclude_newer: datetime | None,
    prereleases: bool | None,
    chosen: str,
    uv: bool = False,
    hashes: frozenset[str] = frozenset(),
) -> list[str] | None:
    """The live files (not yanked, uploaded before the cutoff, Requires-Python admitting `python`) of every release
    other than `chosen` that `spec` allows, as pip filters them: where `chosen` has no file for a target, pip installs
    the newest of these that has one (#929). None without the release list, so nobody claims there's no fallback.
    With `uv`, as uv filters them: only the lower bound of Requires-Python counts, and pre-releases only when the
    requirement names one. For a hash-constrained range, only a file carrying a listed hash proves a fallback."""
    releases = data.get("releases")
    if not isinstance(releases, dict):
        return None
    constraint = SpecifierSet(spec)
    usable: dict[Version, list[str]] = {}
    for text, entries in releases.items():
        try:
            version = Version(text)
            files = _files(entries)
        except (InvalidVersion, ValueError):
            continue
        if text == chosen or not constraint.contains(version, prereleases=True):
            continue
        takes = _uv_takes_python if uv else _supports_python
        live = [
            e
            for e in before_cutoff(files, exclude_newer)
            if not e.get("yanked") and takes(e, python) and (not hashes or _sha256(e) in (None, *hashes))
        ]
        if live:
            usable[version] = [e["filename"] for e in live]
    keep_pre = _fallback_prereleases(spec, prereleases, uv)
    return [f for v in constraint.filter(usable, prereleases=keep_pre) for f in usable[v]]


def _fallback_prereleases(spec: str, prereleases: bool | None, uv: bool) -> bool:
    """Whether a range's fallback releases include pre-releases. pip decides on pre-releases among the candidates that
    fit the target, which the list can't know: keep them unless the requirement rules them out, since an extra one can
    only turn `missing` into `unknown`. uv's default policy (if-necessary-or-explicit) only takes a pre-release when no
    stable release matches or the requirement names one: without that, leave them out."""
    if uv and prereleases is None:
        for clause in SpecifierSet(spec):
            try:
                if Version(clause.version.removesuffix(".*")).is_prerelease:
                    return True
            except InvalidVersion:
                continue
        return False
    return prereleases is not False


def _in_spec(version: str, spec: str) -> bool:
    try:
        return SpecifierSet(spec).contains(version, prereleases=True)
    except (InvalidVersion, ValueError):
        return False


def _not_found(base: str, name: str, version: str | None) -> str:
    if version:
        try:  # is it the version that's missing, or the whole project?
            fetch_json(f"{base}/{name}/json")
            return f"version {version} not on index"
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return f"version {version} not on index (couldn't check the project: HTTP {e.code})"
        except Exception as e:
            return f"version {version} not on index (couldn't check the project: {type(e).__name__})"
    return "not on index"


def _resolve_pythons(
    pkg: Package, pythons: tuple[str, ...], resolve: Callable[[Package, str | None], Package], python: str | None
) -> Package:
    """Share one index response, never files, between per-Python resolutions."""
    versions = tuple(dict.fromkeys(pythons))
    pkg.older_files_by_python = {}
    if (
        pkg.uv_resolution
        or bool(pkg.version)
        or bool(pkg.spec)
        or pkg.exclude_newer is not None
        or bool(pkg.hashes)
        or pkg.prereleases is not None
    ) and len(versions) > 1:
        for py in versions:
            resolved = resolve(replace(pkg, resolutions={}, older_files_by_python={}), py)
            if resolved.version_from_index:
                pkg.older_files_by_python[py] = resolved.older_files
            # Equal versions can still have different eligible files. Coalesce only identical answers.
            pkg.resolutions[py] = next((p for p in pkg.resolutions.values() if p == resolved), resolved)
        return pkg
    return resolve(pkg, versions[0] if versions else python)


def _filter_locked_python(pkg: Package, python: str | None) -> Package:
    files = pkg.files
    requires = pkg.locked_requires_python
    if files and requires and not _supports_python({"requires_python": requires}, python):
        pkg.requires_python_rejected = dict.fromkeys(files, f"requires Python {requires}")
        pkg.files = []
    return pkg


def apply_locked_python_ranges(packages: list[Package], pythons: tuple[str, ...], *, online: bool) -> None:
    """Apply metadata only to the recorded files that weren't replaced by an explicit index lookup."""
    versions = tuple(dict.fromkeys(pythons))
    for pkg in packages:
        if (
            pkg.locked_requires_python
            and pkg.files
            and not pkg.skip
            and not pkg.error
            and (not online or keeps_locked_files(pkg))
        ):
            if len(versions) < 2:
                _filter_locked_python(pkg, versions[0] if versions else None)
                continue
            # Not _resolve_pythons: it gives a package with no version (pylock.toml allows that) the first
            # Python's answer on every Python.
            for py in versions:
                resolved = _filter_locked_python(replace(pkg, resolutions={}), py)
                pkg.resolutions[py] = next((p for p in pkg.resolutions.values() if p == resolved), resolved)


def fill(
    pkg: Package,
    python: str | None = None,
    read_cache: bool = False,
    write_cache: bool = False,
    pythons: tuple[str, ...] = (),
) -> Package:
    pkg.resolutions = {}
    base = index_url()
    name = quote(pkg.key)
    pinned = bool(pkg.version)
    url = f"{base}/{name}/{quote(pkg.version or '')}/json" if pinned else f"{base}/{name}/json"
    # Only a pinned release is cached: the latest release, or a range's pick, can change at any upload.
    key = (base, pkg.key, pkg.version) if pkg.version else None
    cached = cache.load_files(*key) if key and read_cache and pkg.exclude_newer is None else None
    if pkg.hashes and cached and any(_sha256(f) is None for f in cached):
        cached = None  # saved before file hashes were kept (or the index gives none): ask again
    if key and read_cache and cached is not None:
        pkg.project_urls, pkg.home_page = cache.load_project_urls(*key)
    try:
        data = {"urls": cached} if cached is not None else fetch_json(url)
    except urllib.error.HTTPError as e:
        pkg.error = _not_found(base, name, pkg.version) if e.code == 404 else f"HTTP {e.code}"
        return pkg
    except Exception as e:  # network trouble shouldn't kill the whole report
        pkg.error = f"lookup failed ({type(e).__name__})"
        return pkg
    _resolve_pythons(pkg, pythons, lambda p, py: _fill_json_data(p, data, py, base), python)
    # Only a fresh, valid pinned response is cached; a range is resolved anew on every run.
    # With several Pythons the error is on each resolution, not on pkg.
    valid = not any(p.error for p in pkg.variants) and isinstance(data, dict) and isinstance(data.get("urls"), list)
    if key and write_cache and cached is None and valid:
        cache.save_files(*key, _files(data["urls"]))
        # With several Pythons the metadata lands on the per-Python copies, not on pkg itself.
        has = next((p for p in (pkg, *pkg.variants) if p.project_urls or p.home_page), pkg)
        cache.save_project_urls(*key, has.project_urls, has.home_page)
    return pkg


def previous_release(name: str, version: str) -> tuple[str, list[tuple[str, str | None]]] | None:
    """For --dist's dropped-target check: the newest release of the project older than `version`, with its
    files that aren't yanked, each as (filename, its Requires-Python or None). Older, not newest: a 1.9.3
    maintenance release is compared with 1.9.2, not with 2.0. Pre-releases count only when `version` is one, and a
    release whose every file is yanked is passed over. None when there's no such release (a first release, or the
    project isn't on the index at all)."""
    try:
        data = fetch_json(f"{index_url()}/{quote(name)}/json", max_bytes=RELEASES_MAX_BYTES)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    releases = data.get("releases") if isinstance(data, dict) else None
    if not isinstance(releases, dict):
        raise ValueError("the index gave no release list")
    current = Version(version)
    older: list[tuple[Version, str, list[tuple[str, str | None]]]] = []
    for text, entries in releases.items():
        try:
            v = Version(text)
            live = [
                (e["filename"], e["requires_python"] if isinstance(e.get("requires_python"), str) else None)
                for e in _files(entries)
                if not e.get("yanked")
            ]
        except (InvalidVersion, ValueError):
            continue
        if v < current and live and (current.is_prerelease or not v.is_prerelease):
            older.append((v, text, live))
    if not older:
        return None
    _, text, live = max(older)
    return text, live


def _sha256(entry: dict) -> str | None:
    """An index file entry's sha256 (JSON `digests` or PEP 691 `hashes`), or None if not given."""
    digests = entry.get("digests", entry.get("hashes"))
    sha256 = digests.get("sha256") if isinstance(digests, dict) else None
    return sha256.lower() if isinstance(sha256, str) else None


# Said of a range made from two or more lines for one name (numpy>=2 and numpy<2) that no release matches.
_MERGED_REFUSAL = " (the requirements for it allow no release together, so pip and uv refuse them)"


def _filter_hashes(pkg: Package, urls: list[dict]) -> list[dict] | None:
    """The files a requirement's `--hash` options let pip install, as pip's filter_unallowed_hashes picks them: when
    some file's sha256 is listed, those files and any the index gives no sha256 for (pip checks those after the
    download). When none is listed and the index gave every file's sha256, pip downloads its pick and refuses its
    hash: sets pkg.error and returns None. When none is listed but some file has no sha256, wheelgap can't tell which
    one pip would accept, so it keeps them all, as without --hash."""
    if not pkg.hashes:
        return urls
    origin = pkg.origin or "requirements.txt"
    if not any(_sha256(u) in pkg.hashes for u in urls):
        if pkg.other_hashes:
            # pip then checks the file it picks against the sha384/sha512 ones too, which wheelgap can't match.
            pkg.error = (
                f"none of the sha256 hashes in {origin} matches a file of {pkg.name} {pkg.version}, and its other "
                "hashes (sha384, sha512) can't be matched against the index, so wheelgap can't tell which file pip "
                "accepts"
            )
            return None
        if urls and all(_sha256(u) is not None for u in urls):
            pkg.error = f"none of the hashes in {origin} matches a file of {pkg.name} {pkg.version}"
            return None
        return urls
    allowed = [u for u in urls if (sha256 := _sha256(u)) is None or sha256 in pkg.hashes]
    kept = {id(u) for u in allowed}
    pkg.hash_rejected = {
        u["filename"]: f"its hash isn't listed in {origin}"
        + (
            " (pip may still accept it by a sha384 or sha512 hash there, where no listed file fits)"
            * bool(pkg.other_hashes)
        )
        for u in urls
        if id(u) not in kept and u["filename"].endswith(".whl")
    }
    return allowed


def _fill_json_data(pkg: Package, data: dict, python: str | None, base: str) -> Package:
    pinned = bool(pkg.version)
    try:
        if not isinstance(data, dict):
            raise ValueError("not an object")
        info = data.get("info")
        if isinstance(info, dict):
            if isinstance(info.get("project_urls"), dict):
                pkg.project_urls = {
                    str(k): str(v) for k, v in info["project_urls"].items() if isinstance(k, str) and isinstance(v, str)
                }
            elif isinstance(info.get("home_page"), str):
                pkg.project_urls = {"Homepage": info["home_page"]}
            if isinstance(info.get("home_page"), str):
                pkg.home_page = info["home_page"]

        if not pinned and pkg.uv_resolution:
            refusal = _uv_range_refusal(pkg, data.get("releases"), "requires_python", python)
            if refusal is not None:
                pkg.error = refusal
                return pkg
        if not pinned and (
            pkg.uv_resolution or pkg.spec or pkg.exclude_newer or pkg.hashes or pkg.prereleases is not None
        ):
            # A range (numpy>=1.26,<2): check the release an installer would pick, not the latest. So for a bare name
            # under --pre or --only-final, which change which release that is.
            found = _newest_matching(data, pkg.spec or "", python, pkg.exclude_newer, pkg.hashes, pkg.prereleases)
            if found is None:
                final = " final" if pkg.prereleases is False else ""
                pkg.error = (
                    (f"no{final} release matches {pkg.spec}" if pkg.spec else f"no{final} release")
                    + (f" uploaded before exclude-newer ({describe(pkg.exclude_newer)})" if pkg.exclude_newer else "")
                    + (f" for Python {python}" if python else "")
                    + _MERGED_REFUSAL * pkg.merged_ranges
                )
                return pkg
            pkg.version, urls = found
            pkg.version_from_index = True
            pkg.older_files = _other_matching_files(
                data,
                pkg.spec or "",
                python,
                pkg.exclude_newer,
                pkg.prereleases,
                pkg.version,
                pkg.uv_resolution,
                pkg.hashes,
            )
            filtered = _filter_hashes(pkg, urls)
            if filtered is None:
                pkg.found_on_pypi = base == DEFAULT_INDEX
                return pkg
            urls = filtered
            names = [u["filename"] for u in urls if not u.get("yanked")]
            pkg.files = names
        elif pinned:
            listed = _files(data.get("urls", []))
            urls = before_cutoff(listed, pkg.exclude_newer)
            if pkg.exclude_newer is not None and listed and not urls:
                pkg.error = (
                    f"{pkg.version} was uploaded after exclude-newer ({describe(pkg.exclude_newer)}), "
                    "so uv won't install it"
                )
                return pkg
            filtered = _filter_hashes(pkg, urls)
            if filtered is None:
                pkg.found_on_pypi = base == DEFAULT_INDEX
                return pkg
            urls = filtered
            live = [u for u in urls if _supports_python(u, python)]
            rejected = [u for u in urls if not _supports_python(u, python)]
            pkg.files = [u["filename"] for u in live]
            pkg.yanked = frozenset(u["filename"] for u in live if u.get("yanked"))
            pkg.python_rejected_yanked = frozenset(u["filename"] for u in rejected if u.get("yanked"))
            pkg.requires_python_rejected = {u["filename"]: f"requires Python {u['requires_python']}" for u in rejected}
        else:
            urls = _files(data.get("urls", []))
            info = data.get("info")
            pkg.version = info.get("version") if isinstance(info, dict) else None
            pkg.version_from_index = True
            if pkg.version is not None:
                # Resolved once for every Python (_resolve_pythons), so no Python's Requires-Python filter here: a
                # fallback that only some Pythons can take makes the others `unknown`, never a wrong `missing`.
                pkg.older_files = _other_matching_files(data, "", None, pkg.exclude_newer, None, pkg.version)
            filtered = _filter_hashes(pkg, urls)
            if filtered is None:
                pkg.found_on_pypi = base == DEFAULT_INDEX
                return pkg
            urls = filtered
            names = [u["filename"] for u in urls if not u.get("yanked")]
            pkg.files = names
        pkg.found_on_pypi = base == DEFAULT_INDEX
    except UploadTimeError as e:
        pkg.error = str(e)
    except (ValueError, TypeError, KeyError, AttributeError):
        pkg.error = "unexpected response from the index"
    return pkg


PYPI_SIMPLE = "https://pypi.org/simple"


def is_pypi(registry: str | None) -> bool:
    """Whether a package pinned to `registry` comes from PyPI: unset (None: the default index) or exactly PYPI_SIMPLE.
    An empty registry ("") isn't PyPI: it says nothing about where the package came from."""
    return registry is None or (isinstance(registry, str) and registry.rstrip("/") == PYPI_SIMPLE)


def _index(url: str, suffix: str) -> tuple[str, str, int | None, str] | None:
    """(scheme, hostname, port, repository path) of an index URL ending in `suffix`, the default port filled in.
    One host can serve many repositories (Artifactory, Nexus), so the path counts. Never the user or password.
    None for anything that isn't plainly such a URL, so it matches nothing: that includes a backslash, whitespace or
    a control character, which other URL parsers (pip's, a browser's) may read as a different host."""
    if "\\" in url or any(c.isspace() or not c.isprintable() for c in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:  # a malformed host or port
        return None
    path = parts.path.rstrip("/")
    if not parts.hostname or port == 0 or not path.endswith(suffix) or parts.query or parts.fragment:
        return None
    return parts.scheme, parts.hostname, port or {"https": 443, "http": 80}.get(parts.scheme), path[: -len(suffix)]


def may_look_up(registry: str | None, simple_index: str | None = None) -> bool:
    """Whether a package pinned to `registry` may be looked up by name: it comes from PyPI, or, for lookups on the
    JSON API (no `simple_index`), from the index WHEELGAP_INDEX_URL points at, such as a PyPI mirror: the same
    scheme, host, port and repository path (`<repo>/simple` and `<repo>/pypi`). Either way its name only goes to the
    index the lock says it came from. Unset, WHEELGAP_INDEX_URL is PyPI and only is_pypi() counts."""
    if is_pypi(registry):
        return True
    base = index_url()
    if registry is None or simple_index is not None or base == DEFAULT_INDEX:
        return False
    index = _index(registry, "/simple")
    return index is not None and index == _index(base, "/pypi")


def keeps_locked_files(p: Package) -> bool:
    """Under --online, a package from another index keeps the files in the lock: PyPI doesn't know it. Never one with
    partial_files (pixi.lock), whose locked files can't answer most targets: it's looked up or skipped instead."""
    return not p.skip and p.files is not None and not p.partial_files and not is_pypi(p.registry)


def recheck_lock(
    packages: list[Package], simple_index: str | None = None, read_cache: bool = False, write_cache: bool = False
) -> tuple[int, int]:
    """Add the index's files to lockfile packages whose lock may be missing some (see pythons_outside_lock).

    Only packages the lock says came from PyPI are looked up. The lock's own files are kept, and a package
    whose lookup fails stays as the lock described it. Returns (packages from other indexes, failed lookups).
    """
    locked = [p for p in packages if not p.skip and p.files is not None and p.version]  # pinned: same release
    todo = [p for p in locked if is_pypi(p.registry)]
    saved = [p.files or [] for p in todo]
    fill_all(todo, refresh=True, simple_index=simple_index, read_cache=read_cache, write_cache=write_cache)
    failed = 0
    for p, lock in zip(todo, saved, strict=True):
        if p.error:
            p.files, p.error = lock, None
            failed += 1
        else:
            p.files = list(dict.fromkeys(lock + (p.files or [])))
    return len(locked) - len(todo), failed


Progress = Callable[[int, int], None]
"""Called as progress(done, total) by fill_all: (0, total) before the first lookup, then once per finished one."""

_progress: ContextVar[Progress | None] = ContextVar("wheelgap_progress", default=None)


@contextmanager
def reporting_progress(progress: Progress) -> Iterator[None]:
    """Make every fill_all in this thread (or context) report to `progress`. A context rather than an argument, so
    the MCP server's check_lockfile gets progress through cli.main without changing the CLI or the API."""
    token = _progress.set(progress)
    try:
        yield
    finally:
        _progress.reset(token)


def fill_all(
    packages: list[Package],
    refresh: bool = False,
    workers: int = 16,
    python: str | None = None,
    simple_index: str | None = None,
    read_cache: bool = False,
    write_cache: bool = False,
    pythons: tuple[str, ...] = (),
) -> int:
    """Look packages up on PyPI. A package the lock says came from another index is never looked up: PyPI doesn't
    know it. With refresh (--online) it keeps its locked files; with no files (an old poetry.lock, a Pipfile.lock)
    it is skipped as a private index, unless WHEELGAP_INDEX_URL is that same index (see may_look_up). A package with
    partial_files (pixi.lock) is always looked up, and skipped as a private index where it can't be.
    `python` limits range resolution to releases supporting that interpreter; `pythons` resolves separately
    for each major.minor and stores the answers in Package.resolutions when several versions are requested.
    With `simple_index` (--index-url), lookups go to that PEP 691 simple index instead of PyPI's JSON API.
    `read_cache` and `write_cache` read pinned JSON API lookups from, and save them to, the on-disk cache (see
    cache.py); simple-index lookups never use it.
    Inside reporting_progress, it reports to that callback as lookups finish.
    Returns how many kept their locked files for that reason."""
    fn = partial(fill, python=python, read_cache=read_cache, write_cache=write_cache, pythons=pythons)
    if simple_index is not None:
        base, auth = split_credentials(simple_index)  # validate first: a bad URL fails before any lookup
        fn = partial(fill_simple, base=base, auth=auth, python=python, pythons=pythons)
    for p in packages:
        if (p.files is None or p.partial_files) and not p.skip and not may_look_up(p.registry, simple_index):
            p.skip = "private index"  # the name is internal; a namesake on PyPI is another package
    kept = {id(p) for p in packages if refresh and keeps_locked_files(p)}
    # An error from parsing (a constraint wheelgap can't apply) stays unknown: a lookup would hide it.
    todo = [
        p
        for p in packages
        if not p.skip
        and not p.error
        and id(p) not in kept
        and (refresh or (p.files is None and not p.resolutions) or p.partial_files)
    ]
    report = _progress.get()
    if todo:
        pool = DownloadPool(workers)
        interrupted = False
        try:
            if report is not None:
                report(0, len(todo))
            futures = [pool.submit(fn, p) for p in todo]
            for done, future in enumerate(futures if report is None else as_completed(futures), 1):
                future.result()
                if report is not None:
                    report(done, len(todo))
        except KeyboardInterrupt:
            interrupted = True
            raise
        finally:
            pool.close(wait=not interrupted)
    for p in todo:
        if p.partial_files and p.error:
            p.files = None  # never judged on the lock's partial files, not even by --explain
    return len(kept)
