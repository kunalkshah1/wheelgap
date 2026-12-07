"""--lockdown / `wheelgap lockdown`: the settings that stop packages from building from source at install time.

What the settings do was checked with uv 0.13.1 and pip 26.0.1 on throwaway packages (see lockdown.py's docstring);
these tests pin what wheelgap prints for them, offline or against the fake index."""

import json
import os
import stat
import tomllib
from codecs import BOM_UTF8

import pytest
from conftest import FAKE_INDEX
from test_cli import _assert_matches_output_schema, run

from wheelgap import fix, lockdown
from wheelgap.check import Row, Status
from wheelgap.sources import Package, Source
from wheelgap.targets import build_targets

REG = 'source = { registry = "https://pypi.org/simple" }'


def _pkg(name, version, *, sdist=True, wheels=(), source=REG, deps=()):
    text = f'[[package]]\nname = "{name}"\nversion = "{version}"\n{source}\n'
    if deps:
        text += "dependencies = [" + ", ".join(f'{{ name = "{d}" }}' for d in deps) + "]\n"
    if sdist and source == REG:
        url = f"https://files.pythonhosted.org/packages/aa/{name}-{version}.tar.gz"
        text += f'sdist = {{ url = "{url}", hash = "sha256:00", size = 1 }}\n'
    if wheels:
        items = ", ".join(
            f'{{ url = "https://files.pythonhosted.org/packages/aa/{w}", hash = "sha256:00", size = 1 }}'
            for w in wheels
        )
        text += f"wheels = [{items}]\n"
    return text + "\n"


def _uv_project(tmp_path, *packages, members=None):
    head = 'version = 1\nrequires-python = ">=3.12"\n\n'
    if members:
        head += "[manifest]\nmembers = [" + ", ".join(f'"{m}"' for m in members) + "]\n\n"
    (tmp_path / "uv.lock").write_text(head + "".join(packages), encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "0"\n', encoding="utf-8", newline="\n")
    return str(tmp_path / "uv.lock")


def _app(*deps):
    return _pkg("app", "0", source='source = { editable = "." }', deps=deps)


LINUX_WIN = ["-p", "3.13", "-t", "linux-x86_64,win-amd64"]
INTO_PYPROJECT = "add these keys to the [tool.uv] table in pyproject.toml (start the table if there isn't one):\n\n"
GIT = 'source = { git = "https://github.com/example/gitdep?rev=abc#abc" }'


def _settings(out):
    """The settings block of the text output, without its indent."""
    return out.split(":\n\n", 2)[-1].split("\n\n", 1)[0].replace("  ", "")


def test_uv_lock_lists_only_what_must_build(capsys, tmp_path):
    lock = _uv_project(
        tmp_path,
        _app("sdistonly", "haswheel", "gitdep", "lib", "localwheel", "localdir"),
        _pkg("sdistonly", "1.0"),
        _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]),
        _pkg("gitdep", "0.1", source=GIT),
        # A workspace member: uv builds it under no-build, so it isn't listed.
        _pkg("lib", "0.1", source='source = { editable = "lib" }'),
        # A path source the lock records a wheel for is a wheel; a directory is built.
        _pkg(
            "localwheel",
            "1.0",
            source='source = { path = "dist/localwheel-1.0-py3-none-any.whl" }',
            wheels=["localwheel-1.0-py3-none-any.whl"],
        ),
        _pkg("localdir", "1.0", source='source = { directory = "../localdir" }'),
        members=["app", "lib"],
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 0
    assert INTO_PYPROJECT + '  no-build = true\n  no-binary-package = ["gitdep", "localdir", "sdistonly"]\n' in out
    assert "  sdistonly 1.0  builds on every target → allowed below\n" in out
    assert "gitdep 0.1     built from its git source → allowed below" in out
    assert "haswheel" not in out and "localwheel" not in out and " lib " not in out
    assert "! Not complete" not in out and "wheelgap doesn't check git, path or URL dependencies" in out


def test_subcommand_and_flag_print_the_same(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    as_command = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    as_flag = run(capsys, lock, *LINUX_WIN, "--offline", "--lockdown")
    assert as_command == as_flag


def test_nothing_builds_turns_every_build_off(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 0
    assert "No package builds from source on the 2 targets checked.\n" in out
    assert _settings(out) == "no-build = true"


def test_an_empty_lock_has_nothing_to_plan(capsys, tmp_path):
    code, out, _ = run(capsys, "lockdown", _uv_project(tmp_path), *LINUX_WIN, "--offline")
    assert code == 0
    assert out.endswith("\n\nNo packages to check.\n") and "no-build" not in out


FASTLIB = _pkg("fastlib", "2.0", wheels=["fastlib-2.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"])


def test_a_package_with_a_wheel_only_somewhere_makes_the_plan_incomplete(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("fastlib"), FASTLIB)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 1
    assert "fastlib 2.0  builds on win-amd64, a wheel elsewhere → a way out needs PyPI: run without --offline" in out
    # Listing it would make it build on Linux too, where it has a wheel: never listed.
    assert _settings(out) == "no-build = true"
    assert "! Not complete: fastlib has a wheel on some targets and builds on others." in out
    # --exit-zero still prints the plan, but passes.
    assert run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--exit-zero")[0] == 0


def test_a_build_on_one_target_and_no_file_on_another_is_both_allowed_and_missing(capsys, tmp_path):
    # Allowed for where it builds, and still named where nothing installs.
    targets = build_targets(["3.13"], ["linux-x86_64", "win-amd64"])
    pkg = Package("halfmissing", "1.0")
    rows = [Row(pkg, {targets[0]: Status.SOURCE, targets[1]: Status.MISSING})]
    plan = lockdown.plan(Source("requirements.txt", [pkg], kind="requirements", compiled=True), rows, targets)
    assert [b.name for b in plan.allowed] == ["halfmissing"]
    assert [(b.name, b.on) for b in plan.missing] == [("halfmissing", [targets[1]])]
    assert plan.complete


def test_an_ignored_package_still_counts(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--ignore", "sdistonly")
    assert 'no-binary-package = ["sdistonly"]' in out


def test_settings_go_where_uv_reads_them(capsys, tmp_path):
    """A uv.toml beside the lock wins over pyproject.toml, so the keys go there (with no table)."""
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    (tmp_path / "uv.toml").write_text("# uv settings\n", encoding="utf-8")
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert "add these keys to uv.toml:\n\n  no-build = true\n" in out


@pytest.mark.parametrize("relative", [False, True])
def test_a_parent_folders_settings_file_is_named_and_flagged(capsys, monkeypatch, tmp_path, relative):
    """Also for `wheelgap lockdown uv.lock` run in the project, whose Path("uv.lock").parent has no parents."""
    (tmp_path / "uv.toml").write_text("# shared uv settings\n", encoding="utf-8")
    project = tmp_path / "app"
    project.mkdir()
    lock = _uv_project(project, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    if relative:
        monkeypatch.chdir(project)
        lock = "uv.lock"
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json")
    data = json.loads(out)["lockdown"]
    assert (data["file"], data["table"], data["shared"]) == (str(tmp_path.resolve() / "uv.toml"), None, True)


def test_a_parent_folders_build_setting_is_refused_from_a_relative_path(capsys, monkeypatch, tmp_path):
    (tmp_path / "uv.toml").write_text("no-build = false\n", encoding="utf-8")
    project = tmp_path / "app"
    project.mkdir()
    _uv_project(project, _app())
    monkeypatch.chdir(project)
    code, _, err = run(capsys, "lockdown", "uv.lock", *LINUX_WIN, "--offline")
    assert code == 2 and "uv.toml sets no-build" in err


def test_a_source_tree_sharing_a_name_with_an_index_package_with_wheels_is_split(capsys, tmp_path):
    """uv's settings go by name: letting the git one build would take the index one's wheels away everywhere."""
    lock = _uv_project(
        tmp_path,
        _app("dup"),
        _pkg("dup", "1.0", source=GIT.replace("gitdep", "dup")),
        _pkg("dup", "2.0", wheels=["dup-2.0-py3-none-any.whl"]),
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 1
    assert "built from its git source, and the index's dup has wheels" in out
    assert _settings(out) == "no-build = true"


def test_json_matches_the_schema(capsys, tmp_path):
    lock = _uv_project(
        tmp_path,
        _app("sdistonly", "fastlib", "gitdep"),
        _pkg("sdistonly", "1.0"),
        FASTLIB,
        _pkg("gitdep", "0.1", source=GIT),
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    assert code == 1
    assert data["lockdown"] == {
        "complete": False,
        "installer": "uv",
        "file": "pyproject.toml",
        "table": "[tool.uv]",
        "shared": False,
        "settings": 'no-build = true\nno-binary-package = ["gitdep", "sdistonly"]\n',
        "targets": ["linux-x86_64", "win-amd64"],
        "allowed": [
            {"name": "gitdep", "version": "0.1", "source": "git"},
            {"name": "sdistonly", "version": "1.0", "builds_on": ["linux-x86_64", "win-amd64"]},
        ],
        "split": [
            {
                "name": "fastlib",
                "version": "2.0",
                "builds_on": ["win-amd64"],
                "wheel_on": ["linux-x86_64"],
                "fix": None,
            }
        ],
        "unknown": [],
        "missing": [],
        "direct": [],
        "uncovered": None,
        "narrowed": False,
    }


def test_a_narrowed_selection_says_so(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--no-dev")
    assert "These cover the extras and groups this run checked." in out


def _halfwheel(monkeypatch):
    # 1.0 has a Linux wheel only; 1.1 adds Windows on ARM.
    monkeypatch.setitem(
        FAKE_INDEX,
        "halfwheel",
        {
            "1.0": ["halfwheel-1.0-cp314-cp314t-manylinux_2_17_x86_64.whl", "halfwheel-1.0.tar.gz"],
            "1.1": [
                "halfwheel-1.1-cp314-cp314t-manylinux_2_17_x86_64.whl",
                "halfwheel-1.1-cp314-cp314t-win_arm64.whl",
                "halfwheel-1.1.tar.gz",
            ],
        },
    )


def test_requirements_get_only_binary_first_and_the_way_out(capsys, fake_pypi, gap_wheels, monkeypatch, tmp_path):
    _halfwheel(monkeypatch)
    reqs = tmp_path / "requirements.txt"
    reqs.write_text(
        "halfwheel==1.0\nnowheels==0.9\n-e ./vendored\n./dist/local-1.0-py3-none-any.whl\n", encoding="utf-8"
    )
    code, out, _ = run(capsys, "lockdown", str(reqs), "-p", "3.14t", "-t", "linux-x86_64,win-arm64")
    assert code == 1
    assert "halfwheel 1.0  builds on win-arm64, a wheel elsewhere → upgrade to 1.1\n" in out
    # pip drops a --no-binary that comes before --only-binary :all:, so the order is part of the answer.
    assert (
        "add these lines to requirements.txt, in this order:\n\n  --only-binary :all:\n  --no-binary nowheels\n\n"
        in out
    )
    # The wheel on a path is no build, so only the -e line is named.
    assert "whatever --only-binary says, and what it installs in turn isn't checked here: ./vendored." in out


def test_requirements_without_their_dependencies_are_incomplete(capsys, fake_pypi, gap_wheels, tmp_path):
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("nowheels==0.9\n", encoding="utf-8")
    code, out, _ = run(capsys, "lockdown", str(reqs), "-p", "3.14t", "-t", "linux-x86_64")
    assert code == 1
    assert "! Not complete: only the requirements in the file were checked, not what they install in turn" in out


@pytest.mark.parametrize(
    "inputs,text,uv_settings,message",
    [
        (["uvproj/uv.lock", "uvproj/uv.lock"], None, None, "writes the settings for one input, not 2"),
        (["poetryproj"], None, None, "for a project's uv.lock or a requirements file, not poetry.lock"),
        ([], "--only-binary :all:\nfixme==1.0\n", None, "it has --only-binary or --no-binary lines"),
        # Turned off explicitly, or naming only a package not in the lock: still settings the new keys would clash with.
        ([], None, "[tool.uv]\nno-build = false\n", "pyproject.toml sets no-build"),
        ([], None, '[tool.uv]\nno-binary-package = ["elsewhere"]\n', "pyproject.toml sets no-binary-package"),
    ],
)
def test_refuses_inputs_it_cant_write_settings_for(
    capsys, fixtures, fake_pypi, tmp_path, inputs, text, uv_settings, message
):
    if text is not None:
        reqs = tmp_path / "requirements.txt"
        reqs.write_text(text, encoding="utf-8")
        inputs = [str(reqs)]
    elif uv_settings is not None:
        lock = _uv_project(tmp_path, _app())
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(pyproject.read_text(encoding="utf-8") + uv_settings, encoding="utf-8")
        inputs = [lock]
    else:
        inputs = [str(fixtures / i) for i in inputs]
    code, out, err = run(capsys, "lockdown", *inputs, *LINUX_WIN)
    assert code == 2 and out == ""
    assert message in err


@pytest.mark.parametrize(
    "flag,message",
    [
        ("--markdown", "--lockdown has text and --json output, not --markdown"),
        ("--print-gap-wheel-snippet", "--lockdown and --print-gap-wheel-snippet each print their own settings"),
    ],
)
def test_refuses_other_outputs(capsys, tmp_path, flag, message):
    with pytest.raises(SystemExit) as e:
        run(capsys, "lockdown", _uv_project(tmp_path, _app()), flag, "--fix")
    assert e.value.code == 2
    assert message in capsys.readouterr().err


def test_with_deps_a_direct_requirement_still_leaves_the_plan_incomplete():
    targets = build_targets(["3.13"], ["linux-x86_64"])
    known, local = Package("known", "1.0"), Package("./vendored", None, skip="editable")
    rows = [Row(known, {targets[0]: Status.SOURCE})]
    source = Source("requirements.txt", [known, local], kind="requirements", deps_paths={})
    plan = lockdown.plan(source, rows, targets)
    assert plan.uncovered == "what the path, URL and -e requirements install in turn wasn't checked"
    assert not plan.complete


def test_an_unknown_package_makes_the_plan_incomplete():
    targets = build_targets(["3.13"], ["linux-x86_64"])
    known, lost = Package("known", "1.0"), Package("lost", "1.0")
    rows = [Row(known, {targets[0]: Status.SOURCE}), Row(lost, {targets[0]: Status.UNKNOWN})]
    plan = lockdown.plan(Source("requirements.txt", [known, lost], kind="requirements", compiled=True), rows, targets)
    assert not plan.complete
    assert plan.unknown == ["lost"]
    assert plan.settings() == ["--only-binary :all:", "--no-binary known"]


def test_with_the_settings_in_the_check_is_a_gate(capsys, tmp_path):
    """--fail-on missing passes on the packages the settings let build and fails on a new one that would build."""
    lock = _uv_project(tmp_path, _app("allowed", "newcomer"), _pkg("allowed", "1.0"), _pkg("newcomer", "1.0"))
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    settings = _settings(out)
    assert settings == 'no-build = true\nno-binary-package = ["allowed", "newcomer"]'
    pyproject = tmp_path / "pyproject.toml"
    base = pyproject.read_text(encoding="utf-8") + "[tool.uv]\n"
    pyproject.write_text(base + settings + "\n", encoding="utf-8")
    assert run(capsys, lock, *LINUX_WIN, "--offline", "-q", "--fail-on", "missing")[0] == 0
    # A dependency added later that would need a build: uv refuses it, and so does the gate.
    pyproject.write_text(base + settings.replace(', "newcomer"', "") + "\n", encoding="utf-8")
    code, out, _ = run(capsys, lock, *LINUX_WIN, "--offline", "-q", "--fail-on", "missing")
    assert code == 1 and "1 will build from source, 1 can't install at all" in out
    # And --lockdown won't plan over settings that are already there.
    code, _, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 2 and "pyproject.toml sets no-build, no-binary-package" in err


def test_a_held_upgrade_names_the_packages_upgraded_with_it():
    # #687: a uv.lock gap held back by parentpkg is upgraded with it, so the way out says so, as --fix's command does.
    target = build_targets(["3.13"], ["win-arm64"])[0]
    child = Package("childpkg", "1.0")
    row = Row(child, {target: Status.SOURCE})
    source = Source("uv.lock", [child], kind="uv")
    held = fix.Cell(row, target, source, fix.UPGRADE, version="2.0", held=(("parentpkg", "childpkg==1.0"),))
    assert lockdown._fix_text([held], False) == "upgrade to 2.0 with parentpkg"
    assert lockdown._fix_text([fix.Cell(row, target, source, fix.UPGRADE, version="2.0")], False) == "upgrade to 2.0"


@pytest.mark.parametrize(
    "fmt,first,second,where",
    [
        ("env", "UV_NO_BUILD=1", "UV_NO_BINARY_PACKAGE=gitdep sdistonly", "in a CI job's environment"),
        (
            "dockerfile",
            "ENV UV_NO_BUILD=1",
            'ENV UV_NO_BINARY_PACKAGE="gitdep sdistonly"',
            "in a Dockerfile",
        ),
    ],
)
def test_the_plan_as_uv_environment_variables(capsys, tmp_path, fmt, first, second, where):
    lock = _uv_project(
        tmp_path, _app("sdistonly", "gitdep"), _pkg("sdistonly", "1.0"), _pkg("gitdep", "0.1", source=GIT)
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", fmt)
    assert code == 0
    assert f"To stop every other package from building, set these environment variables {where}:" in out
    assert f"  {first}\n  {second}\n" in out
    assert "no-build = true" not in out and "no-binary-package =" not in out
    assert "A package in UV_NO_BINARY_PACKAGE still builds" in out
    # The rest of the plan is the same: the env form only swaps the settings block.
    assert "sdistonly 1.0  builds on every target → allowed below" in out
    # wheelgap can't see environment variables, so it doesn't promise the --fail-on missing gate.
    assert "is the gate" not in out
    assert "wheelgap reads build settings from the project's files, not the environment" in out


def test_env_format_with_nothing_to_allow(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", "env")
    assert code == 0
    assert _settings(out) == "UV_NO_BUILD=1"
    assert "UV_NO_BINARY_PACKAGE" not in out


def test_env_format_in_json(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", "dockerfile", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    assert code == 0
    assert data["lockdown"]["format"] == "dockerfile"
    assert data["lockdown"]["settings"] == 'ENV UV_NO_BUILD=1\nENV UV_NO_BINARY_PACKAGE="sdistonly"\n'


@pytest.mark.parametrize("fmt", ["env", "dockerfile"])
def test_env_format_refuses_requirements(capsys, fake_pypi, tmp_path, fmt):
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("sdistonly==1.0\n", encoding="utf-8")
    code, out, err = run(capsys, "lockdown", str(reqs), *LINUX_WIN, "--lockdown-format", fmt)
    assert code == 2 and out == ""
    assert fake_pypi == []  # refused before any lookup
    assert f"--lockdown-format {fmt} writes uv's environment variables, so it takes a uv.lock, not" in err
    assert "requirements.txt" in err


def test_lockdown_format_needs_lockdown(capsys, tmp_path):
    with pytest.raises(SystemExit) as e:
        run(capsys, _uv_project(tmp_path, _app()), "--lockdown-format", "env")
    assert e.value.code == 2
    assert "--lockdown-format needs --lockdown" in capsys.readouterr().err


def test_env_format_with_a_parent_folders_settings_file(capsys, tmp_path):
    (tmp_path / "uv.toml").write_text("# shared uv settings\n", encoding="utf-8")
    project = tmp_path / "app"
    project.mkdir()
    lock = _uv_project(project, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", "env")
    assert code == 0
    assert "UV_NO_BINARY_PACKAGE=sdistonly\n" in out
    # The settings-file warning is skipped, but the gate line still says the file is shared.
    assert "! uv reads this project's settings from" not in out
    assert "a parent folder's file, so they'd apply to every project under it too" in out
    assert "a later `uvx` or `uv tool install` that needs a build fails too" in out


def test_env_format_in_json_unquoted(capsys, tmp_path):
    lock = _uv_project(
        tmp_path, _app("sdistonly", "gitdep"), _pkg("sdistonly", "1.0"), _pkg("gitdep", "0.1", source=GIT)
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", "env", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    assert code == 0
    assert data["lockdown"]["format"] == "env"
    assert data["lockdown"]["settings"] == "UV_NO_BUILD=1\nUV_NO_BINARY_PACKAGE=gitdep sdistonly\n"


def test_lockdown_notes_never_name_fix(capsys, fake_pypi, gap_wheels, tmp_path):
    """#930: lockdown turns --fix on itself, so its notes mustn't name a flag the user never passed, and "nothing on
    the gap wheel list fits" isn't printed: the plan already gives each package's way out."""
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN)
    assert code == 0
    assert _settings(out) == 'no-build = true\nno-binary-package = ["sdistonly"]'
    assert "--fix" not in err
    assert "gap wheel list" not in err


def test_a_split_package_without_a_gap_wheel_gets_no_list_note(capsys, fake_pypi, gap_wheels, monkeypatch, tmp_path):
    _halfwheel(monkeypatch)  # 1.0: a Linux wheel only, so it builds on win-arm64 and splits
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("halfwheel==1.0\n", encoding="utf-8")
    code, out, err = run(capsys, "lockdown", str(reqs), "-p", "3.14t", "-t", "linux-x86_64,win-arm64")
    assert code == 1
    assert gap_wheels.calls == 1  # still looked up: a gap wheel would be its way out
    assert "--fix" not in err
    assert "no wheel on the gap wheel list" not in err


def test_lockdown_json_keeps_the_gap_wheel_fix_of_an_allowed_package(
    capsys, fake_pypi, gap_wheels, monkeypatch, tmp_path
):
    """Every gap is still looked up under lockdown: --json's fix for a package the settings allow to build keeps the
    gap wheel that fills it, as it did before #930 quieted the notes."""
    monkeypatch.setitem(FAKE_INDEX, "sdistonly", {"1.0": ["sdistonly-1.0.tar.gz"]})  # no newer release to upgrade to
    gap_wheels.add("sdistonly", "1.0", "sdistonly-1.0-cp313-cp313-win_amd64.whl")
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--json")
    data = json.loads(out)
    (row,) = [p for p in data["packages"] if p["name"] == "sdistonly"]
    assert row["fix"]["win-amd64"]["kind"] == "gap_wheel"
    assert data["fix_summary"]["gap_wheel"] == 1
    assert "--fix" not in err


@pytest.mark.parametrize("local_uv", [False, True])
def test_write_preserves_bytes_and_prefers_uv_toml(capsys, fake_pypi, tmp_path, local_uv):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    pyproject = tmp_path / "pyproject.toml"
    uv_file = tmp_path / "uv.toml"
    # A setting in the shadowed [tool.uv] table doesn't count and must not be changed.
    original_py = pyproject.read_bytes() + b"\n[tool.uv] # configuration\ncompile-bytecode = true\n"
    if local_uv:
        original_py += b"no-build = false\n"
    pyproject.write_bytes(original_py)
    original_uv = (
        b'# uv configuration\ncompile-bytecode = false\n\n[[index]]\nname = "pypi"\nurl = "https://pypi.org/simple"\n'
    )
    if local_uv:
        uv_file.write_bytes(original_uv)
    before_lock = (tmp_path / "uv.lock").read_bytes()
    code, preview, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--json")
    assert code == 0
    assert pyproject.read_bytes() == original_py
    if local_uv:
        assert uv_file.read_bytes() == original_uv
    else:
        assert not uv_file.exists()

    code, written, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--json", "--write")
    settings = b'no-build = true\nno-binary-package = ["sdistonly"]\n'
    assert code == 0 and written == preview
    if local_uv:
        assert f"wrote no-build, no-binary-package to {uv_file}" in err
        assert uv_file.read_bytes() == settings + original_uv
        assert pyproject.read_bytes() == original_py
    else:
        assert f"wrote no-build, no-binary-package to {pyproject} ([tool.uv])" in err
        assert pyproject.read_bytes() == original_py.replace(b"compile-bytecode", settings + b"compile-bytecode")
        assert not uv_file.exists()
    assert (tmp_path / "uv.lock").read_bytes() == before_lock

    chosen = uv_file if local_uv else pyproject
    after = chosen.read_bytes()
    code, _, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--write", "--exit-zero")
    assert code == 2 and f"{chosen} sets no-build, no-binary-package" in err
    assert after == chosen.read_bytes()


@pytest.mark.parametrize(
    "layout",
    [
        b"",
        b'\n[tool . "uv"] # last line has no newline',
        b'\n[tool.uv.sources]\ndep = { path = "../dep" }\n',
        b"\n[tool]\nuv.compile-bytecode = true\n",
    ],
)
def test_write_handles_table_layouts_without_reserializing(capsys, fake_pypi, tmp_path, layout):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    pyproject = tmp_path / "pyproject.toml"
    # A line that only LOOKS like a table header is unsafe to edit, even with no existing explicit table.
    project = pyproject.read_bytes() + b'''description = """A string\n[tool.uv]\nnot a table"""\n'''
    original = BOM_UTF8 + (project + layout).replace(b"\n", b"\r\n")
    pyproject.write_bytes(original)
    pyproject.chmod(0o640)
    mode = stat.S_IMODE(pyproject.stat().st_mode)

    code, out, _ = run(capsys, lock, *LINUX_WIN, "--lockdown", "--write")
    assert code == 0 and f"Wrote these uv settings to {pyproject} ([tool.uv]):" in out
    after = pyproject.read_bytes()
    assert after.startswith(BOM_UTF8)
    assert b"\n" not in after.replace(b"\r\n", b"")
    expected = tomllib.loads(original.decode("utf-8-sig"))
    expected.setdefault("tool", {}).setdefault("uv", {})["no-build"] = True
    assert tomllib.loads(after.decode("utf-8-sig")) == expected
    assert stat.S_IMODE(pyproject.stat().st_mode) == mode
    assert b'description = """A string\r\n[tool.uv]\r\nnot a table"""\r\n' in after
    assert b"no-binary-package" not in after


@pytest.mark.parametrize(
    "case,expected",
    [
        ("inherited", "won't change or hide inherited uv settings"),
        ("existing", "sets no-build"),
        ("offline", "can't be used with --offline"),
        ("configured-offline", "can't be used with offline = true"),
        ("selection", "only selected extras or groups were checked"),
        ("split", "the lockdown plan is incomplete"),
        ("missing", "packages are missing on a checked target"),
        ("pip", "takes a project's uv.lock, not a requirements file"),
        ("inline", "can't safely edit this TOML layout"),
        ("no-config", "needs an existing, regular project settings file"),
        ("read-only", "won't replace a read-only settings file"),
        ("hard-link", "other hard links to it"),
        ("empty", "has no packages to plan for"),
    ],
)
def test_write_refusals_leave_files_unchanged(capsys, fake_pypi, tmp_path, case, expected):
    project = tmp_path / "app"
    project.mkdir()
    wheel = ("fastlib-2.0-cp313-cp313-manylinux_2_17_x86_64.whl",)
    lock = _uv_project(project, _app("fastlib"), _pkg("fastlib", "2.0", sdist=case != "missing", wheels=wheel))
    if case == "empty":
        lock = _uv_project(project)
    pyproject = project / "pyproject.toml"
    options = ["-p", "3.13", "-t", "linux-x86_64" if case not in ("split", "missing") else "linux-x86_64,win-amd64"]
    if case == "inherited":
        (tmp_path / "uv.toml").write_bytes(b"# shared configuration\ncompile-bytecode = true\n")
    if case == "existing":
        pyproject.write_bytes(pyproject.read_bytes() + b"\n[tool.uv]\nno-build = false\n")
    if case == "offline":
        options.append("--offline")
    if case == "configured-offline":
        pyproject.write_bytes(pyproject.read_bytes() + b"\n[tool.wheelgap]\noffline = true\n")
    if case == "selection":
        options.append("--no-dev")
    if case == "pip":
        reqs = project / "requirements.txt"
        reqs.write_bytes(b"fastlib==2.0\n")
        lock = str(reqs)
    if case == "inline":
        pyproject.write_bytes(b"tool = { uv = { compile-bytecode = true } }\n" + pyproject.read_bytes())
    if case == "no-config":
        pyproject.unlink()
    if case == "read-only":
        pyproject.chmod(0o444)
    if case == "hard-link":
        os.link(pyproject, tmp_path / "pyproject-link.toml")

    def files():
        return {file: file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()}

    before = files()
    code, out, err = run(capsys, "lockdown", lock, *options, "--write", "--exit-zero", "--json")
    assert code == 2 and expected in err
    assert expected in json.loads(out)["error"]["message"]
    assert files() == before


def test_write_failed_replace_is_atomic(capsys, fake_pypi, monkeypatch, tmp_path):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    pyproject = tmp_path / "pyproject.toml"
    original = pyproject.read_bytes()
    paths = set(tmp_path.iterdir())
    real_replace = lockdown.os.replace

    def fail_replace(src, dst):
        if dst != pyproject:
            return real_replace(src, dst)
        assert src.parent == dst.parent
        assert src.read_bytes().endswith(b"[tool.uv]\nno-build = true\n")
        assert dst.read_bytes() == original
        raise PermissionError("test replacement failure")

    monkeypatch.setattr(lockdown.os, "replace", fail_replace)
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--write")
    assert code == 2 and not out and "test replacement failure" in err
    assert pyproject.read_bytes() == original
    assert set(tmp_path.iterdir()) == paths


def test_write_wont_overwrite_edits_made_while_planning(capsys, fake_pypi, monkeypatch, tmp_path):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    pyproject = tmp_path / "pyproject.toml"
    user_edit = pyproject.read_bytes() + b"# edited while looking up packages\n"
    make_plan = lockdown.plan

    def plan_then_edit(*args):
        result = make_plan(*args)
        pyproject.write_bytes(user_edit)
        return result

    monkeypatch.setattr(lockdown, "plan", plan_then_edit)
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--write")
    assert code == 2 and not out and "uv settings changed while planning" in err
    assert pyproject.read_bytes() == user_edit


@pytest.mark.parametrize(
    "command,flags,message",
    [
        ([], [], "--write needs --lockdown"),
        (["lockdown"], ["--lockdown-format", "env"], "--write can't be used with --lockdown-format"),
        (["lockdown"], ["--suggest-targets", "."], "--write can't be used with --suggest-targets"),
    ],
)
def test_write_refuses_incompatible_cli_modes(capsys, tmp_path, command, flags, message):
    lock = _uv_project(tmp_path, _app())
    with pytest.raises(SystemExit) as error:
        run(capsys, *command, lock, "--write", *flags)
    assert error.value.code == 2 and message in capsys.readouterr().err
