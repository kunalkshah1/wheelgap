import http.client
import io
import json
import urllib.error
import urllib.request

import pytest
from conftest import FAKE_INDEX

import wheelgap
from wheelgap import Status, cache, pypi
from wheelgap.check import RANGE_NEWEST_REASON, check, explain, explain_lines
from wheelgap.cli import main
from wheelgap.pyodide import PyodideLockError, load_pyodide_lock
from wheelgap.sources import Package, Source, SourceError, load_inputs
from wheelgap.targets import Target


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize(
    "candidate,spec,metadata,reason,expected",
    [
        (
            "2.0",
            ">=1",
            {"requires_python": ">=3.8,<3.12"},
            "uv may install uvrange 2.0",
            None,
        ),
        (
            "2.0rc1",
            ">=1,<=2.0rc1",
            {},
            "specifier explicitly names a pre-release",
            None,
        ),
        (
            "2.0rc1",
            ">=1",
            {},
            None,
            "1.0",
        ),
        (
            "2.0",
            ">=1",
            {"requires_python": ">=3.8,!=3.12.*"},
            None,
            "2.0",
        ),
        (
            "2.0",
            ">=1",
            {"requires_python": "invalid"},
            "invalid Requires-Python metadata",
            None,
        ),
        (
            "2.0",
            ">=1",
            {"requires_python": ">=3.8"},
            None,
            "2.0",
        ),
        (
            "2.0",
            ">=1",
            {"requires_python": ">=3.14"},
            None,
            "1.0",
        ),
        (
            "3.0rc1",
            ">=1,<2",
            {},
            None,
            "1.0",
        ),
        (
            "3.0",
            ">=1,<2",
            {"requires_python": "<3.12"},
            None,
            "1.0",
        ),
        (
            "2.0",
            ">=1",
            {"requires_python": "<3.12", "yanked": True},
            None,
            "1.0",
        ),
        (
            "2.0rc1",
            ">=1",
            {"yanked": True},
            None,
            "1.0",
        ),
    ],
)
def test_uv_range_metadata(fake_pypi, fake_simple, monkeypatch, simple, candidate, spec, metadata, reason, expected):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvrange",
        {
            "1.0": [
                {
                    "filename": "uvrange-1.0-py3-none-any.whl",
                    "requires_python": None,
                }
            ],
            candidate: [
                {
                    "filename": f"uvrange-{candidate}-py3-none-any.whl",
                    **metadata,
                }
            ],
        },
    )

    pip_pkg = Package("uvrange", None, spec=spec)
    uv_pkg = Package("uvrange", None, spec=spec, uv_resolution=True)

    options = {"simple_index": "https://private.example/simple"} if simple else {}

    pypi.fill_all([pip_pkg, uv_pkg], python="3.13", **options)

    assert pip_pkg.error is None

    if reason is not None:
        assert uv_pkg.error is not None
        assert f"uv pip install: uvrange{spec}:" in uv_pkg.error
        assert reason in uv_pkg.error
        assert uv_pkg.version is None
        assert uv_pkg.files is None

        if reason == "uv may install uvrange 2.0":
            assert "pip would install 1.0" in uv_pkg.error
            assert "Requires-Python" in uv_pkg.error
            assert "3.13" in uv_pkg.error

    else:
        assert uv_pkg.error is None
        assert uv_pkg.version == pip_pkg.version == expected
        assert uv_pkg.files == pip_pkg.files


@pytest.mark.parametrize("simple", [False, True])
def test_uv_range_refuses_missing_selected_python_metadata(fake_pypi, fake_simple, monkeypatch, simple):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvmissing",
        {
            "1.0": [
                {
                    "filename": "uvmissing-1.0-py3-none-any.whl",
                    "requires_python": ">=3.8",
                }
            ],
            "2.0": [
                {
                    "filename": "uvmissing-2.0-py3-none-any.whl",
                }
            ],
        },
    )

    pkg = Package(
        "uvmissing",
        None,
        spec=">=1",
        uv_resolution=True,
    )

    options = {"simple_index": "https://private.example/simple"} if simple else {}

    pypi.fill_all([pkg], python="3.13", **options)

    assert pkg.error is not None
    assert "Requires-Python" in pkg.error
    assert "missing" in pkg.error.lower()
    assert pkg.version is None
    assert pkg.files is None


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize(
    "releases,expected_pip,expected_uv",
    [
        # Both installers accept the newest release despite its upper bound.
        (
            [
                ("1.0", ">=3.8"),
                ("2.0", ">=3.8,<3.15"),
            ],
            "2.0",
            "2.0",
        ),
        # An older release's upper bound doesn't affect either selection.
        (
            [
                ("1.0", ">=3.8,<3.12"),
                ("2.0", ">=3.8"),
            ],
            "2.0",
            "2.0",
        ),
        # pip skips the newest release, while uv ignores its upper bound.
        (
            [
                ("1.0", ">=3.8"),
                ("2.0", ">=3.8,<3.12"),
            ],
            "1.0",
            None,
        ),
        # An available pre-release is harmless if both pick a stable release.
        (
            [
                ("1.0", ">=3.8"),
                ("2.0", ">=3.8"),
                ("3.0rc1", ">=3.8"),
            ],
            "2.0",
            "2.0",
        ),
    ],
    ids=[
        "compatible-upper-bound",
        "older-upper-bound",
        "different-python-selection",
        "unselected-prerelease",
    ],
)
def test_uv_range_compares_release_selections(
    fake_pypi, fake_simple, monkeypatch, simple, releases, expected_pip, expected_uv
):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvcompare",
        {
            version: [
                {
                    "filename": f"uvcompare-{version}-py3-none-any.whl",
                    "requires_python": requires,
                }
            ]
            for version, requires in releases
        },
    )

    pip_pkg = Package("uvcompare", None, spec=">=1")
    uv_pkg = Package("uvcompare", None, spec=">=1", uv_resolution=True)

    options = {"simple_index": "https://private.example/simple"} if simple else {}

    pypi.fill_all([pip_pkg, uv_pkg], python="3.13", **options)

    assert pip_pkg.error is None
    assert pip_pkg.version == expected_pip

    if expected_uv is None:
        assert uv_pkg.error is not None
        assert "Requires-Python" in uv_pkg.error
        assert "uv may install uvcompare 2.0" in uv_pkg.error
        assert "pip would install 1.0" in uv_pkg.error
        assert "3.13" in uv_pkg.error
        assert uv_pkg.version is None
        assert uv_pkg.files is None
    else:
        assert uv_pkg.error is None
        assert uv_pkg.version == expected_uv
        assert uv_pkg.files == pip_pkg.files


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize("sdist", [False, True])
def test_uv_range_passes_over_a_release_with_no_file_for_the_python(fake_pypi, fake_simple, monkeypatch, simple, sdist):
    # uv ignores 2.0's upper bound on 3.13, but 2.0 only has cp312 wheels: uv can't install it and takes 1.0, as pip
    # does. With an sdist uv could build 2.0, so the picks may differ.
    newest = [{"filename": "uvskip-2.0-cp312-cp312-manylinux_2_17_x86_64.whl", "requires_python": "<3.13"}]
    if sdist:
        newest.append({"filename": "uvskip-2.0.tar.gz", "requires_python": "<3.13"})
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvskip",
        {"1.0": [{"filename": "uvskip-1.0-py3-none-any.whl", "requires_python": None}], "2.0": newest},
    )
    options = {"simple_index": "https://private.example/simple"} if simple else {}
    pip_pkg = Package("uvskip", None, spec=">=1")
    uv_pkg = Package("uvskip", None, spec=">=1", uv_resolution=True)

    pypi.fill_all([pip_pkg, uv_pkg], python="3.13", **options)

    assert pip_pkg.error is None and pip_pkg.version == "1.0"
    if sdist:
        assert uv_pkg.error == (
            "uv pip install: uvskip>=1: Requires-Python: uv may install uvskip 2.0, whose Requires-Python leaves out "
            "3.13; pip would install 1.0"
        )
        assert uv_pkg.version is None
    else:
        assert uv_pkg.error is None
        assert uv_pkg.version == "1.0"
        assert uv_pkg.files == pip_pkg.files == ["uvskip-1.0-py3-none-any.whl"]


@pytest.mark.parametrize("simple", [False, True])
def test_uv_range_checks_metadata_only_from_pips_pick_up(fake_pypi, fake_simple, monkeypatch, simple):
    # 1.0's Requires-Python doesn't parse, but both installers pick 2.0: it can't change the answer.
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvoldmeta",
        {
            "1.0": [{"filename": "uvoldmeta-1.0-py3-none-any.whl", "requires_python": ">=3.6.*"}],
            "2.0": [{"filename": "uvoldmeta-2.0-py3-none-any.whl", "requires_python": ">=3.8"}],
        },
    )
    options = {"simple_index": "https://private.example/simple"} if simple else {}
    pip_pkg = Package("uvoldmeta", None, spec=">=1")
    uv_pkg = Package("uvoldmeta", None, spec=">=1", uv_resolution=True)

    pypi.fill_all([pip_pkg, uv_pkg], python="3.13", **options)

    assert pip_pkg.error is None and uv_pkg.error is None
    assert uv_pkg.version == pip_pkg.version == "2.0"
    assert uv_pkg.files == pip_pkg.files == ["uvoldmeta-2.0-py3-none-any.whl"]


@pytest.mark.parametrize("simple", [False, True])
def test_uv_bare_name_resolves_per_python(fake_pypi, fake_simple, simple):
    options = {"simple_index": "https://private.example/simple"} if simple else {}

    pip_pkg = Package("pythonranged", None)
    uv_pkg = Package("pythonranged", None, uv_resolution=True)
    uv_multi = Package("pythonranged", None, uv_resolution=True)

    pypi.fill_all([pip_pkg, uv_pkg], python="3.9", **options)
    pypi.fill_all([uv_multi], pythons=("3.9", "3.13"), **options)

    assert pip_pkg.error is None
    assert pip_pkg.version == "2.0"

    assert uv_pkg.error is None
    assert uv_pkg.version == "1.0"
    assert uv_pkg.files == ["pythonranged-1.0-py3-none-any.whl"]

    assert set(uv_multi.resolutions) == {"3.9", "3.13"}

    older = uv_multi.resolutions["3.9"]
    newer = uv_multi.resolutions["3.13"]

    assert older.error is None
    assert older.version == "1.0"
    assert older.files == ["pythonranged-1.0-py3-none-any.whl"]

    assert newer.error is None
    assert newer.version == "2.0"
    assert newer.files == ["pythonranged-2.0-py3-none-any.whl"]


@pytest.mark.parametrize("simple", [False, True])
def test_uv_range_newest_without_a_file_is_unknown_per_target(fake_pypi, fake_simple, monkeypatch, simple):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvfiles",
        {
            "1.0": [{"filename": "uvfiles-1.0-cp313-cp313-macosx_14_0_x86_64.whl", "requires_python": None}],
            "2.0": [{"filename": "uvfiles-2.0-cp313-cp313-manylinux_2_17_x86_64.whl", "requires_python": None}],
        },
    )
    options = {"simple_index": "https://private.example/simple"} if simple else {}
    uv_pkg = Package("uvfiles", None, spec=">=1", uv_resolution=True)
    pip_pkg = Package("uvfiles", None, spec=">=1")
    linux, macos, windows = (Target(3, 13, False, p) for p in ("linux-x86_64", "macos-x86_64", "win-amd64"))

    pypi.fill_all([uv_pkg, pip_pkg], python="3.13", **options)
    assert uv_pkg.version == pip_pkg.version == "2.0"
    uv_row, pip_row = check([Source("uv", [uv_pkg]), Source("pip", [pip_pkg])], [linux, macos, windows])

    # As for a pip line (#929): 2.0 installs on Linux; on macOS uv falls back to 1.0, which has a wheel there; no
    # release in the range has a file for Windows, so the install fails there. No package-wide refusal.
    for pkg, row in ((uv_pkg, uv_row), (pip_pkg, pip_row)):
        assert pkg.error is None
        assert row.results == {linux: Status.WHEEL, macos: Status.UNKNOWN, windows: Status.MISSING}
        assert row.unknown_reasons[macos] == RANGE_NEWEST_REASON


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize("only_binary", [False, True])
def test_uv_range_sdist_installability(fake_pypi, fake_simple, monkeypatch, simple, only_binary):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvsdist",
        {
            "1.0": [
                {
                    "filename": "uvsdist-1.0-py3-none-any.whl",
                    "requires_python": None,
                }
            ],
            "2.0": [
                {
                    "filename": "uvsdist-2.0.tar.gz",
                    "requires_python": None,
                }
            ],
        },
    )

    options = {"simple_index": "https://private.example/simple"} if simple else {}

    pkg = Package(
        "uvsdist",
        None,
        spec=">=1",
        uv_resolution=True,
        only_binary=only_binary,
    )

    target = Target(3, 13, False, "linux-x86_64")

    pypi.fill_all([pkg], python="3.13", **options)

    assert pkg.version == "2.0"

    (row,) = check([Source("uv", [pkg])], [target])

    assert pkg.error is None
    if only_binary:
        # 2.0 has nothing uv takes under --only-binary, and 1.0 has a wheel: uv may install that.
        assert row.results[target] is Status.UNKNOWN
        assert row.unknown_reasons[target] == RANGE_NEWEST_REASON
    else:
        assert row.results[target] is Status.SOURCE


@pytest.mark.parametrize("simple", [False, True])
def test_uv_exact_pin_preserves_missing_status(fake_pypi, fake_simple, monkeypatch, simple):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvpin",
        {
            "2.0": [
                {
                    "filename": "uvpin-2.0-cp313-cp313-manylinux_2_17_x86_64.whl",
                    "requires_python": None,
                }
            ],
        },
    )

    options = {"simple_index": "https://private.example/simple"} if simple else {}
    pkg = Package("uvpin", "2.0", uv_resolution=True)
    targets = [
        Target(3, 13, False, "linux-x86_64"),
        Target(3, 13, False, "macos-x86_64"),
    ]

    pypi.fill_all([pkg], python="3.13", **options)
    (row,) = check([Source("uv", [pkg])], targets)

    assert pkg.error is None
    assert row.results[targets[0]] is Status.WHEEL
    assert row.results[targets[1]] is Status.MISSING


@pytest.mark.parametrize("simple", [False, True])
def test_uv_range_fallback_is_per_python(fake_pypi, fake_simple, monkeypatch, simple):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvmulti",
        {
            "1.0": [{"filename": "uvmulti-1.0-py3-none-any.whl", "requires_python": None}],
            "2.0": [{"filename": "uvmulti-2.0-cp314-cp314-manylinux_2_17_x86_64.whl", "requires_python": ">=3.14"}],
        },
    )
    options = {"simple_index": "https://private.example/simple"} if simple else {}
    pkg = Package("uvmulti", None, spec=">=1", uv_resolution=True)
    targets = [
        Target(3, 13, False, "macos-x86_64"),
        Target(3, 14, False, "linux-x86_64"),
        Target(3, 14, False, "macos-x86_64"),
    ]

    pypi.fill_all([pkg], pythons=("3.13", "3.14"), **options)
    rows = check([Source("uv", [pkg])], targets)

    assert len(rows) == 2
    older = next(r for r in rows if r.package.version == "1.0")
    newer = next(r for r in rows if r.package.version == "2.0")
    assert older.package.error is None and newer.package.error is None
    assert older.results == {targets[0]: Status.WHEEL, targets[1]: Status.NOT_NEEDED, targets[2]: Status.NOT_NEEDED}
    # On 3.14 macOS 2.0 has no wheel, and 1.0's py3-none-any one would install.
    assert newer.results == {targets[0]: Status.NOT_NEEDED, targets[1]: Status.WHEEL, targets[2]: Status.UNKNOWN}
    assert newer.unknown_reasons[targets[2]] == RANGE_NEWEST_REASON


@pytest.mark.parametrize("simple", [False, True])
def test_uv_range_ignores_marker_excluded_targets(fake_pypi, fake_simple, monkeypatch, simple):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvmarker",
        {
            "1.0": [
                {
                    "filename": "uvmarker-1.0-cp313-cp313-manylinux_2_17_x86_64.whl",
                    "requires_python": None,
                }
            ],
        },
    )

    options = {"simple_index": "https://private.example/simple"} if simple else {}

    pkg = Package(
        "uvmarker",
        None,
        spec=">=1",
        uv_resolution=True,
        markers=["sys_platform == 'linux'"],
    )

    targets = [
        Target(3, 13, False, "linux-x86_64"),
        Target(3, 13, False, "macos-x86_64"),
    ]

    pypi.fill_all([pkg], python="3.13", **options)
    (row,) = check([Source("uv", [pkg])], targets)

    assert pkg.error is None
    assert row.results[targets[0]] is Status.WHEEL
    assert row.results[targets[1]] is Status.NOT_NEEDED


@pytest.mark.parametrize("simple", [False, True])
def test_uv_range_fallback_uses_uvs_requires_python_rule(fake_pypi, fake_simple, monkeypatch, simple):
    # On 3.13 pip leaves 1.0 out for its upper bound, uv only checks the lower one: uv installs 1.0 on aarch64.
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvfallpy",
        {
            "1.0": [{"filename": "uvfallpy-1.0-py3-none-any.whl", "requires_python": ">=3.8,<3.13"}],
            "2.0": [{"filename": "uvfallpy-2.0-cp313-cp313-manylinux_2_17_x86_64.whl", "requires_python": ">=3.10"}],
        },
    )
    options = {"simple_index": "https://private.example/simple"} if simple else {}
    uv_pkg = Package("uvfallpy", None, spec=">=1", uv_resolution=True)
    pip_pkg = Package("uvfallpy", None, spec=">=1")
    aarch64 = Target(3, 13, False, "linux-aarch64")

    pypi.fill_all([uv_pkg, pip_pkg], python="3.13", **options)
    assert uv_pkg.error is None and uv_pkg.version == pip_pkg.version == "2.0"
    assert uv_pkg.older_files == ["uvfallpy-1.0-py3-none-any.whl"]
    assert pip_pkg.older_files == []
    uv_row, pip_row = check([Source("uv", [uv_pkg]), Source("pip", [pip_pkg])], [aarch64])

    assert uv_row.results[aarch64] is Status.UNKNOWN
    assert uv_row.unknown_reasons[aarch64] == RANGE_NEWEST_REASON
    assert pip_row.results[aarch64] is Status.MISSING


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize("spec", [">=1.0rc1", ">=0.9"])
def test_uv_range_fallback_takes_prereleases_only_when_named(fake_pypi, fake_simple, monkeypatch, simple, spec):
    # uv's default pre-release policy: 1.0rc1 is a fallback only for a range that names a pre-release; pip keeps it
    # either way (it decides among the candidates that fit the target).
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvfallpre",
        {
            "1.0rc1": [{"filename": "uvfallpre-1.0rc1-py3-none-any.whl", "requires_python": None}],
            "2.0": [{"filename": "uvfallpre-2.0-cp313-cp313-manylinux_2_17_x86_64.whl", "requires_python": None}],
        },
    )
    uv_named = spec == ">=1.0rc1"
    aarch64 = Target(3, 13, False, "linux-aarch64")
    uv_pkg = Package("uvfallpre", None, spec=spec, uv_resolution=True)
    pip_pkg = Package("uvfallpre", None, spec=spec)

    for pkg, takes_pre in ((uv_pkg, uv_named), (pip_pkg, True)):
        assert pypi._fallback_prereleases(spec, None, pkg.uv_resolution) is takes_pre
    if uv_named:
        return  # a uv range naming a pre-release is refused before any fallback is looked at

    options = {"simple_index": "https://private.example/simple"} if simple else {}
    pypi.fill_all([uv_pkg, pip_pkg], python="3.13", **options)
    assert uv_pkg.error is None and uv_pkg.version == pip_pkg.version == "2.0"
    assert uv_pkg.older_files == []
    assert pip_pkg.older_files == ["uvfallpre-1.0rc1-py3-none-any.whl"]
    uv_row, pip_row = check([Source("uv", [uv_pkg]), Source("pip", [pip_pkg])], [aarch64])

    assert uv_row.results[aarch64] is Status.MISSING
    assert pip_row.results[aarch64] is Status.UNKNOWN


@pytest.mark.parametrize("simple", [False, True])
def test_uv_range_refuses_hash_constrained_selection(fake_pypi, fake_simple, monkeypatch, simple):
    monkeypatch.setitem(
        FAKE_INDEX,
        "uvhashedrange",
        {
            "1.0": [
                {
                    "filename": "uvhashedrange-1.0-py3-none-any.whl",
                    "requires_python": None,
                    "digests": {"sha256": "1" * 64},
                }
            ],
            "2.0": [
                {
                    "filename": "uvhashedrange-2.0-py3-none-any.whl",
                    "requires_python": None,
                    "digests": {"sha256": "2" * 64},
                }
            ],
        },
    )

    pkg = Package(
        "uvhashedrange",
        None,
        spec=">=1",
        uv_resolution=True,
        hashes=frozenset({"1" * 64}),
    )

    options = {"simple_index": "https://private.example/simple"} if simple else {}
    pypi.fill_all([pkg], python="3.13", **options)

    assert pkg.error is not None
    assert "hash" in pkg.error.lower()


def test_uv_range_requires_complete_release_list(monkeypatch):
    data = {
        "info": {"version": "2.0"},
        "urls": [{"filename": "uvincomplete-2.0-py3-none-any.whl"}],
    }

    def fetch_json(*args, **kwargs):
        return data

    monkeypatch.setattr(pypi, "fetch_json", fetch_json)

    pip_pkg = Package("uvincomplete", None, spec=">=1")
    uv_pkg = Package("uvincomplete", None, spec=">=1", uv_resolution=True)

    pypi.fill_all([pip_pkg, uv_pkg], python="3.13")

    assert pip_pkg.error is None
    assert pip_pkg.version == "2.0"

    assert uv_pkg.error == ("uv pip install: uvincomplete>=1: cannot check the range without a complete release list")
    assert uv_pkg.version is None
    assert uv_pkg.files is None


@pytest.mark.parametrize(
    "entries,reason",
    [
        (None, "incomplete release metadata"),
        ([{}], "incomplete release metadata"),
        (
            [
                {
                    "filename": "uvinvalid-2.0-py3-none-any.whl",
                    "requires_python": 313,
                }
            ],
            "invalid Requires-Python metadata for 2.0",
        ),
        (
            [
                {
                    "filename": "uvinvalid-2.0-py3-none-any.whl",
                    "requires_python": ">=3.13rc1",
                }
            ],
            "unsupported Requires-Python lower bound for 2.0",
        ),
    ],
)
def test_uv_range_refuses_unsupported_metadata(entries, reason):
    pkg = Package("uvinvalid", None, spec=">=1", uv_resolution=True)

    releases = {
        "1.0": [{"filename": "uvinvalid-1.0-py3-none-any.whl"}],
        "2.0": entries,
    }

    assert pypi._uv_range_refusal(pkg, releases, "requires_python") == (f"uv pip install: uvinvalid>=1: {reason}")


@pytest.mark.parametrize("python,expected", [("3.9", "1.0"), ("3.13", "2.0"), (None, "2.0")])
def test_range_requires_python(fake_pypi, python, expected):
    pkg = pypi.fill(Package("pythonranged", None, spec=">=1,<3"), python=python)
    assert pkg.error is None and pkg.version == expected
    assert pkg.files == [f"pythonranged-{expected}-py3-none-any.whl"]
    assert fake_pypi == ["https://pypi.org/pypi/pythonranged/json"]


@pytest.mark.parametrize("python,expected", [("3.9", "1.0"), ("3.13", "2.0"), ("3.13,3.13t", "2.0")])
def test_range_requires_python_cli(fake_pypi, capsys, tmp_path, monkeypatch, python, expected):
    monkeypatch.chdir(tmp_path)
    assert main(["pythonranged>=1,<3", "-p", python, "-t", "linux,windows", "--json"]) == 0
    output = capsys.readouterr()
    assert not output.err
    (package,) = json.loads(output.out)["packages"]
    assert package["version"] == expected
    assert set(package["results"].values()) == {"wheel"}


@pytest.mark.parametrize("python,expected", [("3.9", "1.0"), ("3.13", "2.0")])
def test_range_requires_python_lockfile_api(fake_pypi, tmp_path, python, expected):
    path = tmp_path / "requirements.txt"
    path.write_text("pythonranged>=1,<3\n", encoding="utf-8")
    targets = wheelgap.make_targets(python=python, platforms="linux,windows")
    (result,) = wheelgap.check_lockfile(path, targets)
    assert result.version == expected and result.ok
    assert fake_pypi == ["https://pypi.org/pypi/pythonranged/json"]


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize("python", ["3.9,3.13,3.13t", "3.13t,3.13,3.9"])
def test_range_multiple_pythons_cli(fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple, python):
    monkeypatch.chdir(tmp_path)
    args = ["--index-url", "https://private.example/simple"] if simple else []
    assert main(["pythonranged>=1,<3", "-p", python, "-t", "linux,windows", "--json", *args]) == 0
    rows = json.loads(capsys.readouterr().out)["packages"]
    assert len(rows) == 2
    assert {row["version"] for row in rows} == {"1.0", "2.0"}
    for row in rows:
        assert row["error"] is None
        for target, status in row["results"].items():
            chosen = "1.0" if target.startswith("3.9 ") else "2.0"
            assert status == ("wheel" if row["version"] == chosen else "n/a")
    assert len(fake_simple.calls if simple else fake_pypi) == 1


def test_range_multiple_pythons_lockfile_api(fake_pypi, tmp_path):
    path = tmp_path / "requirements.txt"
    path.write_text("pythonranged>=1,<3; sys_platform == 'linux'\n", encoding="utf-8")
    targets = wheelgap.make_targets(python="3.9,3.13", platforms="linux,windows")
    results = wheelgap.check_lockfile(path, targets)
    assert len(results) == 2
    for result in results:
        assert result.ok
        assert result.files == (f"pythonranged-{result.version}-py3-none-any.whl",)
        for target, status in result.statuses.items():
            chosen = "1.0" if target.minor == 9 else "2.0"
            expected = (
                Status.WHEEL if target.platform == "linux-x86_64" and result.version == chosen else Status.NOT_NEEDED
            )
            assert status is expected
        assert result.to_dict()["version"] == result.version
    assert fake_pypi == ["https://pypi.org/pypi/pythonranged/json"]


@pytest.mark.parametrize("simple", [False, True])
def test_range_multiple_pythons_failure_is_scoped(fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple):
    monkeypatch.chdir(tmp_path)
    args = ["--index-url", "https://private.example/simple"] if simple else []
    assert main(["pythonranged>=2", "-p", "3.9,3.13", "-t", "linux", "--json", *args]) == 1
    rows = json.loads(capsys.readouterr().out)["packages"]
    failed = next(row for row in rows if row["error"])
    passed = next(row for row in rows if not row["error"])
    assert failed["error"] == "no release matches >=2 for Python 3.9"
    assert failed["version"] is None
    assert failed["results"] == {"3.9 linux-x86_64": "unknown", "3.13 linux-x86_64": "n/a"}
    assert passed["version"] == "2.0"
    assert passed["results"] == {"3.9 linux-x86_64": "n/a", "3.13 linux-x86_64": "wheel"}


def test_range_multiple_pythons_coalesces_identical_resolutions(fake_pypi, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["pythonranged>=1", "-p", "3.11,3.13", "-t", "linux", "--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["version"] == "2.0" and set(row["results"].values()) == {"wheel"}
    assert len(fake_pypi) == 1


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize("yanked", [False, True])
def test_range_multiple_pythons_keep_eligible_files_separate(
    fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple, yanked
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        FAKE_INDEX,
        "mixed",
        {
            "1.0": ["mixed-1.0-py3-none-any.whl"],
            "2.0": [
                {"filename": "mixed-2.0-py3-none-any.whl", "requires_python": ">=3.10"},
                {"filename": "mixed-2.0.tar.gz", "requires_python": ">=3.8", "yanked": yanked},
            ],
        },
    )
    args = ["--index-url", "https://private.example/simple"] if simple else []
    assert main(["mixed>=1", "-p", "3.9,3.13", "-t", "linux", "--json", "--explain", *args]) == (0 if yanked else 1)
    older, newer = json.loads(capsys.readouterr().out)["packages"]
    assert older["version"] == ("1.0" if yanked else "2.0")
    assert newer["version"] == "2.0"
    assert older["results"] == {"3.9 linux-x86_64": "wheel" if yanked else "source", "3.13 linux-x86_64": "n/a"}
    assert newer["results"] == {"3.9 linux-x86_64": "n/a", "3.13 linux-x86_64": "wheel"}
    if not yanked:
        assert older["rejected"] == {"3.9 linux-x86_64": []}  # the ineligible wheel must not leak into --explain
    assert len(fake_simple.calls if simple else fake_pypi) == 1


def test_range_multiple_pythons_api_checks_selected_release_and_abi(fake_pypi, tmp_path, monkeypatch):
    monkeypatch.setitem(
        FAKE_INDEX,
        "native",
        {
            "1.0": [{"filename": "native-1.0-py3-none-any.whl", "requires_python": "<3.10"}],
            "2.0": [
                {"filename": "native-2.0-cp313-cp313-win_amd64.whl", "requires_python": ">=3.10"},
                {"filename": "native-2.0.tar.gz", "requires_python": ">=3.10"},
            ],
        },
    )
    path = tmp_path / "requirements.txt"
    path.write_text("native>=1\n", encoding="utf-8")
    targets = wheelgap.make_targets(python="3.9,3.13,3.13t", platforms="linux,windows")
    older, newer = wheelgap.check_lockfile(path, targets)
    assert older.version == "1.0" and older.ok
    assert newer.version == "2.0" and not newer.ok
    assert newer.files == ("native-2.0-cp313-cp313-win_amd64.whl", "native-2.0.tar.gz")
    for target in targets:
        if target.minor == 9:
            assert newer.statuses[target] is Status.NOT_NEEDED
        elif target.python == "3.13" and target.platform == "win-amd64":
            assert newer.statuses[target] is Status.WHEEL
        else:
            assert newer.statuses[target] is Status.SOURCE
            assert [file for file, _ in newer.rejected[target]] == [newer.files[0]]
            assert "native-1.0" not in newer.reasons[target]
    assert len(fake_pypi) == 1


@pytest.mark.parametrize("markdown", [False, True])
def test_range_multiple_pythons_text_versions(fake_pypi, capsys, tmp_path, monkeypatch, markdown):
    monkeypatch.chdir(tmp_path)
    args = ["--markdown"] if markdown else ["--color", "never"]
    assert main(["pythonranged>=1", "-p", "3.9,3.13", "-t", "linux", "--all", *args]) == 0
    lines = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith(("pythonranged", "| pythonranged"))
    ]
    assert len(lines) == 2
    assert "1.0" in lines[0] and "2.0" in lines[1]


def test_range_multiple_pythons_marker_excludes_incompatible_python(fake_pypi, tmp_path):
    path = tmp_path / "requirements.txt"
    path.write_text("pythonranged>=2; python_version >= '3.10'\n", encoding="utf-8")
    targets = wheelgap.make_targets(python="3.9,3.13", platforms="linux")
    (result,) = wheelgap.check_lockfile(path, targets)
    assert result.version == "2.0" and result.ok and result.error is None
    assert list(result.statuses.values()) == [Status.NOT_NEEDED, Status.WHEEL]


def test_range_multiple_pythons_keeps_bare_names(fake_pypi, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["pythonranged", "-p", "3.9,3.13", "-t", "linux", "--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["version"] == "2.0" and set(row["results"].values()) == {"wheel"}
    assert len(fake_pypi) == 1


@pytest.mark.parametrize("simple", [False, True])
def test_pin_multiple_pythons_resolves_per_python(fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple):
    monkeypatch.chdir(tmp_path)
    args = ["--index-url", "https://private.example/simple"] if simple else []
    assert main(["pythonranged==2.0", "-p", "3.9,3.13", "-t", "linux", "--json", "--explain", *args]) == 1
    rows = json.loads(capsys.readouterr().out)["packages"]
    assert len(rows) == 2
    for row in rows:
        assert row["version"] == "2.0"
    missing = next(r for r in rows if r["results"]["3.9 linux-x86_64"] == "missing")
    wheel = next(r for r in rows if r["results"]["3.13 linux-x86_64"] == "wheel")
    assert missing["results"] == {"3.9 linux-x86_64": "missing", "3.13 linux-x86_64": "n/a"}
    assert missing["rejected"] == {
        "3.9 linux-x86_64": [{"file": "pythonranged-2.0-py3-none-any.whl", "reason": "requires Python >=3.10"}]
    }
    assert wheel["results"] == {"3.9 linux-x86_64": "n/a", "3.13 linux-x86_64": "wheel"}
    assert wheel["rejected"] == {}
    assert len(fake_simple.calls if simple else fake_pypi) == 1


def test_pin_multiple_pythons_coalesces_when_both_pythons_satisfy(fake_pypi, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["pythonranged==2.0", "-p", "3.11,3.13", "-t", "linux", "--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["version"] == "2.0" and set(row["results"].values()) == {"wheel"}
    assert len(fake_pypi) == 1


def test_range_multiple_pythons_pyproject(fake_pypi, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "demo"\ndependencies = ["pythonranged>=1"]\n', encoding="utf-8")
    assert main([str(path), "-p", "3.9,3.13", "-t", "linux", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["packages"]
    assert [row["version"] for row in rows] == ["1.0", "2.0"]


@pytest.mark.parametrize("simple", [False, True])
def test_range_multiple_pythons_refresh(fake_pypi, fake_simple, simple):
    pkg = Package("pythonranged", None, spec=">=1")
    options = {"simple_index": "https://private.example/simple"} if simple else {}
    pypi.fill_all([pkg], pythons=("3.9", "3.13"), **options)
    assert {py: p.version for py, p in pkg.resolutions.items()} == {"3.9": "1.0", "3.13": "2.0"}
    pypi.fill_all([pkg], pythons=("3.9", "3.13"), **options)
    assert len(fake_simple.calls if simple else fake_pypi) == 1
    pypi.fill_all([pkg], refresh=True, pythons=("3.9", "3.13"), **options)
    assert {py: p.version for py, p in pkg.resolutions.items()} == {"3.9": "1.0", "3.13": "2.0"}
    assert len(fake_simple.calls if simple else fake_pypi) == 2


@pytest.mark.parametrize("simple", [False, True])
def test_range_multiple_pythons_failed_refresh_discards_old_answers(fake_pypi, fake_simple, monkeypatch, simple):
    from wheelgap.check import check
    from wheelgap.sources import Source

    pkg = Package("pythonranged", None, spec=">=1")
    options = {"simple_index": "https://private.example/simple"} if simple else {}
    pypi.fill_all([pkg], pythons=("3.9", "3.13"), **options)
    assert pkg.resolutions

    def unavailable(*args):
        raise TimeoutError

    monkeypatch.setattr(pypi, "fetch_simple" if simple else "fetch_json", unavailable)
    pypi.fill_all([pkg], refresh=True, pythons=("3.9", "3.13"), **options)
    targets = wheelgap.make_targets(python="3.9,3.13", platforms="linux")
    (row,) = check([Source("test", packages=[pkg], kind="requirements")], targets)
    assert row.package.error == "lookup failed (TimeoutError)"
    assert set(row.results.values()) == {Status.UNKNOWN}


@pytest.mark.parametrize("simple", [False, True])
def test_range_multiple_pythons_explanation_provenance(
    fake_pypi, fake_simple, fake_files, tracker, capsys, tmp_path, monkeypatch, simple
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "requirements.txt"
    path.write_text("# dependency\nranged>=1,<2\n", encoding="utf-8")
    args = ["--index-url", "https://private.example/simple"] if simple else []
    assert (
        main(
            [
                str(path),
                "-p",
                "3.9,3.13",
                "-t",
                "linux",
                "--json",
                "--explain",
                "--notes",
                "--conda-forge",
                "--build-info",
                "--github-annotations",
                *args,
            ]
        )
        == 1
    )
    output = capsys.readouterr()
    (row,) = json.loads(output.out)["packages"]
    assert row["version"] == "1.9" and set(row["results"].values()) == {"source"}
    assert "file=requirements.txt,line=2" in output.err
    if simple:
        assert not fake_pypi and not tracker.calls and not fake_files.calls
    else:
        assert "https://pypi.org/pypi/ranged/1.9/json" in fake_pypi
        assert "https://api.anaconda.org/package/conda-forge/ranged" in fake_pypi
        assert len(tracker.calls) == 1
        assert fake_files.calls == ["https://files.example/ranged-1.9.tar.gz"]


@pytest.mark.parametrize("requires_python", [None, "", "not a specifier", 42])
def test_range_requires_python_missing_or_invalid(monkeypatch, requires_python):
    entry = {"filename": "x-2-py3-none-any.whl", "requires_python": requires_python}
    monkeypatch.setattr(pypi, "fetch_json", lambda url: {"releases": {"2": [entry]}})
    pkg = pypi.fill(Package("x", None, spec=">=1"), python="3.9")
    assert pkg.version == "2" and not pkg.error


@pytest.mark.parametrize(
    "requires_python,python,ok",
    [(">=3.8.1", "3.8", True), ("!=3.9.0", "3.9", True), ("<3.9.5", "3.9", False), (">=3.10", "3.9", False)],
)
def test_range_requires_python_patch_level_specifiers(monkeypatch, requires_python, python, ok):
    # A target "3.8" stands for a current 3.8.x interpreter, not 3.8.0 (flake8 6 requires >=3.8.1).
    entry = {"filename": "x-2-py3-none-any.whl", "requires_python": requires_python}
    monkeypatch.setattr(pypi, "fetch_json", lambda url: {"releases": {"2": [entry]}})
    pkg = pypi.fill(Package("x", None, spec=">=1"), python=python)
    assert (pkg.version == "2") is ok


@pytest.mark.parametrize("yanked,expected", [(False, "2"), (True, "1")])
def test_range_requires_python_mixed_files(monkeypatch, yanked, expected):
    older = {"filename": "x-1-py3-none-any.whl", "requires_python": ">=3.8"}
    newer = [
        {"filename": "x-2-py3-none-any.whl", "requires_python": ">=3.10"},
        {"filename": "x-2.tar.gz", "requires_python": ">=3.8", "yanked": yanked},
    ]
    monkeypatch.setattr(pypi, "fetch_json", lambda url: {"releases": {"1": [older], "2": newer}})
    pkg = pypi.fill(Package("x", None, spec=">=1"), python="3.9")
    assert pkg.version == expected and not pkg.error
    assert pkg.files == (["x-2.tar.gz"] if expected == "2" else [older["filename"]])


def test_range_requires_python_no_compatible_release(fake_pypi):
    pkg = pypi.fill(Package("pythonranged", None, spec=">=2"), python="3.9")
    assert pkg.version is None and pkg.files is None
    assert pkg.error == "no release matches >=2 for Python 3.9"


@pytest.mark.parametrize("python,expected", [("3.9", None), ("3.13", "2.0")])
def test_range_requires_python_mirror_fallback(monkeypatch, python, expected):
    data = {"info": {"version": "2.0"}, "urls": [{"filename": "x-2.0.tar.gz", "requires_python": ">=3.10"}]}
    monkeypatch.setattr(pypi, "fetch_json", lambda url: data)
    pkg = pypi.fill(Package("x", None, spec=">=1"), python=python)
    assert pkg.version == expected
    if expected is None:
        assert pkg.error == "unexpected response from the index" and pkg.files is None
    else:
        assert not pkg.error and pkg.files == ["x-2.0.tar.gz"]


def test_range_requires_python_keeps_bare_names_unchanged(fake_pypi):
    pkg = pypi.fill(Package("pythonranged", None), python="3.9")
    assert pkg.version == "2.0" and not pkg.error and pkg.files == ["pythonranged-2.0-py3-none-any.whl"]


def test_pin_requires_python_drops_incompatible_files(fake_pypi):
    pkg = pypi.fill(Package("pythonranged", "2.0"), python="3.9")
    assert pkg.version == "2.0" and not pkg.error
    assert pkg.files == []
    assert pkg.requires_python_rejected == {"pythonranged-2.0-py3-none-any.whl": "requires Python >=3.10"}


def test_pin_with_no_metadata_is_unrestricted(fake_pypi, capsys, tmp_path, monkeypatch):
    pkg = pypi.fill(Package("purewheel", "3.1"), python="3.9")
    assert pkg.version == "3.1" and not pkg.error and pkg.files == ["purewheel-3.1-py3-none-any.whl"]
    assert pkg.requires_python_rejected == {}
    monkeypatch.chdir(tmp_path)
    assert main(["purewheel==3.1", "-p", "3.9", "-t", "linux", "--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["results"] == {"linux-x86_64": "wheel"}


def test_pin_requires_python_cli_missing_and_explain(fake_pypi, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["pythonranged==2.0", "-p", "3.9", "-t", "linux-x86_64", "--explain"]) == 1
    out = capsys.readouterr().out
    assert "pythonranged 2.0 on linux-x86_64: ✗ missing" in out
    assert "pythonranged-2.0-py3-none-any.whl  requires Python >=3.10" in out
    assert main(["pythonranged==2.0", "-p", "3.9", "-t", "linux-x86_64", "--json", "--explain"]) == 1
    data = json.loads(capsys.readouterr().out)
    pkg = data["packages"][0]
    assert pkg["results"] == {"linux-x86_64": "missing"}
    assert pkg["rejected"] == {
        "linux-x86_64": [{"file": "pythonranged-2.0-py3-none-any.whl", "reason": "requires Python >=3.10"}]
    }


def test_pin_multiple_pythons_lockfile_api(fake_pypi, tmp_path):
    path = tmp_path / "requirements.txt"
    path.write_text("pythonranged==2.0\n", encoding="utf-8")
    targets = wheelgap.make_targets(python="3.9,3.13", platforms="linux")
    results = wheelgap.check_lockfile(path, targets)
    assert len(results) == 2
    missing = next(r for r in results if r.statuses[targets[0]] is Status.MISSING)
    wheel = next(r for r in results if r.statuses[targets[1]] is Status.WHEEL)
    assert missing.rejected[targets[0]] == [("pythonranged-2.0-py3-none-any.whl", "requires Python >=3.10")]
    assert missing.reasons[targets[0]] == "pythonranged-2.0-py3-none-any.whl  requires Python >=3.10"
    assert wheel.ok


def test_pin_requires_python_read_from_cache(fake_pypi, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["pythonranged==2.0", "-p", "3.13", "-t", "linux"]) == 0
    assert len(fake_pypi) == 1
    assert main(["pythonranged==2.0", "-p", "3.9", "-t", "linux", "--explain"]) == 1
    assert len(fake_pypi) == 1
    out = capsys.readouterr().out
    assert "pythonranged 2.0 on linux-x86_64: ✗ missing" in out
    assert "pythonranged-2.0-py3-none-any.whl  requires Python >=3.10" in out


@pytest.mark.parametrize(
    "python,expected", [("3.9", ("3.9",)), ("3.13,3.13t", ("3.13",)), ("3.9,3.13", ("3.9", "3.13"))]
)
def test_range_requires_python_package_api_forwarding(fake_pypi, monkeypatch, python, expected):
    from wheelgap import api

    calls = []

    def fill_all(packages, **kwargs):
        calls.append(kwargs)
        return pypi.fill_all(packages, **kwargs)

    monkeypatch.setattr(api, "fill_all", fill_all)
    targets = wheelgap.make_targets(python=python, platforms="linux,windows")
    (result,) = wheelgap.check_packages(["purewheel"], targets, workers=2)
    assert result.ok
    assert calls == [{"workers": 2, "pythons": expected}]


def test_version_range_checks_the_newest_matching_release(fake_pypi, tmp_path):
    # ranged has 1.5 (wheel), 1.9 (sdist only) and 2.0 (wheel); "<2" must check 1.9, not 2.0.
    (tmp_path / "requirements.txt").write_text("ranged>=1.5,<2\n", encoding="utf-8")
    (src,) = load_inputs([str(tmp_path / "requirements.txt")])
    pypi.fill_all(src.packages)
    (pkg,) = src.packages
    assert (pkg.version, pkg.files) == ("1.9", ["ranged-1.9.tar.gz"])


def test_version_range_with_no_match(fake_pypi):
    pkg = Package("ranged", None, spec=">=3")
    pypi.fill(pkg)
    assert pkg.error == "no release matches >=3"


def test_empty_index_url_means_pypi(monkeypatch):
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "")
    assert pypi.index_url() == pypi.DEFAULT_INDEX


def test_simple_index_url_is_a_clear_error(monkeypatch):
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "https://pypi.org/simple/")
    with pytest.raises(SourceError, match="needs the JSON API"):
        pypi.check_index_url()


@pytest.mark.parametrize("response", [None, [], {"urls": "x"}, {"urls": [{"name": "no-filename.whl"}]}])
def test_odd_index_responses_are_unknown_not_a_crash(monkeypatch, response):
    monkeypatch.setattr(pypi, "fetch_json", lambda url, timeout=20.0: response)
    pkg = pypi.fill(Package("x", "1.0"))
    assert pkg.error == "unexpected response from the index" and pkg.files is None


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fetch_json_retries_transient_failures_only(monkeypatch):
    sleeps, calls = [], []
    monkeypatch.setattr(pypi.time, "sleep", sleeps.append)

    def urlopen(req, timeout):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise ConnectionResetError("reset by peer")  # a dropped connection is worth a retry
        if len(calls) == 2:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {"Retry-After": "2"}, None)
        return FakeResponse(json.dumps({"ok": True}).encode())

    monkeypatch.setattr(pypi._OPENER, "open", urlopen)
    assert pypi.fetch_json("https://pypi.org/pypi/x/json") == {"ok": True}
    assert sleeps == [0.5, 2.0]  # backoff, then the server's Retry-After

    calls.clear()

    def forbidden(req, timeout):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 403, "no", {}, None)

    monkeypatch.setattr(pypi._OPENER, "open", forbidden)
    with pytest.raises(urllib.error.HTTPError):
        pypi.fetch_json("https://pypi.org/pypi/x/json")
    assert calls == [1]  # a 403 won't change on retry


def test_redirect_handler_refuses_https_downgrades():
    handler = pypi._HTTPSRedirectHandler()
    fp = io.BytesIO()
    headers = http.client.HTTPMessage()
    req_https = urllib.request.Request("https://cdn.example/pyodide-lock.json")
    with pytest.raises(
        pypi.RedirectRefused,
        match=r"refused redirect from https://cdn\.example/pyodide-lock\.json to http://mirror\.example/lock\.json",
    ):
        handler.redirect_request(req_https, fp, 302, "Found", headers, "http://mirror.example/lock.json")

    redirected = handler.redirect_request(req_https, fp, 302, "Found", headers, "https://mirror.example/lock.json")
    assert redirected is not None and redirected.full_url == "https://mirror.example/lock.json"

    req_http = urllib.request.Request("http://local.example/pypi/x/json")
    plain = handler.redirect_request(req_http, fp, 302, "Found", headers, "http://local.example/v2/x/json")
    assert plain is not None and plain.full_url == "http://local.example/v2/x/json"


def test_opener_uses_the_https_redirect_handler():
    handlers = [h for h in pypi._OPENER.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    assert len(handlers) == 1 and isinstance(handlers[0], pypi._HTTPSRedirectHandler)
    headers = http.client.HTTPMessage()
    headers["Location"] = "http://mirror.example/lock.json"
    req = urllib.request.Request("https://cdn.example/pyodide-lock.json")
    with pytest.raises(pypi.RedirectRefused):  # the real 3xx path: Location header, urljoin, then the check
        handlers[0].http_error_302(req, io.BytesIO(), 302, "Found", headers)


def test_refused_redirect_is_not_retried_and_surfaces_cleanly(monkeypatch):
    sleeps, calls = [], []
    monkeypatch.setattr(pypi.time, "sleep", sleeps.append)

    def redirect_to_http(req, timeout):
        calls.append(req.full_url)
        handler = pypi._HTTPSRedirectHandler()
        handler.redirect_request(
            req, io.BytesIO(), 302, "Found", http.client.HTTPMessage(), "http://evil.example/lock.json"
        )

    monkeypatch.setattr(pypi._OPENER, "open", redirect_to_http)
    url = "https://cdn.example/pyodide-lock.json"
    with pytest.raises(
        PyodideLockError,
        match=f"couldn't fetch {url}: refused redirect from {url} to http://evil.example/lock.json",
    ):
        load_pyodide_lock(url)
    assert calls == [url] and not sleeps

    targets = wheelgap.make_targets(python="3.13", platforms="linux")
    result = wheelgap.check_package("fastlib", "2.0.0", targets)
    assert result.error == "lookup failed (RedirectRefused)" and result.statuses[targets[0]] is Status.UNKNOWN


def test_pinned_version_missing_is_named(fake_pypi):
    targets = wheelgap.make_targets(python="3.13", platforms="linux")
    result = wheelgap.check_package("fastlib", "9.9", targets)
    assert result.error == "version 9.9 not on index" and result.statuses[targets[0]] is Status.UNKNOWN


def test_range_on_a_mirror_without_a_release_list(monkeypatch):
    data = {"info": {"version": "2.0"}, "urls": [{"filename": "x-2.0-py3-none-any.whl"}]}
    monkeypatch.setattr(pypi, "fetch_json", lambda url, timeout=20.0: data)
    assert pypi.fill(Package("x", None, spec=">=1")).version == "2.0"  # latest matches: fine
    assert pypi.fill(Package("x", None, spec="<2")).error == "unexpected response from the index"


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "soon"])
def test_bad_retry_after_values_are_ignored(value):
    err = urllib.error.HTTPError("u", 503, "busy", {"Retry-After": value}, None)
    assert pypi._retry_after(err) is None


def test_missing_version_when_the_project_check_fails(monkeypatch):
    def fetch(url, timeout=20.0):
        code = 404 if "/1.0/" in url else 503
        raise urllib.error.HTTPError(url, code, "x", {}, None)

    monkeypatch.setattr(pypi, "fetch_json", fetch)
    assert pypi.fill(Package("x", "1.0")).error == "version 1.0 not on index (couldn't check the project: HTTP 503)"


def test_mirror_fallback_with_no_usable_files_is_unknown(monkeypatch):
    data = {"info": {"version": "2.0"}, "urls": [{"filename": "x-2.0.tar.gz", "yanked": True}]}
    monkeypatch.setattr(pypi, "fetch_json", lambda url, timeout=20.0: data)
    pkg = pypi.fill(Package("x", None, spec=">=1"))
    assert pkg.error == "unexpected response from the index" and pkg.files is None


def test_fill_all_skips_a_private_package_with_no_files(fake_pypi):
    pkg = Package(name="purewheel", version="3.1", files=None, registry="https://pkgs.example.com/simple")
    assert pypi.fill_all([pkg]) == 0
    assert pkg.skip == "private index"
    assert not [url for url in fake_pypi if "purewheel" in url], fake_pypi


def test_fill_all_still_looks_up_a_pypi_package_with_no_files(fake_pypi):
    pkg = Package(name="purewheel", version="3.1", files=None)
    assert pypi.fill_all([pkg]) == 0
    assert pkg.skip is None and pkg.files == ["purewheel-3.1-py3-none-any.whl"]
    assert fake_pypi == ["https://pypi.org/pypi/purewheel/3.1/json"]


@pytest.mark.parametrize(
    ("registry", "expected"),
    [
        (None, True),
        ("https://pypi.org/simple", True),
        ("https://pypi.org/simple/", True),
        ("https://pkgs.example.com/simple", False),
        ("https://pypi.python.org/simple", False),  # the same exact rule recheck_lock() used before
        ("", False),  # an empty registry says nothing
        ("/", False),
        ("https://pypi.org/simple-corp", False),
        ("https://pypi.org/simple/corp", False),
    ],
)
def test_is_pypi(registry, expected):
    assert pypi.is_pypi(registry) is expected


MIRROR = "https://mirror.example.com/simple"


@pytest.mark.parametrize(
    ("registry", "index", "simple_index", "expected"),
    [
        (None, None, None, True),
        ("https://pypi.org/simple", "https://mirror.example.com/pypi", None, True),
        (MIRROR, None, None, False),  # WHEELGAP_INDEX_URL unset: PyPI, as before
        (MIRROR, "https://pypi.org/pypi", None, False),
        (MIRROR, "https://mirror.example.com/pypi", None, True),
        (MIRROR, "https://mirror.example.com/pypi/", None, True),
        ("https://mirror.example.com/simple/", "https://mirror.example.com/pypi", None, True),
        (MIRROR, "https://Mirror.Example.COM:443/pypi", None, True),  # hostnames ignore case; 443 is https's port
        ("https://MIRROR.example.com:443/simple", "https://mirror.example.com/pypi", None, True),
        ("https://user:tok@mirror.example.com/simple", "https://mirror.example.com/pypi", None, True),
        ("https://${USER}:${PASS}@mirror.example.com/simple", "https://mirror.example.com/pypi", None, True),
        (MIRROR, "https://mirror.example.com/pypi", "https://mirror.example.com/simple", False),  # --index-url
        ("https://mirror.example.com:8443/simple", "https://mirror.example.com/pypi", None, False),
        ("http://mirror.example.com/simple", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com@evil.example/simple", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com.evil.example/simple", "https://mirror.example.com/pypi", None, False),
        ("https://pkgs.example.com/simple", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com:99999/simple", "https://mirror.example.com/pypi", None, False),
        ("https://[bad/simple", "https://mirror.example.com/pypi", None, False),
        ("/simple", "https://mirror.example.com/pypi", None, False),
        # One host, many repositories (Artifactory, Nexus): only the same repository matches.
        (
            "https://artifactory.example/api/pypi/pypi-remote/simple",
            "https://artifactory.example/api/pypi/pypi-remote/pypi",
            None,
            True,
        ),
        (
            "https://artifactory.example/api/pypi/internal/simple",
            "https://artifactory.example/api/pypi/pypi-remote/pypi",
            None,
            False,
        ),
        ("https://mirror.example.com/Repo/simple", "https://mirror.example.com/repo/pypi", None, False),
        ("https://devpi.example/root/pypi/+simple/", "https://devpi.example/root/pypi/pypi", None, False),
        # WHEELGAP_INDEX_URL unset: only is_pypi()'s exact URL, as before, not every way of writing pypi.org.
        ("https://PyPI.org/simple", None, None, False),
        ("https://pypi.org:443/simple", None, None, False),
        # Parsers disagree on these (pip may see host h where urlsplit sees mirror.example.com): no match.
        ("https://h\\@mirror.example.com/simple", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com\\simple", "https://mirror.example.com/pypi", None, False),
        (MIRROR, "https://mirror.example.com\\pypi", None, False),
        ("https://mirror.example.com/simple ", "https://mirror.example.com/pypi", None, False),
        (" https://mirror.example.com/simple", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.exa\tmple.com/simple", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com/sim\nple", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com/simple\x00", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com/simple\x7f", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com/simple\u200b", "https://mirror.example.com/pypi", None, False),
        (MIRROR, "https://mirror.example.com/py\rpi", None, False),
        ("https://mirror.example.com:0/simple", "https://mirror.example.com/pypi", None, False),
        (MIRROR, "https://mirror.example.com:0/pypi", None, False),
        ("https://mirror.example.com/simple#top", "https://mirror.example.com/pypi", None, False),
        (MIRROR, "https://mirror.example.com/pypi#top", None, False),
        # Not plainly <repo>/simple and <repo>/pypi: no match.
        ("https://mirror.example.com/", "https://mirror.example.com/pypi", None, False),
        ("https://mirror.example.com/simple?x=1", "https://mirror.example.com/pypi", None, False),
        (MIRROR, "https://mirror.example.com/json", None, False),
        (MIRROR, "https://mirror.example.com", None, False),
    ],
)
def test_may_look_up(monkeypatch, registry, index, simple_index, expected):
    if index is not None:
        monkeypatch.setenv("WHEELGAP_INDEX_URL", index)
    assert pypi.may_look_up(registry, simple_index) is expected


def test_fill_all_looks_up_a_mirror_package_on_wheelgap_index_url(monkeypatch, fake_pypi):
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "https://mirror.example.com/pypi")
    pkg = Package(name="purewheel", version="3.1", files=None, registry=MIRROR)
    assert pypi.fill_all([pkg]) == 0
    assert pkg.skip is None and pkg.files == ["purewheel-3.1-py3-none-any.whl"]
    assert fake_pypi == ["https://mirror.example.com/pypi/purewheel/3.1/json"]


def test_online_keeps_a_mirror_package_s_locked_files(monkeypatch, fake_pypi):
    # A lock that lists its files (uv.lock, poetry.lock) keeps them under --online, mirror or not: as before.
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "https://mirror.example.com/pypi")
    pkg = Package(name="purewheel", version="3.1", files=["purewheel-3.1.tar.gz"], registry=MIRROR)
    assert pypi.fill_all([pkg], refresh=True) == 1
    assert pkg.files == ["purewheel-3.1.tar.gz"] and fake_pypi == []


@pytest.mark.parametrize(
    ("package", "expected"),
    [
        (Package("kept", "1.0", files=["kept-1.0.whl"], registry="https://pkgs.example.com/simple"), True),
        (Package("onpypi", "1.0", files=["onpypi-1.0.whl"]), False),
        (
            Package("onpypi-explicit", "1.0", files=["onpypi_explicit-1.0.whl"], registry="https://pypi.org/simple"),
            False,
        ),
        (Package("nofiles", None), False),
        (Package("skipped", "1.0", files=["skipped-1.0.whl"], skip="path"), False),
    ],
)
def test_keeps_locked_files(package, expected):
    assert pypi.keeps_locked_files(package) is expected


def test_fill_all_reports_progress_only_when_asked(fake_pypi):
    seen = []
    packages = [Package("purewheel", "3.1"), Package("nowheels", "0.9"), Package("doesnotexist", "1.0")]
    with pypi.reporting_progress(lambda done, total: seen.append((done, total))):
        pypi.fill_all(packages, workers=2)
    assert seen == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert [p.error for p in packages] == [None, None, "not on index"]  # a failed lookup still counts as done
    seen.clear()
    pypi.fill_all([Package("winonly", "311")])  # outside the context nothing is reported, as in the CLI
    assert seen == []


@pytest.mark.parametrize("data", [[], {"urls": [{"filename": 1}]}])
def test_malformed_pin_for_several_pythons_is_unknown_and_not_cached(monkeypatch, lookup_cache, data):
    # Each Python's resolution records the error, so the cache write mustn't read the response as valid
    monkeypatch.setattr(pypi, "fetch_json", lambda url, timeout=20.0: data)
    pkg = pypi.fill(Package("x", "1.0"), write_cache=True, pythons=("3.9", "3.13"))
    assert {p.error for p in pkg.resolutions.values()} == {"unexpected response from the index"}
    assert not list(lookup_cache.glob("*.json"))


def test_pin_requires_python_explains_the_sdist(monkeypatch):
    data = {"urls": [{"filename": "x-1.0.tar.gz", "requires_python": ">=3.10"}]}
    monkeypatch.setattr(pypi, "fetch_json", lambda url, timeout=20.0: data)
    pkg = pypi.fill(Package("x", "1.0"), python="3.9")
    assert pkg.files == [] and pkg.requires_python_rejected == {"x-1.0.tar.gz": "requires Python >=3.10"}
    (target,) = wheelgap.make_targets(python="3.9", platforms="linux-x86_64")
    assert explain_lines(pkg.files, target, requires_python_rejected=pkg.requires_python_rejected) == [
        "no wheels published for this version",
        "there is an sdist, but it requires Python >=3.10",
    ]


def test_pin_requires_python_reason_only_for_wheels_the_target_fits():
    (target,) = wheelgap.make_targets(python="3.9", platforms="linux-x86_64")
    fits, other = "x-1.0-py3-none-any.whl", "x-1.0-cp39-cp39-win_amd64.whl"
    reasons = dict(explain([], target, frozenset(), dict.fromkeys((fits, other), "requires Python >=3.10")))
    assert reasons[fits] == "requires Python >=3.10"
    assert reasons[other] != "requires Python >=3.10"


@pytest.mark.parametrize("bad", ["https://[github.com/org/repo/issues", "https://[foo]/"])
def test_extract_issues_url_skips_a_url_urlsplit_refuses(bad):
    # A typo in a package's own metadata must not crash --explain: that URL is skipped, the next one is used.
    assert pypi.extract_issues_url({"Issues": bad, "Bug Tracker": "https://bugs.example.com/p"}) == (
        "https://bugs.example.com/p"
    )
    assert (
        pypi.extract_issues_url({"Source": bad}, "https://github.com/org/repo") == "https://github.com/org/repo/issues"
    )
    assert pypi.extract_issues_url({"Issues": bad}) is None


def test_extract_issues_url_issue_tracker_keys():
    assert (
        pypi.extract_issues_url({"Issues": "https://github.com/org/repo/issues"})
        == "https://github.com/org/repo/issues"
    )
    assert (
        pypi.extract_issues_url({"Bug Tracker": "https://bugs.example.com/project"})
        == "https://bugs.example.com/project"
    )
    assert (
        pypi.extract_issues_url({"tracker": "https://tracker.debian.org/pkg/demo"})
        == "https://tracker.debian.org/pkg/demo"
    )
    assert (
        pypi.extract_issues_url({"Bugs": "https://github.com/org/repo/issues"}) == "https://github.com/org/repo/issues"
    )


def test_extract_issues_url_github_fallback():
    assert pypi.extract_issues_url({"Source": "https://github.com/org/repo"}) == "https://github.com/org/repo/issues"
    assert (
        pypi.extract_issues_url({"Repository": "https://github.com/org/repo.git"})
        == "https://github.com/org/repo/issues"
    )
    assert pypi.extract_issues_url(None, homepage="https://github.com/org/repo") == "https://github.com/org/repo/issues"
    assert (
        pypi.extract_issues_url({"Source": "https://github.com/org/repo/tree/main/docs"})
        == "https://github.com/org/repo/issues"
    )


@pytest.mark.parametrize(
    "source,expected",
    [
        ("https://codeberg.org/owner/repo", "https://codeberg.org/owner/repo/issues"),
        ("https://codeberg.org/owner/repo.git", "https://codeberg.org/owner/repo/issues"),
        ("https://codeberg.org/owner/repo/tree/main", None),
        ("https://codeberg.org/owner", None),
        ("https://gitlab.com/owner/repo", "https://gitlab.com/owner/repo/-/issues"),
        ("https://gitlab.com/owner/repo.git", "https://gitlab.com/owner/repo/-/issues"),
        (
            "https://gitlab.com/group/subgroup/repo/-/blob/main/src",
            "https://gitlab.com/group/subgroup/repo/-/issues",
        ),
        ("https://gitlab.com/group/subgroup/repo", None),
        ("https://gitlab.com/group/subgroup/repo/blob/main/src", None),
        (
            "https://gitlab.com/group/subgroup/repo.git/-/blob/main/src",
            "https://gitlab.com/group/subgroup/repo/-/issues",
        ),
        ("https://GitLab.com/owner/repo", "https://gitlab.com/owner/repo/-/issues"),
        ("https://Codeberg.org/owner/repo", "https://codeberg.org/owner/repo/issues"),
        ("https://gitlab.com/owner/-/tree/main", None),
        ("https://gitlab.com/owner/.git", None),
        ("https://gitlab.com/group/.git/-/tree/main", None),
        ("https://codeberg.org/owner/.git", None),
        ("http://gitlab.com/owner/repo", None),
        ("http://codeberg.org/owner/repo", None),
        ("https://user@gitlab.com/owner/repo", None),
        ("https://codeberg.org/../repo", None),
        ("https://gitlab.com/owner/../-/issues", None),
        ("https://codeberg.org/owner/%2e%2e", None),
        ("https://gitlab.com/owner/%2e%2e", None),
        ("https://codeberg.org/x\\..\\explore/repos", None),
    ],
)
def test_extract_issues_url_codeberg_and_gitlab_fallback(source, expected):
    assert pypi.extract_issues_url({"Source": source}) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/explore/projects",
        "https://gitlab.com/users/someone",
        "https://gitlab.com/groups/somegroup",
        "https://gitlab.com/snippets/12345",
        "https://gitlab.com/dashboard/projects",
        "https://gitlab.com/login/x",
        "https://gitlab.com/Explore/projects",
        "https://gitlab.com/groups/somegroup/-/issues",
        "https://codeberg.org/user/login",
        "https://codeberg.org/explore/repos",
        "https://codeberg.org/org/someorg",
        "https://codeberg.org/Explore/repos",
    ],
)
def test_extract_issues_url_skips_gitlab_and_codeberg_site_pages(url):
    assert pypi.extract_issues_url(None, homepage=url) is None


def test_extract_issues_url_gitlab_and_codeberg_homepage_fallback():
    assert pypi.extract_issues_url(None, homepage="https://gitlab.com/owner/repo") == (
        "https://gitlab.com/owner/repo/-/issues"
    )
    assert pypi.extract_issues_url(None, homepage="https://codeberg.org/owner/repo") == (
        "https://codeberg.org/owner/repo/issues"
    )


@pytest.mark.parametrize("path", ["../repo", "owner/%2e%2e", "owner\\..\\sponsors/x"])
def test_extract_issues_url_refuses_dot_segments_on_github(path):
    assert pypi.extract_issues_url(None, homepage=f"https://github.com/{path}") is None


@pytest.mark.parametrize("path", ["sponsors/someone", "orgs/pallets/projects", "users/someone/projects/1"])
def test_extract_issues_url_skips_github_reserved_paths(path):
    assert pypi.extract_issues_url(None, homepage=f"https://github.com/{path}") is None


def test_extract_issues_url_refuses_control_characters():
    # The URL comes from the package's metadata and is printed to a terminal: no escape sequences, no line breaks.
    for bad in (
        "https://github.com/org/repo/issues\x1b[2J",
        "https://bugs.example.com/\x07",
        "https://ex.com/a\nb",
        "https://ex.com/\u202eevil",
    ):
        assert pypi.extract_issues_url({"Issues": bad}) is None, bad
    assert pypi.extract_issues_url({"Source": "https://github.com/org/repo\x1b]8;;"}) is None


def test_extract_issues_url_refuses_userinfo():
    assert pypi.extract_issues_url({"Issues": "https://github.com@evil.example/x"}) is None
    assert pypi.extract_issues_url({"Issues": "https://user:pass@bugs.example.com/"}) is None


def test_extract_issues_url_rejects_insecure_and_invalid():
    assert pypi.extract_issues_url({"Issues": "http://insecure.example.com/issues"}) is None
    assert pypi.extract_issues_url({"Source": "http://github.com/org/repo"}) is None
    assert pypi.extract_issues_url({"Homepage": "https://example.com/not-github"}) is None
    assert pypi.extract_issues_url(None, homepage="https://example.com/blog") is None
    assert pypi.extract_issues_url({}) is None
    assert pypi.extract_issues_url(None, None) is None


@pytest.mark.parametrize(
    "label",
    ["Issue-Tracker", "Bug-Tracker", "bugtracker", "issue_tracker", "GitHub: issues", "ISSUES ", "Bug Reports", "Bug"],
)
def test_extract_issues_url_normalises_labels_like_pep_753(label):
    """#410: lowercase, then drop punctuation and whitespace, as PyPI does for its well-known labels."""
    url = "https://github.com/org/repo/issues"
    assert pypi.extract_issues_url({label: url, "Documentation": "https://docs.example.com"}) == url


def test_extract_issues_url_matches_whole_labels_only():
    # "Known issues" usually points at a docs page listing problems, not a place to ask for a wheel, so it
    # doesn't count as the tracker; the GitHub source link is used instead.
    urls = {"Known issues": "https://docs.example.com/known-issues", "Source Code": "https://github.com/org/repo"}
    assert pypi.extract_issues_url(urls) == "https://github.com/org/repo/issues"
    assert pypi.extract_issues_url({"Known issues": "https://docs.example.com/known-issues"}) is None


def test_extract_issues_url_normalised_labels_keep_the_safety_checks():
    assert pypi.extract_issues_url({"Issue-Tracker": "http://bugs.example.com/project"}) is None
    assert pypi.extract_issues_url({"issue_tracker": "https://bugs.example.com/a b"}) is None
    # The first of two labels that normalise alike wins, and a preferred key beats a later fallback one.
    urls = {"Bug-Tracker": "https://bugs.example.com/first", "bug tracker": "https://bugs.example.com/second"}
    assert pypi.extract_issues_url(urls) == "https://bugs.example.com/first"
    urls = {"Tracker": "https://tracker.example.com/demo", "Issue_Tracker": "https://bugs.example.com/project"}
    assert pypi.extract_issues_url(urls) == "https://bugs.example.com/project"


def test_extract_issues_url_takes_the_first_valid_of_labels_that_normalise_alike():
    # "Issues" with an http URL and "issues" with an https one: the https one, as before label normalisation.
    urls = {"Issues": "http://bugs.example.com/", "issues": "https://bugs.example.com/"}
    assert pypi.extract_issues_url(urls) == "https://bugs.example.com/"


def test_extract_issues_url_a_reserved_path_doesnt_hide_a_later_repository():
    # Skipped, not the end: the homepage argument after a sponsors Source still gives the repo's tracker.
    assert (
        pypi.extract_issues_url({"Source": "https://github.com/sponsors/x"}, homepage="https://github.com/org/repo")
        == "https://github.com/org/repo/issues"
    )


HASHPKG_LINUX = "hashpkg-1.0-cp313-cp313-manylinux_2_17_x86_64.whl"
HASHPKG_WIN = "hashpkg-1.0-cp313-cp313-win_amd64.whl"
HALF_LINUX = "halfhashed-1.0-cp313-cp313-manylinux_2_17_x86_64.whl"
HALF_WIN = "halfhashed-1.0-cp313-cp313-win_amd64.whl"


@pytest.mark.parametrize(
    "name,hashes,files,error",
    [
        # Only the sdist's hash: pip takes the sdist (#633).
        ("hashpkg", {"3" * 64}, ["hashpkg-1.0.tar.gz"], None),
        ("hashpkg", {"1" * 64, "3" * 64}, [HASHPKG_LINUX, "hashpkg-1.0.tar.gz"], None),
        # The index gave every file's sha256 and none is listed: pip downloads its pick and refuses its hash.
        ("hashpkg", {"9" * 64}, None, "none of the hashes in requirements.txt matches a file of hashpkg 1.0"),
        # A file the index gives no sha256 for stays, as in pip's filter_unallowed_hashes: pip checks it after the
        # download, so a mirror without digests isn't a false error.
        ("halfhashed", {"6" * 64}, [HALF_LINUX, "halfhashed-1.0.tar.gz"], None),
        # Nothing listed matches, but one file's hash is unknown: it may be the one, so every file stays.
        ("halfhashed", {"9" * 64}, [HALF_LINUX, HALF_WIN, "halfhashed-1.0.tar.gz"], None),
    ],
)
def test_requirement_hashes_pick_files_as_pip_does(fake_pypi, name, hashes, files, error):
    pkg = pypi.fill(Package(name, "1.0", origin="requirements.txt", hashes=frozenset(hashes)))
    assert pkg.files == files and pkg.error == error


def test_requirement_hashes_name_the_wheels_they_leave_out(fake_pypi):
    pkg = pypi.fill(Package("hashpkg", "1.0", origin="base.txt", hashes=frozenset({"3" * 64})))
    assert pkg.hash_rejected == dict.fromkeys([HASHPKG_LINUX, HASHPKG_WIN], "its hash isn't listed in base.txt")
    half = pypi.fill(Package("halfhashed", "1.0", origin="base.txt", hashes=frozenset({"6" * 64})))
    assert half.hash_rejected == {HALF_WIN: "its hash isn't listed in base.txt"}


def test_requirement_hashes_ask_again_when_the_cached_files_have_no_digests(fake_pypi):
    index = pypi.index_url()
    # A file list cached before file hashes were kept: read as it is without --hash, asked again with one.
    cache.save_files(index, "hashpkg", "1.0", [{"filename": HASHPKG_LINUX}, {"filename": "hashpkg-1.0.tar.gz"}])
    plain = pypi.fill(Package("hashpkg", "1.0"), read_cache=True, write_cache=True)
    assert plain.files == [HASHPKG_LINUX, "hashpkg-1.0.tar.gz"] and fake_pypi == []
    hashed = Package("hashpkg", "1.0", hashes=frozenset({"3" * 64}))
    assert pypi.fill(hashed, read_cache=True, write_cache=True).files == ["hashpkg-1.0.tar.gz"]
    assert fake_pypi == ["https://pypi.org/pypi/hashpkg/1.0/json"]
    # The new entry keeps each file's sha256 (and still no URL), so the next run answers from the cache.
    assert cache.load_files(index, "hashpkg", "1.0") == [
        {"filename": HASHPKG_LINUX, "digests": {"sha256": "1" * 64}},
        {"filename": HASHPKG_WIN, "digests": {"sha256": "2" * 64}},
        {"filename": "hashpkg-1.0.tar.gz", "digests": {"sha256": "3" * 64}},
    ]
    again = Package("hashpkg", "1.0", hashes=frozenset({"3" * 64}))
    assert pypi.fill(again, read_cache=True).files == ["hashpkg-1.0.tar.gz"] and len(fake_pypi) == 1


def test_requirement_hashes_pick_the_release_of_a_range_as_pip_does(fake_pypi, monkeypatch):
    # pip filters every release a range allows by --hash before it picks one: pip 26.3 installs demo 1.0 for
    # `demo>=0.5 --hash=sha256:<1.0's file>` with demo 2.0 on the index. A bare name is read the same way.
    monkeypatch.setitem(
        FAKE_INDEX["hashpkg"], "2.0", [{"filename": "hashpkg-2.0-py3-none-any.whl", "digests": {"sha256": "4" * 64}}]
    )
    for spec in (">=0.5", None):
        pkg = pypi.fill(Package("hashpkg", None, spec=spec, origin="requirements.txt", hashes=frozenset({"3" * 64})))
        assert (pkg.version, pkg.files, pkg.error) == ("1.0", ["hashpkg-1.0.tar.gz"], None)
    # No release has a listed file: pip downloads its pick of the newest and refuses its hash.
    pkg = pypi.fill(Package("hashpkg", None, spec=">=0.5", origin="requirements.txt", hashes=frozenset({"9" * 64})))
    assert pkg.error == "none of the hashes in requirements.txt matches a file of hashpkg 2.0"


@pytest.mark.parametrize("simple", [False, True])
def test_older_releases_one_python_can_take_dont_split_identical_rows(
    fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple
):
    # 1.0 needs Python < 3.13, so the two Pythons' fallbacks differ, but both pick 2.0 with the same files: one row.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        FAKE_INDEX,
        "coal",
        {
            "1.0": [{"filename": "coal-1.0-py3-none-any.whl", "requires_python": "<3.13"}],
            "2.0": ["coal-2.0-py3-none-any.whl"],
        },
    )
    args = ["--index-url", "https://private.example/simple"] if simple else []
    assert main(["coal>=1", "-p", "3.12,3.13", "-t", "linux", "--json", *args]) == 0
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["version"] == "2.0"


def test_a_bare_name_falls_back_per_python(fake_pypi, capsys, tmp_path, monkeypatch):
    # A bare name is resolved once for every Python: 1.0's macOS wheel needs Python >= 3.10, so 3.12 may fall back to
    # it (unknown), and it must not be filtered out by the first Python, 3.9.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        FAKE_INDEX,
        "macback",
        {
            "1.0": [{"filename": "macback-1.0-cp312-cp312-macosx_11_0_arm64.whl", "requires_python": ">=3.10"}],
            "2.0": ["macback-2.0-cp312-cp312-manylinux_2_17_x86_64.whl"],
        },
    )
    main(["macback", "-p", "3.9,3.12", "-t", "macos-arm64", "--json"])
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["results"]["3.12 macos-arm64"] == "unknown"


def test_no_binary_has_no_wheel_to_fall_back_to(fake_pypi, capsys, tmp_path, monkeypatch):
    # With --no-binary nobin, 1.0's Linux wheel isn't a candidate either: pip fails, so it stays missing.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        FAKE_INDEX,
        "nobin",
        {
            "1.0": ["nobin-1.0-cp313-cp313-manylinux_2_17_x86_64.whl"],
            "2.0": ["nobin-2.0-cp313-cp313-win_amd64.whl"],
        },
    )
    (tmp_path / "requirements.txt").write_text("--no-binary nobin\nnobin>=1.0\n", encoding="utf-8")
    main(["requirements.txt", "-p", "3.13", "-t", "linux-x86_64", "--json"])
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["results"]["linux-x86_64"] == "missing"


def test_a_pre_release_with_a_file_here_counts_as_a_fallback(fake_pypi, capsys, tmp_path, monkeypatch):
    # pip takes 1.5b1, the only release with a macOS wheel, since no final release fits there: not `missing`.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        FAKE_INDEX,
        "prefall",
        {
            "1.0": ["prefall-1.0-cp313-cp313-manylinux_2_17_x86_64.whl"],
            "1.5b1": ["prefall-1.5b1-cp313-cp313-macosx_11_0_arm64.whl"],
            "2.0": ["prefall-2.0-cp313-cp313-manylinux_2_17_x86_64.whl"],
        },
    )
    main(["prefall>=1", "-p", "3.13", "-t", "macos-arm64", "--json"])
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["results"]["macos-arm64"] == "unknown"


def test_bare_name_api_and_cli_report_same_range_fallback(fake_pypi, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        FAKE_INDEX,
        "apifallback",
        {
            "1.0": ["apifallback-1.0-cp313-cp313-macosx_11_0_arm64.whl"],
            "2.0": ["apifallback-2.0-cp313-cp313-manylinux_2_17_x86_64.whl"],
        },
    )
    targets = wheelgap.make_targets(python="3.13", platforms=["macos-arm64", "linux-x86_64", "win-amd64"])
    result = wheelgap.check_package("apifallback", targets=targets)
    main(["apifallback", "-p", "3.13", "-t", "macos-arm64,linux-x86_64,win-amd64", "--json", "--explain"])
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["results"] == {"macos-arm64": "unknown", "linux-x86_64": "wheel", "win-amd64": "missing"}
    assert result.statuses == {target: Status(row["results"][target.platform]) for target in targets}
    assert result.unknown_reasons[targets[0]] == row["unknown_reasons"]["macos-arm64"]
    pinned = wheelgap.check_package("apifallback", "2.0", targets=targets)
    assert pinned.statuses[targets[0]] is Status.MISSING
    assert not pinned.unknown_reasons


@pytest.mark.parametrize("simple", [False, True])
def test_marker_group_checks_fallback_against_intersected_ranges(
    fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        FAKE_INDEX,
        "markfallback",
        {
            "1.0": [
                "markfallback-1.0-cp313-cp313-macosx_11_0_arm64.whl",
                "markfallback-1.0-cp313-cp313-manylinux_2_17_x86_64.whl",
            ],
            "2.0": ["markfallback-2.0-cp313-cp313-win_amd64.whl"],
        },
    )
    (tmp_path / "requirements.txt").write_text(
        'markfallback>=1\nmarkfallback>=2; sys_platform == "darwin"\n', encoding="utf-8"
    )
    index = ["--index-url", "https://private.example/simple"] if simple else []
    main(["requirements.txt", "-p", "3.13", "-t", "macos-arm64,linux-x86_64,win-amd64", "--json", *index])
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["version"] == "2.0"
    assert row["results"] == {"macos-arm64": "missing", "linux-x86_64": "unknown", "win-amd64": "wheel"}


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize("allow_older", [False, True])
def test_hashed_range_only_falls_back_to_a_listed_hash(
    fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple, allow_older
):
    monkeypatch.chdir(tmp_path)
    older, newest = "a" * 64, "b" * 64
    monkeypatch.setitem(
        FAKE_INDEX,
        "hashfallback",
        {
            "1.0": [
                {"filename": "hashfallback-1.0-cp313-cp313-macosx_11_0_arm64.whl", "digests": {"sha256": older}},
                {"filename": "hashfallback-1.0-cp313-cp313-win_amd64.whl", "digests": {"sha256": "c" * 64}},
            ],
            "2.0": [
                {"filename": "hashfallback-2.0-cp313-cp313-manylinux_2_17_x86_64.whl", "digests": {"sha256": newest}}
            ],
        },
    )
    hashes = f"--hash=sha256:{newest}" + (f" --hash=sha256:{older}" if allow_older else "")
    (tmp_path / "requirements.txt").write_text(f"hashfallback>=1 {hashes}\n", encoding="utf-8")
    index = ["--index-url", "https://private.example/simple"] if simple else []
    main(["requirements.txt", "-p", "3.13", "-t", "macos-arm64,linux-x86_64,win-amd64", "--json", *index])
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["version"] == "2.0"
    assert row["results"] == {
        "macos-arm64": "unknown" if allow_older else "missing",
        "linux-x86_64": "wheel",
        "win-amd64": "missing",
    }


@pytest.mark.parametrize("simple", [False, True])
def test_hashed_range_falls_back_to_a_file_the_index_gives_no_hash_for(
    fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple
):
    # As pip does (_filter_hashes), a file with no sha256 from the index isn't left out: pip checks it after the
    # download, so an older release's file with no digest may install where the chosen release has none.
    monkeypatch.chdir(tmp_path)
    newest = "b" * 64
    monkeypatch.setitem(
        FAKE_INDEX,
        "nodigest",
        {
            "1.0": [{"filename": "nodigest-1.0-cp313-cp313-win_amd64.whl"}],
            "2.0": [{"filename": "nodigest-2.0-cp313-cp313-manylinux_2_17_x86_64.whl", "digests": {"sha256": newest}}],
        },
    )
    (tmp_path / "requirements.txt").write_text(f"nodigest>=1 --hash=sha256:{newest}\n", encoding="utf-8")
    index = ["--index-url", "https://private.example/simple"] if simple else []
    main(["requirements.txt", "-p", "3.13", "-t", "linux-x86_64,win-amd64", "--json", *index])
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["version"] == "2.0"
    assert row["results"] == {"linux-x86_64": "wheel", "win-amd64": "unknown"}


@pytest.mark.parametrize("simple", [False, True])
def test_shared_range_row_uses_fallback_for_each_python(fake_pypi, fake_simple, capsys, tmp_path, monkeypatch, simple):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(
        FAKE_INDEX,
        "pyfallback",
        {
            "1.0": [{"filename": "pyfallback-1.0-py3-none-any.whl", "requires_python": ">=3.13"}],
            "2.0": ["pyfallback-2.0-py3-none-win_amd64.whl"],
        },
    )
    index = ["--index-url", "https://private.example/simple"] if simple else []
    main(["pyfallback>=1", "-p", "3.12,3.13", "-t", "linux-x86_64", "--json", *index])
    (row,) = json.loads(capsys.readouterr().out)["packages"]
    assert row["results"] == {"3.12 linux-x86_64": "missing", "3.13 linux-x86_64": "unknown"}
