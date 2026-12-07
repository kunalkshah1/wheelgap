"""`wheelgap lockdown` (`--lockdown`): the installer settings that stop every package from building from source at
install time, except the ones that have to, the way pnpm's allowlist stops dependency install scripts.

Building an sdist runs the package's own build code on the machine that installs it. uv and pip can refuse to:

- uv: `no-build = true` in `[tool.uv]`, with each package that must still build in `no-binary-package`. uv lets a
  package in no-binary-package build under no-build, and never gives it a wheel (BuildOptions.no_build_package and
  no_binary_package, uv 0.13.1). uv still builds the project's own workspace members under no-build (Lock::to_dist:
  "allow virtual packages and first-party workspace members"), but not a git, path, directory or sdist-URL
  dependency, so those must be listed too.
- pip (a requirements file): `--only-binary :all:`, then `--no-binary NAME` for each package that must still build.
  The order matters to pip: `--only-binary :all:` empties the no-binary list (FormatControl.handle_mutual_excludes),
  so a `--no-binary NAME` before it is dropped. uv pip reads the same two lines in either order. --only-binary only
  covers what pip finds on an index: pip still builds a requirement given by path, URL or `-e`. uv pip refuses to
  build a path or URL requirement under it (not an editable one) unless --no-binary names it.

Checked with pip 26.0.1 and uv 0.13.1 on throwaway packages.

Because the listed packages never get a wheel, a package with a wheel on some targets and a build on others can't be
allowed exactly: listing it would make it build everywhere (needing a compiler where a wheel works today). Those are
reported apart, with --fix's way out, and the plan is incomplete until they're fixed. So is any package wheelgap
couldn't look up: the plan is never a guess.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import tomllib
from codecs import BOM_UTF8
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from packaging.utils import canonicalize_name

from . import fix
from .check import Row, Status
from .sources import _UV_BUILD_RESTRICTIONS, Source, SourceError, _find_uv_settings, _input_folder
from .targets import PLATFORMS, Target

UV, PIP = "uv", "pip"
# Non-index packages in a uv.lock that uv builds from their own source unless no-build stops it.
_UV_SOURCE_TREES = ("git", "path", "directory", "url", "editable")
_TOOL_HEADER = rb"""\[\s*(?:tool|"tool"|'tool')\s*"""
_UV_HEADER = re.compile(_TOOL_HEADER + rb"""\.\s*(?:uv|"uv"|'uv')\s*\][ \t]*(?:\#.*)?$""")
_TOOL_TABLE = re.compile(_TOOL_HEADER + rb"""\][ \t]*(?:\#.*)?$""")


@dataclass
class Build:
    """A package that builds from source at install on `on`."""

    name: str
    version: str | None
    on: list[Target] = field(default_factory=list)
    wheel_on: list[Target] = field(default_factory=list)  # targets where it installs a wheel instead
    direct: str | None = None  # a non-index package (git, path, url, editable): built from its own source


@dataclass
class Plan:
    installer: str  # UV or PIP
    file: str  # where the settings go
    targets: list[Target]  # the targets the plan holds for (those that can build from source)
    table: str | None = None  # uv: the table the keys go in ("[tool.uv]" in a pyproject.toml; none in a uv.toml)
    shared: bool = False  # uv: the settings file is a parent folder's, so they apply to every project under it
    allowed: list[Build] = field(default_factory=list)  # must still build: listed by name
    split: list[Build] = field(default_factory=list)  # a wheel on some targets, a build on others
    unknown: list[str] = field(default_factory=list)  # couldn't be looked up: the plan can't be sure
    missing: list[Build] = field(default_factory=list)  # no wheel and no sdist on `on`: fails either way
    direct: list[Build] = field(default_factory=list)  # requirements: path, URL and -e lines pip builds anyway
    uncovered: str | None = None  # why some of what installs wasn't checked (a requirements file's dependencies)
    narrowed: bool = False  # uv: --extra, --group... checked only some of the lock's extras and groups

    @property
    def complete(self) -> bool:
        return not self.split and not self.unknown and self.uncovered is None

    def _allowed_names(self) -> list[str]:
        return sorted({b.name for b in self.allowed}, key=str.lower)

    def settings(self) -> list[str]:
        """The lines to add: every listed name is a PEP 508 name, so it needs no TOML escaping beyond json.dumps."""
        names = self._allowed_names()
        if self.installer == UV:
            lines = ["no-build = true"]
            if names:
                lines.append(f"no-binary-package = [{', '.join(json.dumps(n) for n in names)}]")
            return lines
        return ["--only-binary :all:", *(f"--no-binary {n}" for n in names)]

    def env_settings(self, *, dockerfile: bool = False) -> list[str]:
        """The same plan as uv's environment variables, for a Dockerfile or a CI job's environment.

        uv reads a list setting like UV_NO_BINARY_PACKAGE as space-separated names. Checked with uv 0.13.12:
        a comma makes uv parse the whole value as one name and reject it; a space separates two names.
        """
        if self.installer != UV:
            raise ValueError("uv's environment variables can't be written for a pip plan")
        lines = ["ENV UV_NO_BUILD=1" if dockerfile else "UV_NO_BUILD=1"]
        if names := self._allowed_names():
            # Only a Dockerfile's ENV strips quotes: a Compose environment: list, docker run --env-file and
            # $GITHUB_ENV keep them as part of the value, so the plain form isn't quoted.
            value = " ".join(names)
            lines.append(f'ENV UV_NO_BINARY_PACKAGE="{value}"' if dockerfile else f"UV_NO_BINARY_PACKAGE={value}")
        return lines


def check_input(sources: list[Source], settings_format: str | None = None) -> Source:
    """The one input --lockdown can write settings for, or a SourceError saying why not. Decided before any lookup."""
    if len(sources) != 1:
        raise SourceError(
            f"--lockdown writes the settings for one input, not {len(sources)} ({', '.join(s.label for s in sources)})"
        )
    source = sources[0]
    if source.kind not in (UV, "requirements") or (source.kind == UV and source.uv_script is not None):
        raise SourceError(
            f"--lockdown writes settings for a project's uv.lock or a requirements file, not {source.label}"
        )
    if settings_format is not None and source.kind != UV:
        raise SourceError(
            f"--lockdown-format {settings_format} writes uv's environment variables, so it takes a uv.lock, not "
            f"{source.label}: whether pip's PIP_ONLY_BINARY and PIP_NO_BINARY keep --only-binary before "
            "--no-binary hasn't been checked"
        )
    already = f"{source.label}: --lockdown plans from an input without build settings, so remove them first (or run "
    already += "without --lockdown to check the input as it is)"
    if source.kind == UV:
        found = uv_settings_file(source)
        if found is not None and (keys := [k for k in _UV_BUILD_RESTRICTIONS if k in found[1]]):
            raise SourceError(f"{already}: {found[0]} sets {', '.join(keys)}")
    else:
        fc = source.format_control
        if fc is not None and (fc.no_binary or fc.only_binary):
            raise SourceError(f"{already}: it has --only-binary or --no-binary lines")
    if set_already := sorted({p.name for p in _packages(source) if p.no_binary or p.only_binary}, key=str.lower):
        raise SourceError(f"{already}: they apply to {', '.join(set_already[:3])}{', …' * (len(set_already) > 3)}")
    return source


def uv_settings_file(source: Source) -> tuple[Path, dict] | None:
    """The file uv reads this uv.lock's project settings from, as uv finds it, and its settings."""
    if source.path is None:
        return None
    folder = _input_folder(source.path)
    return _find_uv_settings(folder, folder / "pyproject.toml")


@dataclass(frozen=True)
class WriteTarget:
    """The project-local file and its contents before any lookups for the plan."""

    path: Path
    original: bytes


def write_target(source: Source) -> WriteTarget:
    """Select the settings file without editing it. Never write inherited or linked settings."""
    if source.kind != UV or source.path is None:
        raise SourceError("--write takes a project's uv.lock, not a requirements file")
    here = _input_folder(source.path)
    found = uv_settings_file(source)
    if found is not None and found[0].parent != here:
        raise SourceError(f"--write won't change or hide inherited uv settings from {found[0]}")
    path = found[0] if found is not None else here / "pyproject.toml"
    if path.is_symlink() or not path.is_file():
        raise SourceError(f"--write needs an existing, regular project settings file, not {path}")
    # The file is replaced, not edited in place: that would get around a read-only file and split a hard link.
    if not os.access(path, os.W_OK):
        raise SourceError(f"{path}: --write won't replace a read-only settings file")
    try:
        if path.stat().st_nlink > 1:
            raise SourceError(f"{path}: --write won't replace a settings file with other hard links to it")
        return WriteTarget(path, path.read_bytes())
    except OSError as e:
        raise SourceError(f"{path}: couldn't read uv settings for --write ({e})") from None


def _edited_settings(target: WriteTarget, settings: list[str]) -> bytes:
    """Insert new lines without reserializing TOML. Keep a candidate only if it parses to exactly the intended edit."""
    original = target.original
    start = len(BOM_UTF8) if original.startswith(BOM_UTF8) else 0
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    data = tomllib.loads(original.decode("utf-8-sig"))
    standalone = target.path.name == "uv.toml"
    uv = data if standalone else data.setdefault("tool", {}).setdefault("uv", {})
    if any(k in uv for k in _UV_BUILD_RESTRICTIONS):
        raise SourceError(f"{target.path}: --write won't replace existing build settings")
    uv.update(tomllib.loads("\n".join(settings)))

    def lines(prefix: str = "") -> bytes:
        return newline.join((prefix + setting).encode("utf-8") for setting in settings) + newline

    def insert(at: int, added: bytes) -> bytes:
        # If this is after a header without a final line ending, supply the separator it needs.
        sep = newline if at > start and original[at - 1 : at] != b"\n" else b""
        return original[:at] + sep + added + original[at:]

    def candidates() -> Iterator[bytes]:
        if standalone:
            yield insert(start, lines())
            return
        at = start
        for line in original[start:].splitlines(keepends=True):
            at += len(line)
            header = line.strip(b" \t\r\n")
            if _UV_HEADER.fullmatch(header):
                yield insert(at, lines())
            elif _TOOL_TABLE.fullmatch(header):
                # For an existing [tool] table with dotted uv keys.
                yield insert(at, lines("uv."))
        # An absent or implicit table can be opened explicitly. Root-level dotted keys need the same spelling.
        yield insert(len(original), newline + b"[tool.uv]" + newline + lines())
        yield insert(start, lines("tool.uv."))

    for proposed in candidates():
        try:
            if tomllib.loads(proposed.decode("utf-8-sig")) == data:
                return proposed
        except tomllib.TOMLDecodeError:
            pass
    raise SourceError(f"{target.path}: --write can't safely edit this TOML layout; add the printed settings by hand")


def write_settings(out: Plan, source: Source, target: WriteTarget) -> None:
    """Apply a complete plan to the checked file with a same-directory atomic replacement."""
    if not out.complete or out.narrowed or out.missing:
        reason = (
            "packages are missing on a checked target"
            if out.missing
            else "only selected extras or groups were checked"
            if out.narrowed
            else "the lockdown plan is incomplete"
        )
        raise SourceError(f"--write won't change uv settings: {reason}; run without --write to see the plan")

    def unchanged() -> None:
        if write_target(source) != target:
            raise SourceError(f"{target.path}: uv settings changed while planning; run --write again")

    path = target.path
    temp: Path | None = None
    try:
        unchanged()
        proposed = _edited_settings(target, out.settings())
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(proposed)
            handle.flush()
            os.fsync(handle.fileno())
        # Don't change the original's read/write permissions when replacing it with the temp file.
        temp.chmod(stat.S_IMODE(path.stat().st_mode))
        unchanged()
        os.replace(temp, path)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SourceError(f"{path}: couldn't write uv settings ({e})") from None
    finally:
        if temp is not None:
            with suppress(OSError):
                temp.unlink(missing_ok=True)


def _packages(source: Source) -> list:
    return [v for p in source.packages for v in p.variants]


def _is_wheel_name(name: str) -> bool:
    return name.split("?", 1)[0].split("#", 1)[0].lower().endswith(".whl")


def plan(source: Source, rows: list[Row], targets: list[Target]) -> Plan:
    """What builds where, and what the settings must allow. `rows`: every checked row, --ignore'd ones included,
    since an ignored package still installs."""
    can_build = [t for t in targets if t.builds_sdists]
    if not can_build:
        raise SourceError("--lockdown: none of the targets checked builds from source (Pyodide, iOS and Android don't)")
    if source.kind == UV:
        out = Plan(UV, "pyproject.toml", can_build, table="[tool.uv]", narrowed=source.uv_selection is not None)
        found = uv_settings_file(source)
        if found is not None and source.path is not None:
            config = found[0]
            # uv reads one settings file: a uv.toml beside the lock wins over pyproject.toml, and a parent folder's
            # file counts when the project has none of its own (adding a [tool.uv] table here would hide it).
            here = _input_folder(source.path)
            out.file = config.name if config.parent == here else str(config)
            out.shared = config.parent != here
            out.table = None if config.name == "uv.toml" else "[tool.uv]"
    else:
        out = Plan(PIP, source.shown, can_build)
        if not source.compiled and source.deps_paths is None:
            out.uncovered = (
                "only the requirements in the file were checked, not what they install in turn: run with --deps, or "
                "on a file with a --hash for every requirement (pip-compile or uv pip compile --generate-hashes), "
                "which pip installs nothing beyond"
            )
    by_key: dict[str, list[Row]] = {}
    for r in rows:
        by_key.setdefault(r.package.key, []).append(r)
    checked: dict[str, Build] = {}
    for key, group in by_key.items():
        pkg = group[0].package
        build = Build(pkg.name, pkg.version)
        missing_on: list[Target] = []
        unknown = False
        for t in can_build:
            statuses = {r.results.get(t) for r in group}
            if Status.UNKNOWN in statuses:
                unknown = True
            if Status.SOURCE in statuses:
                build.on.append(t)
            if Status.WHEEL in statuses:
                build.wheel_on.append(t)
            if Status.MISSING in statuses:
                missing_on.append(t)
        versions = {r.package.version for r in group}
        build.version = versions.pop() if len(versions) == 1 else None
        checked[key] = build
        if unknown:
            out.unknown.append(pkg.name)
        elif build.on and build.wheel_on:
            out.split.append(build)
        elif build.on:
            out.allowed.append(build)
        if missing_on and not unknown:
            out.missing.append(Build(pkg.name, build.version, on=missing_on))
    if source.kind == UV:
        first_party = {source.packages[i].key for i in source.roots}
        listed = {canonicalize_name(b.name) for b in out.allowed}
        for entry in source.uv_packages or []:
            src = entry.get("source")
            kind = next((k for k in _UV_SOURCE_TREES if isinstance(src, dict) and k in src), None)
            key = canonicalize_name(str(entry.get("name", "")))
            # A git, path, directory or URL entry uv builds: one the lock records wheels for is a wheel, and the
            # project's own workspace members build under no-build anyway (uv's Lock::to_dist).
            if (
                kind is None
                or not isinstance(src, dict)
                or "registry" in src
                or entry.get("wheels")
                or key in first_party
                or key in listed
            ):
                continue
            name, version = str(entry.get("name")), entry.get("version")
            registry = checked.get(key)
            if registry is not None and registry.wheel_on:
                # The same name from an index has wheels: uv's settings go by name, so letting this one build
                # would take that one's wheels away everywhere. No setting allows only this one.
                out.split.append(Build(name, None, on=registry.on, wheel_on=registry.wheel_on, direct=kind))
                continue
            out.allowed.append(Build(name, version if isinstance(version, str) else None, direct=kind))
            listed.add(key)
    else:
        out.direct = [
            Build(p.name, p.version, direct=p.skip)
            for p in _packages(source)
            if p.skip in ("path", "url", "editable") and not _is_wheel_name(p.name)
        ]
        if out.direct and out.uncovered is None:
            out.uncovered = "what the path, URL and -e requirements install in turn wasn't checked"
    for builds in (out.allowed, out.split, out.missing):
        builds.sort(key=lambda b: b.name.lower())
    out.unknown.sort(key=str.lower)
    return out


def _floors(targets: list[Target]) -> str:
    """The libc and macOS versions the targets were checked at: a wheel for a newer one doesn't install on older."""
    floors = []
    families = {PLATFORMS[t.platform][0] for t in targets}
    if "manylinux" in families:
        floors.append("glibc " + ".".join(map(str, targets[0].glibc)))
    if "musllinux" in families:
        floors.append("musl " + ".".join(map(str, targets[0].musl)))
    if "macos" in families:
        floors.append("macOS " + ".".join(map(str, targets[0].macos)))
    return f"; {', '.join(floors)}" if floors else ""


def _count(targets: list[Target]) -> str:
    return "1 target" if len(targets) == 1 else f"{len(targets)} targets"


def _labels(targets: list[Target], multi_py: bool) -> str:
    return ", ".join(t.label(multi_py) for t in targets)


def _where(b: Build, plan: Plan, multi_py: bool) -> str:
    if b.direct:
        return f"built from its {b.direct} source"
    return "builds on every target" if len(b.on) == len(plan.targets) else f"builds on {_labels(b.on, multi_py)}"


def _fix_text(cells: list[fix.Cell], multi_py: bool) -> str:
    """One package's way out on the targets where it builds, from --fix's cells."""
    parts: dict[str, list[Target]] = {}
    for c in cells:
        if c.kind == fix.UPGRADE:
            what = f"upgrade to {c.version}"
            if c.held:  # #687: a uv.lock gap held back by packages that are upgraded with it
                what += f" with {', '.join(dict.fromkeys(p for p, _ in c.held))}"
        elif c.kind == fix.GAP_WHEEL:
            what = "a gap wheel (unofficial) from wheelgap's index"
        else:
            what = "no fix known"
        parts.setdefault(what, []).append(c.target)
    if len(parts) == 1:
        return next(iter(parts))
    return "; ".join(f"{what} on {_labels(on, multi_py)}" for what, on in parts.items())


def _cells(b: Build, fix_cells: list[fix.Cell] | None) -> list[fix.Cell]:
    on, key = set(b.on), canonicalize_name(b.name)
    return [c for c in fix_cells or [] if c.row.package.key == key and c.target in on]


def text_lines(
    plan: Plan,
    multi_py: bool,
    fix_cells: list[fix.Cell] | None,
    code: Callable[[str], str] = str,
    warn: Callable[[str], str] = str,
    dim: Callable[[str], str] = str,
    settings_format: str | None = None,
    written_to: Path | None = None,
) -> list[str]:
    out: list[str] = []
    builds = plan.allowed + plan.split
    n = len(builds)
    if n:
        what = "1 package builds" if n == 1 else f"{n} packages build"
        out.append(f"{what} from source when installed, running {'its' if n == 1 else 'their'} own build code:")
        width = max(len(f"{b.name} {b.version or ''}".strip()) for b in builds)
        for b in builds:
            name = f"{b.name} {b.version or ''}".strip().ljust(width)
            if b in plan.split and b.direct:
                out.append(
                    f"  {name}  built from its {b.direct} source, and the index's {b.name} has wheels → uv's "
                    "settings go by name, so none lets only this one build"
                )
            elif b in plan.split:
                if fix_cells is None:  # offline: --lockdown turns --fix on otherwise
                    way = "a way out needs PyPI: run without --offline"
                elif cells := _cells(b, fix_cells):
                    way = _fix_text(cells, multi_py)
                else:
                    way = "no fix looked up"
                out.append(f"  {name}  {_where(b, plan, multi_py)}, a wheel elsewhere → {way}")
            else:
                out.append(f"  {name}  {_where(b, plan, multi_py)} → allowed below")
    else:
        out.append(f"No package builds from source on the {_count(plan.targets)} checked.")
    out.append("")
    if written_to is not None:
        table = f" ({plan.table})" if plan.table else ""
        out.append(f"Wrote these uv settings to {written_to}{table}:")
        settings = plan.settings()
    elif settings_format is not None:
        where = "in a Dockerfile" if settings_format == "dockerfile" else "in a CI job's environment"
        out.append(f"To stop every other package from building, set these environment variables {where}:")
        settings = plan.env_settings(dockerfile=settings_format == "dockerfile")
    elif plan.installer == UV and plan.table:
        out.append(
            f"To stop every other package from building, add these keys to the {plan.table} table in {plan.file} "
            "(start the table if there isn't one):"
        )
        settings = plan.settings()
    elif plan.installer == UV:
        out.append(f"To stop every other package from building, add these keys to {plan.file}:")
        settings = plan.settings()
    else:
        out.append(f"To stop every other package from building, add these lines to {plan.file}, in this order:")
        settings = plan.settings()
    out.append("")
    out.extend(f"  {code(line)}" for line in settings)
    out.append("")
    if plan.shared and settings_format is None:
        out.append(
            warn(
                f"! uv reads this project's settings from {plan.file}, a parent folder's file, so they apply to every "
                "project under that folder. A [tool.uv] table in the project's own pyproject.toml would hide that file."
            )
        )
    if plan.allowed:
        listed = (
            "UV_NO_BINARY_PACKAGE"
            if settings_format is not None
            else "no-binary-package"
            if plan.installer == UV
            else "--no-binary"
        )
        out.append(
            dim(
                f"A package in {listed} still builds, always from source. What its build needs (setuptools, cmake, "
                "...) then installs only from wheels, and wheelgap doesn't check that."
            )
        )
    if plan.split:
        index = [b.name for b in plan.split if not b.direct]
        if index:
            one = len(index) == 1
            it, has, verb = ("it", "has", "builds") if one else ("them", "have", "build")
            out.append(
                warn(
                    f"! Not complete: {', '.join(index)} {has} a wheel on some targets and {verb} on others. Listing "
                    f"{it} would make {it} build everywhere, so give {it} a wheel first (the way out is above); until "
                    f"then these settings refuse to build {it}."
                )
            )
        if trees := [b.name for b in plan.split if b.direct]:
            out.append(warn(f"! Not complete: the settings can't let {', '.join(trees)} build (see above)."))
    if plan.unknown:
        out.append(
            warn(
                f"! Not complete: couldn't look up {', '.join(plan.unknown)}, so wheelgap can't say whether "
                f"{'it builds' if len(plan.unknown) == 1 else 'they build'}."
            )
        )
    if plan.uncovered:
        out.append(warn(f"! Not complete: {plan.uncovered}."))
    if plan.missing:
        names = ", ".join(f"{b.name} ({_labels(b.on, multi_py)})" for b in plan.missing[:5])
        if len(plan.missing) > 5:
            names += f" and {len(plan.missing) - 5} more"
        out.append(warn(f"! No wheel and no sdist, so these fail to install with or without the settings: {names}."))
    if plan.direct:
        names = ", ".join(b.name for b in plan.direct)
        out.append(
            dim(
                "pip still builds a requirement given by path, URL or -e (unless it's a wheel), whatever "
                f"--only-binary says, and what it installs in turn isn't checked here: {names}. uv pip refuses to "
                "build a path or URL one under these settings unless a --no-binary line names it."
            )
        )
    if plan.narrowed:
        out.append(
            dim(
                "These cover the extras and groups this run checked. Without --extra, --group, --no-dev or "
                "--only-group, wheelgap checks them all."
            )
        )
    out.append(
        dim(
            f"These hold for the {_count(plan.targets)} checked "
            f"({_labels(plan.targets, multi_py)}{_floors(plan.targets)}). "
            "On another platform, Python or an older glibc, a package may need a build these settings refuse: check "
            "every target you install on (-t, -p, --glibc, or [tool.wheelgap])."
        )
    )
    if settings_format is not None:
        # A parent folder's file applies to every project under it, so say so where the file is named.
        shared = ", a parent folder's file, so they'd apply to every project under it" if plan.shared else ""
        out.append(
            dim(
                "wheelgap reads build settings from the project's files, not the environment, so `wheelgap --fail-on "
                "missing` can't see these: to gate a change that adds a build, put the same settings in "
                f"{plan.file}{shared} too (run --lockdown without --lockdown-format)."
            )
        )
        out.append(
            dim(
                "Environment variables reach every uv command that runs with them, not only this project's: a later "
                "`uvx` or `uv tool install` that needs a build fails too."
            )
        )
        return out
    out.append(
        dim(
            'Once they\'re in, `wheelgap --fail-on missing` (or fail-on = "missing" in [tool.wheelgap]) is the gate: '
            "the packages listed still show as source, and a change that adds an index package needing a build "
            "shows it as missing and fails. wheelgap doesn't check git, path or URL dependencies."
        )
    )
    return out


def to_json(
    plan: Plan, multi_py: bool, fix_cells: list[fix.Cell] | None, settings_format: str | None = None
) -> dict[str, object]:
    def build_json(b: Build) -> dict[str, object]:
        out: dict[str, object] = {"name": b.name, "version": b.version}
        if b.direct:
            out["source"] = b.direct
        else:
            out["builds_on"] = [t.label(multi_py) for t in b.on]
        return out

    out: dict[str, object] = {
        "complete": plan.complete,
        "installer": plan.installer,
        "file": plan.file,
        "table": plan.table,
        "shared": plan.shared,
        "settings": "\n".join(
            plan.env_settings(dockerfile=settings_format == "dockerfile")
            if settings_format is not None
            else plan.settings()
        )
        + "\n",
        "targets": [t.label(multi_py) for t in plan.targets],
        "allowed": [build_json(b) for b in plan.allowed],
        "split": [
            {
                **build_json(b),
                "builds_on": [t.label(multi_py) for t in b.on],
                "wheel_on": [t.label(multi_py) for t in b.wheel_on],
                "fix": {c.target.label(multi_py): fix.to_json(c) for c in _cells(b, fix_cells)}
                if fix_cells is not None
                else None,
            }
            for b in plan.split
        ],
        "unknown": plan.unknown,
        "missing": [
            {"name": b.name, "version": b.version, "on": [t.label(multi_py) for t in b.on]} for b in plan.missing
        ],
        "direct": [{"name": b.name, "source": b.direct} for b in plan.direct],
        "uncovered": plan.uncovered,
        "narrowed": plan.narrowed,
    }
    if settings_format is not None:
        out["format"] = settings_format
    return out
