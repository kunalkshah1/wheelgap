<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/wheelgap/wheelgap/main/docs/logo/wheelgap-lockup-dark.png">
    <img alt="wheelgap" src="https://raw.githubusercontent.com/wheelgap/wheelgap/main/docs/logo/wheelgap-lockup.png" height="72">
  </picture>
</h1>

[![CI](https://github.com/wheelgap/wheelgap/actions/workflows/ci.yml/badge.svg)](https://github.com/wheelgap/wheelgap/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/wheelgap)](https://pypi.org/project/wheelgap/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/wheelgap/wheelgap/blob/main/LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![good first issues](https://img.shields.io/github/issues/wheelgap/wheelgap/good%20first%20issue?label=good%20first%20issues&color=7057ff)](https://github.com/wheelgap/wheelgap/labels/good%20first%20issue)

**Stop your Python dependencies from running their own build code when you install them.**

When a package has no prebuilt wheel for your platform, pip and uv build it from source: that runs the package's `setup.py` or build backend on your machine, slows your Docker builds, and can fail on slim and Alpine images without a compiler. Point wheelgap at your lockfile and the platforms you ship to (ARM servers, Alpine images, Windows on ARM, Python 3.15, free-threaded 3.14t) and it tells you which packages will build. `wheelgap lockdown` then prints the uv or pip settings that refuse every build except the ones you can't avoid yet:

```console
$ uvx wheelgap@latest lockdown uv.lock -p 3.13 -t linux-x86_64,linux-aarch64,macos-arm64,win-amd64
2 packages build from source when installed, running their own build code:
  forbiddenfruit 0.1.4   builds on every target → allowed below
  strict-no-cover 0.1.1  built from its git source → allowed below

To stop every other package from building, add these keys to the [tool.uv] table in pyproject.toml (start the table if there isn't one):

  no-build = true
  no-binary-package = ["forbiddenfruit", "strict-no-cover"]
...
```

That's pydantic-ai's 438-package lock (4 Dec 2026), and on Python 3.13 and those four platforms only 2 of its packages need to build. With `--fix`, wheelgap says how to close each gap: first the upgrade to an official release that has the wheel, with the command for your lockfile; then, only where you can't upgrade, an unofficial wheel from wheelgap's [gap wheel index](https://wheelgap.github.io/wheels/). Seeing `Failed building wheel` on Alpine or ARM? [Start here](https://wheelgap.github.io/wheelgap/failed-building-wheel/).

```console
$ uvx wheelgap@latest requirements.txt -p 3.15 -t linux-x86_64,win-amd64 --fix
wheelgap 0.19.0 · requirements.txt · 3 packages · Python 3.15

package     version  linux-x86_64  win-amd64
markupsafe  3.0.2    ● source      ● source
pyyaml      6.0.3    ● source      ● source
zstandard   0.25.0   ● source      ● source
...
--fix: 6 gaps (3 packages × their targets): 4 can be fixed by upgrading to an official release; 2 only by an unofficial gap wheel; 0 have no fix yet.

Upgrade: a newer official release has the wheel:
  markupsafe 3.0.2 -> 3.0.4: linux-x86_64, win-amd64
  pyyaml 6.0.3 -> 6.0.4: linux-x86_64, win-amd64
In requirements.txt, change the pins to markupsafe==3.0.4, pyyaml==6.0.4.
wheelgap doesn't resolve dependencies: the rest of them must allow these releases.

As a fallback, wheelgap's gap wheel index has unofficial wheels PyPI lacks (built by wheelgap from PyPI's sdist, not by the packages' maintainers) for:
  pyyaml 6.0.3: linux-x86_64 (if you can't upgrade pyyaml)
  zstandard 0.25.0: linux-x86_64, win-amd64
...
```

In 83 pinned projects from the 300 most-starred Python repositories, 82% of the Python 3.15 gaps on Linux x86-64 were stale pins like these: the release with the wheel was already out. For a `uv.lock`, `--fix` prints the `uv lock --upgrade-package` command instead. Gap wheels are built twice from the sdist on PyPI, published only if both builds are byte-for-byte identical, and installed and imported on a fresh machine first ([how they're made](https://wheelgap.github.io/wheels/)).

New to this? The [Python 3.15 readiness how-to](https://wheelgap.github.io/wheelgap/python-3-15-ready/) walks through one command and how to read its output.

🔎 **Try it on any public repo, in your browser: [wheelgap.github.io/tracker/check](https://wheelgap.github.io/tracker/check/).** Paste a GitHub repository. It reads the lockfile, works out the platforms the repo ships to from its CI and Dockerfiles, and lists every dependency with no prebuilt wheel there, with the release that fixes it. Nothing to install.

📊 **[Wheel coverage for the top 5,000 PyPI packages](https://wheelgap.github.io/tracker/)**, by platform and Python version, updated nightly.

🧪 **Where the top packages stand on [Windows on ARM](https://wheelgap.github.io/tracker/platforms/windows-arm/) and [free-threaded Python](https://wheelgap.github.io/tracker/platforms/free-threaded/)**: for each popular package still missing those wheels, how it builds them, whether an open pull request already adds them, and, where it's been tried, whether that pull request's own build settings produce wheels on a real Windows ARM runner (and pass its own tests, if it has them) or a 3.14t build that keeps the GIL off on import, as the run reported. With [Python's platform shifts since 2019](https://wheelgap.github.io/tracker/platforms/history/), rebuilt from PyPI's release history.

📚 **[Case studies](https://wheelgap.github.io/wheelgap/case-studies/)**: what wheelgap found in FastAPI, pydantic, Poetry, PDM, Streamlit, Typer and other projects, each pinned to a commit you can re-run.

![wheelgap demo](https://raw.githubusercontent.com/wheelgap/wheelgap/main/docs/demo.gif)

📖 **Documentation: [wheelgap.github.io/wheelgap](https://wheelgap.github.io/wheelgap/)**, with a reference for every [flag](https://wheelgap.github.io/wheelgap/cli/), [input format](https://wheelgap.github.io/wheelgap/inputs/), [config key](https://wheelgap.github.io/wheelgap/configuration/) and [output format](https://wheelgap.github.io/wheelgap/output/).

## Install and run (under 30 seconds)

With [uv](https://docs.astral.sh/uv/):

```bash
uvx wheelgap@latest
```

`@latest` makes uv fetch the newest release; plain `uvx wheelgap` can run an older copy it cached before.

Or with pipx:

```bash
pipx run wheelgap
```

Or install it: `pip install wheelgap`.

Run either one in a project directory. It finds `uv.lock`, `pylock.toml`, `poetry.lock`, `pdm.lock`, `Pipfile.lock`, `requirements.txt`, `requirements.lock` or `pixi.lock` on its own. Without one of those it checks the dependencies in `pyproject.toml`, or the project's one requirements file under another name or in a subfolder, and says which file it read. [Getting started](https://wheelgap.github.io/wheelgap/getting-started/) walks through a first run.

## Usage

```bash
# Will my Alpine ARM image compile anything?
wheelgap -p 3.13 -t alpine-arm64

# Stop every package that doesn't have to from running its build code when you install
wheelgap lockdown uv.lock -p 3.13 -t linux-x86_64,linux-aarch64

# Is my stack ready for free-threaded Python 3.14?
wheelgap -p 3.14t -t all

# Several Pythons at once, Linux on both architectures
wheelgap uv.lock -p 3.12,3.13,3.14 -t linux-x86_64,linux-aarch64

# Check what a single-file script installs (PEP 723), or its lock from `uv lock --script`
wheelgap example.py --deps -t win-arm64
wheelgap example.py.lock -t win-arm64

# Diagnose failed pip, uv, Poetry or PDM (-v) wheel builds
wheelgap --from-log pip-install.log -p 3.13 -t win-arm64

# Resolve a version range separately for each Python
wheelgap "numpy>=1.26,<3" -p 3.9,3.13 -t linux

# Check the PyPI packages of a pixi project's `test` environment
wheelgap pixi.lock --environment test -p 3.13 -t linux-x86_64,macos-arm64

# No lockfile? Check packages directly (latest version, or pin one)
wheelgap psycopg2 uvloop numpy==2.3.4 -t windows,win-arm64

# ...and everything they install too, with the path to each gap
wheelgap mcp==2.3.0 --deps -t win-arm64 --explain

# On a Linux aarch64 machine: check exactly what pip resolved there, without installing it
python -m pip install --dry-run --ignore-installed --report report.json -r requirements.txt
wheelgap report.json -p 3.14 -t linux-aarch64

# Before a release: do the wheels you're about to upload cover every target
# the last release had one for?
wheelgap --dist dist -p 3.13 -t win-arm64,linux-aarch64

# Take the Python and platform from the final stage of a Dockerfile
# (a global `ARG PYTHON_VERSION=3.13` before the first FROM works too)
wheelgap --dockerfile Dockerfile

# FROM ubuntu, nvidia/cuda or any other image: say what to check with -p and -t
wheelgap --dockerfile Dockerfile -p 3.13 -t linux-x86_64 --glibc 2.39

# ...and check what it installs with RUN pip install -r requirements.txt
# or the direct dependencies of RUN pip install . from a copied pyproject.toml
wheelgap --dockerfile Dockerfile --dockerfile-inputs

# ...built with `docker build -f docker/Dockerfile .`? Name the build context too
wheelgap --dockerfile docker/Dockerfile --dockerfile-inputs --dockerfile-context .

# Machine-readable, for scripts and CI
wheelgap --json > wheelgap.json

# Why is it a gap? List each rejected wheel and the reason
wheelgap -t alpine-arm64 --explain
```

Write your defaults down once in `pyproject.toml` ([every key](https://wheelgap.github.io/wheelgap/configuration/)); command-line flags still win:

```toml
[tool.wheelgap]
python = ["3.13", "3.14t"]
targets = ["linux-x86_64", "linux-aarch64", "musl-aarch64"]
```

Not sure what to put there? `wheelgap --suggest-targets` reads the platforms your GitHub Actions, GitLab CI and Dockerfiles already name and suggests these lines ([how](https://wheelgap.github.io/wheelgap/targets/#suggest-targets)).

Each cell in the table is one of:

| cell | meaning |
| --- | --- |
| `✓` | a compatible wheel exists, so the install is fast |
| `● source` | no wheel, only an sdist, so it compiles at install time (needs a compiler, headers, time) |
| `✗ missing` | no wheel and no sdist, so the install fails |
| `–` | not installed on this target (environment markers exclude it, or the target selects another resolution) |
| `✓ bundled` | no wheel on PyPI, but Pyodide ships its own build (with `--pyodide-lock`) |

**Exit codes:** `0` no gaps, `1` gaps found, `2` bad input. `--fail-on missing` accepts source builds, `--ignore NAME` accepts a known gap, and `--exit-zero` never fails on gaps.

In `--json` output, `results` (and `rejected` and `via` with `--explain`) are keyed by target label: just the platform (`"linux-x86_64"`) when one Python is checked, or Python and platform (`"3.13 linux-x86_64"`) with several. The top-level `targets` list gives each target's `label`, `python` and `platform`, so a script can look the key up instead of building it:

```python
import json

data = json.load(open("wheelgap.json"))
key = next(t["label"] for t in data["targets"] if t["python"] == "3.13" and t["platform"] == "linux-x86_64")
```

Version ranges select the newest matching release whose `Requires-Python` permits each target Python. Different
resolutions appear in separate rows, including in JSON, with `n/a` for targets using another resolution. See
[version ranges](https://wheelgap.github.io/wheelgap/how-it-works/#version-ranges) for details.

`--explain` can also show the coverage tracker's notes (`--notes`), what a source build needs (`--build-info`), conda-forge builds that fit (`--conda-forge`), piwheels wheels for a Raspberry Pi gap (`--piwheels`) and the nearest newer release with wheels for a gap (`--suggest`). These are opt-in, since they send package names elsewhere ([which names](https://wheelgap.github.io/wheelgap/how-it-works/#pypi-origin)). `--suggest` is on by default when `--deps` resolved every input, since it already looked the whole tree up on PyPI; `--no-suggest` turns it off.

`--fix` says how to fix each gap, leading with the upgrade: the nearest newer release that has the wheel, with the command for your input (`uv lock --upgrade-package pyyaml` for a uv.lock, or the new pin), since most new-Python gaps are fixed that way; it looks those packages up on pypi.org, as `--suggest` does, and wheelgap doesn't resolve, so the rest of your dependencies must allow the release. For the rest, it lists the gaps an unofficial wheel on wheelgap's [gap wheel index](https://wheelgap.github.io/wheels/) fills (the [index page](https://wheelgap.github.io/wheels/#published_wheels) lists the targets it covers), with the `pyproject.toml` snippet for uv or the `--extra-index-url` line for pip. It reads the index's list in one request that names no package, and never changes the exit code ([how](https://wheelgap.github.io/wheelgap/recipes/#installing-from-the-gap-wheel-index)); `--print-gap-wheel-snippet` prints just that configuration for one uv.lock or requirements file, without writing it ([details](https://wheelgap.github.io/wheelgap/cli/#print-gap-wheel-snippet)).

The docs cover [inputs and dependency selection](https://wheelgap.github.io/wheelgap/inputs/), [`--explain`](https://wheelgap.github.io/wheelgap/output/#explain), [the `--json` schema](https://wheelgap.github.io/wheelgap/output/#json), [every flag](https://wheelgap.github.io/wheelgap/cli/) and the [recipes](https://wheelgap.github.io/wheelgap/recipes/) for multi-arch images, monorepos and free-threading readiness.

## Stop dependencies from running code at install

Installing a package from source runs that package's own build code on your machine, the way an npm install script does. pnpm now refuses those scripts unless you allow them; uv and pip can refuse to build too (uv's `no-build`, pip's `--only-binary :all:`), but turning that on breaks any install that needs a build somewhere you ship. `wheelgap lockdown` works out which packages really have to build on your targets and prints the settings that refuse every other build (the example at the top).

For a uv project, add `--write` to apply a complete plan to its local settings file. For a requirements file it prints `--only-binary :all:` and the `--no-binary` lines, in the order pip needs. A package with a wheel on some of your targets and a build on others can't be let through exactly, so it's named with `--fix`'s way out instead. `--lockdown-format env` (or `dockerfile`) prints a uv plan as environment variables for a CI job or a Dockerfile instead. Once the settings are in, `wheelgap --fail-on missing` in CI fails any change that adds an index package needing a build. A wheel-only install stops build code from running at install; it doesn't make a package safe. [Details](https://wheelgap.github.io/wheelgap/cli/#lockdown).

## Targets

`-t all` checks the eight common native platforms (`linux-x86_64`, `linux-aarch64`, `musl-x86_64`, `musl-aarch64`, `macos-arm64`, `macos-x86_64`, `win-amd64`, `win-arm64`), and `-t everything` adds the armv7l, ppc64le, s390x, riscv64 and i686 Linux targets (glibc and musl) and `win32`. Pyodide (`-t pyodide`), iOS and Android (`-t mobile`) are checked when you name them. Aliases (`alpine`, `windows`) and Docker names (`linux/arm64`) work too, and `wheelgap --list-targets` lists them all.

Python versions take a trailing `t` for free-threaded builds (`3.14t`). `--glibc`, `--musl` and `--macos` set the oldest system you deploy to, or `--distro ubuntu-22.04` takes it from a distro. The [targets page](https://wheelgap.github.io/wheelgap/targets/) has the wheel tags each target accepts, the floors, and new-Python readiness.

## In CI (GitHub Action)

Copy this workflow as it is; it works in public and private repositories:

```yaml
# .github/workflows/wheelgap.yml
name: wheelgap
on: pull_request
permissions:
  contents: read
  pull-requests: write  # for the comment only
jobs:
  wheels:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0  # the base branch's lockfile is read from git
          persist-credentials: false
      - uses: wheelgap/wheelgap@v0.19.0
        with:
          args: uv.lock -t linux-x86_64,linux-aarch64  # Python from .python-version; no such file? add -p 3.13
          compare-to: base  # fail only on gaps this pull request adds or makes worse
          comment: true  # one comment when something got worse, edited on later pushes
```

The Python comes from your project: a `.python-version` beside the lockfile, or `python` in `[tool.wheelgap]`. With a Dockerfile, use `args: uv.lock --dockerfile Dockerfile` instead, which takes the Python and platform from its base image. Either way, a pull request that only bumps the Python or the base image is checked on the new one. With neither, the step stops and says so. `-p 3.13` works too, but then a Python bump isn't seen.

A pull request fails only when it adds a package with a gap or makes one worse (a wheel that becomes a source build), for example a dependency bump that drops ARM wheels, or a move to a Python they have no wheel for. Gaps your main branch already has don't fail anything, so there's nothing to `--ignore`: only the new or worse ones are listed on the run's summary page, and `comment: true` posts them on the pull request once, then edits that comment ([details and permissions](https://wheelgap.github.io/wheelgap/ci/#compare-to)). A pull request that changes nothing it checks passes with no comment. For a summary-only gate, drop `comment: true` and `pull-requests: write`. That's a low-noise gate for Renovate and Dependabot bumps: it fails only on a new or worse gap, and its one comment, edited on each push, gives each gap's fix as `--fix` would (the upgrade that has the wheel and what to run, else an unofficial gap wheel), then says resolved once a push fixes it ([the gate](https://wheelgap.github.io/wheelgap/ci/#pr-gate)).

To check the whole lockfile instead, leave out `compare-to` and `comment` (and add `push` to `on:` to check your main branch too): the job then fails on every gap on a target you ship, and the gap table goes to the summary page (set `summary: false` to turn that off). For a release workflow, `dist: dist` runs `--dist` on the files about to be uploaded and fails when the release drops a platform's wheels. [CI](https://wheelgap.github.io/wheelgap/ci/) covers the Action, `--markdown`, `--junit`, `--sarif` and `--gitlab-code-quality` for GitLab merge request findings.

## With pre-commit

```yaml
repos:
  - repo: https://github.com/wheelgap/wheelgap
    rev: v0.19.0
    hooks:
      - id: wheelgap
```

The hook runs when a lockfile, requirements file, `pyproject.toml`, `uv.toml` or `.python-version` changes. Put your targets in `[tool.wheelgap]` in `pyproject.toml` so the hook checks the right platforms. The hook checks the lockfile in the repo's root; to check a script's lock (`example.py.lock`) instead, add `args: [example.py.lock]` and `files: ^example\.py(\.lock)?$` to the hook.

## From Python

```python
import wheelgap

targets = wheelgap.make_targets(python="3.13", platforms=["linux-aarch64", "musl-aarch64"])

result = wheelgap.check_package("numpy", "2.3.4", targets)  # looks the files up on PyPI
result.ok  # True if every target has a wheel
result.gaps  # the targets that don't

for r in wheelgap.check_lockfile("uv.lock", targets):  # markers and the uv graph respected
    print(r.name, r.version, [t.platform for t in r.gaps])
```

The [Python API](https://wheelgap.github.io/wheelgap/python-api/) page has every function and result attribute.

## With an AI coding agent

wheelgap ships a **`check-wheels` skill** that teaches coding agents to run it, read its JSON and suggest fixes. It follows the open [Agent Skills](https://agentskills.io/) format.

**Claude Code** (install from this repository as a plugin):

```text
/plugin marketplace add wheelgap/wheelgap
/plugin install wheelgap@wheelgap
```

**Codex, Cursor, GitHub Copilot and others:** run `npx skills add wheelgap/wheelgap`, or copy [`integrations/claude-code/skills/check-wheels/`](integrations/claude-code/skills/check-wheels/) into your project's `.agents/skills/` folder. For a Cursor project rule instead, copy [`integrations/cursor/wheelgap.mdc`](integrations/cursor/wheelgap.mdc) to `.cursor/rules/`.

**In your project's `AGENTS.md`:** a [copy-paste block](docs/agents.md#for-your-projects-agentsmd) tells Codex, Copilot's coding agent, Cursor, Jules, Amp and other agents that read `AGENTS.md` to run wheelgap when they change dependencies, with nothing to install but uv.

**As an MCP server:** `wheelgap-mcp` lets any agent that speaks the [Model Context Protocol](https://modelcontextprotocol.io/) call wheelgap as a tool, with read-only `check_package`, `check_lockfile`, `check_dockerfile`, `check_dist`, `diff_lockfiles`, `explain_install_failure`, `suggest_targets` and `list_targets` tools. For Claude Code:

```bash
claude mcp add wheelgap -- uvx --from wheelgap wheelgap-mcp
```

The [MCP setup guide](https://github.com/wheelgap/wheelgap/blob/main/docs/mcp.md) has the tools and a copy-paste snippet for Claude Code, Cursor, VS Code, Codex and Claude Desktop.

<!-- mcp-name: io.github.wheelgap/wheelgap -->

Contributing to wheelgap with an agent? See [AGENTS.md](https://github.com/wheelgap/wheelgap/blob/main/AGENTS.md).

## Comparing two lockfiles

```bash
wheelgap diff old/uv.lock uv.lock -p 3.13 -t linux-aarch64,musl-aarch64
wheelgap diff origin/main:uv.lock uv.lock -p 3.13 -t linux-aarch64   # the base branch's lockfile, no checkout needed
wheelgap diff mcp==2.2.0 mcp==2.3.0 --deps -t win-arm64   # compare full resolved PyPI trees
```

This checks both lockfiles and lists the packages that got worse on a target (a wheel that became a source build, say) and the new packages with gaps, so a dependency bump that drops a platform fails CI. It exits 1 if there are any, 0 if not, and 2 on bad input. See [`wheelgap diff`](https://wheelgap.github.io/wheelgap/diff/).

## How it works

- **Lockfiles are read offline.** `uv.lock` (and a script's `example.py.lock`), `pylock.toml`, `poetry.lock` and `pdm.lock` already record every file published for each pinned version. wheelgap parses the wheel filenames' tags with [`packaging`](https://packaging.pypa.io/) and checks them against the exact tag set each target accepts. That is the same logic pip and uv use to pick a wheel.
- **`requirements.txt`, `Pipfile.lock`, `pixi.lock`, `environment.yml`, `pyproject.toml`, a script's `# /// script` block and bare package names** are looked up on the PyPI JSON API (or your `--index-url`). wheelgap checks the requirements you give it and doesn't resolve dependencies, except for package names, requirements files, `environment.yml`, `pyproject.toml` and scripts with `--deps`, which resolves what they install per target from PyPI's metadata. For `pyproject.toml`, `--group NAME` also checks a PEP 735 dependency group and `--only-group NAME` checks just the named groups (no group is selected by default). If the file has groups but no `[project]` table, select a group explicitly with either flag.
- **Environment markers are respected.** A `pywin32 ; sys_platform == 'win32'` dependency won't show up as a Linux gap. For `uv.lock` the dependency graph is walked per target, so transitive platform-specific packages are handled too. A `uv.lock` limited by `[tool.uv] environments` is checked only where uv installs it: a target outside its environments is an error, not a list of false gaps.
- **No guessing.** Where wheelgap can't be sure, it says `unknown`, which counts as a gap, rather than guess.

[How it works](https://wheelgap.github.io/wheelgap/how-it-works/) covers version ranges, `--online` and `--offline`, the lookup cache and private indexes, and the [FAQ](https://wheelgap.github.io/wheelgap/faq/) answers "why does it say source when pip installs a wheel?".

## Why this exists

Missing wheels show up late, in the most expensive place:

- Your `python:3.13-alpine` image on an ARM runner takes 25 minutes because two transitive dependencies don't publish `musllinux_aarch64` wheels, and QEMU is compiling them.
- A build fails with `error: Microsoft Visual C++ 14.0 or greater is required` on a teammate's Snapdragon laptop.
- You try free-threaded Python 3.14t and half your stack quietly falls back to source builds, because `abi3` wheels don't apply there.

Sites like [pyreadiness.org](https://pyreadiness.org) and [free-threaded wheels](https://hugovk.github.io/free-threaded-wheels/) track the top few hundred packages. wheelgap checks your packages, at your pinned versions, for your targets, in about a second, and it can run in CI.

## Roadmap

wheelgap is growing into **caniuse for Python wheels**: an open map of which packages have wheels for which platforms. The CLI stays focused, and around it come a nightly tracker of the most-used PyPI packages, a community knowledge base of workarounds, and campaigns to help upstream projects ship missing wheels. **[Read the roadmap and join the discussion →](https://github.com/wheelgap/wheelgap/discussions/43)**

The [roadmap](https://github.com/wheelgap/wheelgap/labels/roadmap) and [help wanted](https://github.com/wheelgap/wheelgap/labels/help%20wanted) labels have more.

## Contributing

Contributions are welcome, and pull requests usually get a review within hours.

- **New here?** Issues labelled [good first issue](https://github.com/wheelgap/wheelgap/labels/good%20first%20issue) say which files to change and what to test.
- **Done one or two?** [help wanted](https://github.com/wheelgap/wheelgap/labels/help%20wanted) issues are bigger, and a good next step.

[CONTRIBUTING.md](https://github.com/wheelgap/wheelgap/blob/main/CONTRIBUTING.md) has the 3-command dev setup, or you can start in the browser with no setup:

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/wheelgap/wheelgap)

Questions are welcome in [Discussions](https://github.com/wheelgap/wheelgap/discussions).

## Contributors

wheelgap is created and maintained by [@patrickballard](https://github.com/patrickballard). These 79 people have had pull requests merged into wheelgap, [its tracker](https://github.com/wheelgap/tracker) or [the gap wheels](https://github.com/wheelgap/wheels). Thank you, all of you!

<!-- Everyone with a merged pull request in wheelgap/wheelgap, wheelgap/tracker, wheelgap/wheels or wheelgap/wheelgap.github.io, by GitHub login, sorted case-insensitively. To refresh, run this, then update the count above:
for r in wheelgap tracker wheels wheelgap.github.io; do gh pr list --repo wheelgap/$r --state merged --limit 1000 --json author --jq '.[].author | select(.is_bot|not) | .login'; done | grep -vx patrickballard | sort -fu
-->
[@200msEthan](https://github.com/200msEthan) ·
[@Aaqibhafeezkhan](https://github.com/Aaqibhafeezkhan) ·
[@AdityaSreevatsaK](https://github.com/AdityaSreevatsaK) ·
[@amalsaidov](https://github.com/amalsaidov) ·
[@amroquqa99-art](https://github.com/amroquqa99-art) ·
[@An-2k5](https://github.com/An-2k5) ·
[@arpanjot-coding](https://github.com/arpanjot-coding) ·
[@ayushgupta-15](https://github.com/ayushgupta-15) ·
[@benjibunbun](https://github.com/benjibunbun) ·
[@bouhafara](https://github.com/bouhafara) ·
[@chirag-gupta7](https://github.com/chirag-gupta7) ·
[@chiragjangiir](https://github.com/chiragjangiir) ·
[@cisheengai](https://github.com/cisheengai) ·
[@CyberKun](https://github.com/CyberKun) ·
[@Daiyuanranfeng](https://github.com/Daiyuanranfeng) ·
[@dev-burnern](https://github.com/dev-burnern) ·
[@dianatofficial](https://github.com/dianatofficial) ·
[@Dikshant-Neupane](https://github.com/Dikshant-Neupane) ·
[@draarivpatel-ui](https://github.com/draarivpatel-ui) ·
[@duan-n2d](https://github.com/duan-n2d) ·
[@durgaprasad-mr](https://github.com/durgaprasad-mr) ·
[@emirhan8180](https://github.com/emirhan8180) ·
[@enidchen0125](https://github.com/enidchen0125) ·
[@fadiuniv1](https://github.com/fadiuniv1) ·
[@fbirds5230](https://github.com/fbirds5230) ·
[@Franky100-pig](https://github.com/Franky100-pig) ·
[@GabrielVarao](https://github.com/GabrielVarao) ·
[@Golden007-prog](https://github.com/Golden007-prog) ·
[@Gorkem-Taha](https://github.com/Gorkem-Taha) ·
[@gouthm04](https://github.com/gouthm04) ·
[@H0ozsed](https://github.com/H0ozsed) ·
[@Himanshu-Sharma12](https://github.com/Himanshu-Sharma12) ·
[@HiZhenyu](https://github.com/HiZhenyu) ·
[@jamesyshd19-cmyk](https://github.com/jamesyshd19-cmyk) ·
[@jay23606](https://github.com/jay23606) ·
[@jwalith4418-Mj](https://github.com/jwalith4418-Mj) ·
[@khizer-flow](https://github.com/khizer-flow) ·
[@kragent66-glitch](https://github.com/kragent66-glitch) ·
[@kunalkshah1](https://github.com/kunalkshah1) ·
[@kushaldave002](https://github.com/kushaldave002) ·
[@LetMeSleep8h](https://github.com/LetMeSleep8h) ·
[@Lorenzo-grt](https://github.com/Lorenzo-grt) ·
[@m94azm](https://github.com/m94azm) ·
[@MAD1IZJOD](https://github.com/MAD1IZJOD) ·
[@mamoun123121314](https://github.com/mamoun123121314) ·
[@mitali4410](https://github.com/mitali4410) ·
[@moelomda](https://github.com/moelomda) ·
[@Mr45401](https://github.com/Mr45401) ·
[@Mugunth007](https://github.com/Mugunth007) ·
[@Nandaninaulaa](https://github.com/Nandaninaulaa) ·
[@Niranjan-cyber](https://github.com/Niranjan-cyber) ·
[@nodearray](https://github.com/nodearray) ·
[@nxxis](https://github.com/nxxis) ·
[@O1sumitkumar](https://github.com/O1sumitkumar) ·
[@P-r-e-m-i-u-m](https://github.com/P-r-e-m-i-u-m) ·
[@preetamvr1595](https://github.com/preetamvr1595) ·
[@qiaobochi040726-source](https://github.com/qiaobochi040726-source) ·
[@Rainyyyyyyy111](https://github.com/Rainyyyyyyy111) ·
[@RIC646](https://github.com/RIC646) ·
[@rohan4naik](https://github.com/rohan4naik) ·
[@RohanVolety](https://github.com/RohanVolety) ·
[@s1reyash](https://github.com/s1reyash) ·
[@Sakibpedia](https://github.com/Sakibpedia) ·
[@sandeshbagmare](https://github.com/sandeshbagmare) ·
[@sarankumar1325](https://github.com/sarankumar1325) ·
[@SatriaBagusNurhadianto](https://github.com/SatriaBagusNurhadianto) ·
[@Seyamalam](https://github.com/Seyamalam) ·
[@shounakjoshi88-a11y](https://github.com/shounakjoshi88-a11y) ·
[@Sonike](https://github.com/Sonike) ·
[@sundaysebasidian-byte](https://github.com/sundaysebasidian-byte) ·
[@Swarneil1905](https://github.com/Swarneil1905) ·
[@tyza66](https://github.com/tyza66) ·
[@Vansh170707](https://github.com/Vansh170707) ·
[@Vansh300901](https://github.com/Vansh300901) ·
[@Vietpr](https://github.com/Vietpr) ·
[@volt69506-eng](https://github.com/volt69506-eng) ·
[@X6M-Work](https://github.com/X6M-Work) ·
[@YSWFelicity](https://github.com/YSWFelicity) ·
[@YVTOMAZ](https://github.com/YVTOMAZ)

[![wheelgap's contributors](https://contrib.rocks/image?repo=wheelgap/wheelgap)](https://github.com/wheelgap/wheelgap/graphs/contributors)

## License

[MIT](https://github.com/wheelgap/wheelgap/blob/main/LICENSE)
