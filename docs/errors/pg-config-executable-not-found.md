# pg_config executable not found

You see this while installing `psycopg2` from source:

```text
Error: pg_config executable not found.
pg_config is required to build psycopg2 from source.
```

`pg_config` comes with PostgreSQL's development files. The error means pip is
building `psycopg2` instead of installing a wheel, and the build cannot find
those files. On Linux and macOS that is the normal case: the 2.8 and 2.9
releases of `psycopg2` on PyPI have Windows wheels and an sdist, nothing else.
On Windows it happens when the pinned release has no wheel for your Python
version, or when Python is the ARM64 or 32-bit build.

## Check the failed install

This reproduction used CPython 3.15.2 on Windows x86-64. `psycopg2==2.9.9`
has Windows wheels through CPython 3.12, but none for 3.15:

```console
$ python -m pip install --no-cache-dir --no-deps --verbose "psycopg2==2.9.9" 2>&1 | tee pip-log.txt
...
Error: pg_config executable not found.
...
ERROR: Failed to build 'psycopg2' when getting requirements to build wheel
```

Ask wheelgap what failed and why:

```console
$ uvx wheelgap --from-log pip-log.txt -p 3.15 -t win-amd64 --explain
wheelgap 0.19.0 · install log · 1 package · Python 3.15

package   version  win-amd64
psycopg2  2.9.9    ● source

psycopg2 2.9.9 on win-amd64: ● source
  psycopg2-2.9.9-cp312-cp312-win_amd64.whl  built for cp312-cp312, not CPython 3.15
  ...
```

To check the pin and see releases that have a wheel, run:

```console
$ uvx wheelgap "psycopg2==2.9.9" -p 3.15 -t win-amd64 --explain --suggest
...
psycopg2 2.9.9 -> 2.9.13 has wheels for win-amd64
```

## Fix it

**On Linux or macOS** (a Docker image, a Mac), no current `psycopg2` release
has a wheel, so upgrading it won't help. Install `psycopg2-binary` instead: the
same code, published by the same project as wheels for Linux (glibc and musl),
macOS and Windows. Check that it covers your Python and platforms before you
switch:

```console
$ uvx wheelgap "psycopg2-binary==2.9.13" -p 3.15 -t linux-x86_64,musl-aarch64,macos-arm64
```

New code can also move to psycopg 3 (`psycopg[binary]`), which has wheels for
the same platforms. Both binary packages bundle their own libpq and OpenSSL,
and psycopg's docs suggest building from source for production; if that matters
to you, see the last paragraph on this page.

**On Windows**, try a release with a compatible wheel first. For this example,
`psycopg2==2.9.13` has a `cp315-win_amd64` wheel. Update your project's
dependency pin to that release, then regenerate its lockfile if you use one.

If you must keep `psycopg2==2.9.9` on Windows, use a Python version it has a
wheel for, such as CPython 3.12. To prevent pip from falling back to a source
build, require wheels explicitly:

```console
$ python -m pip install --only-binary=:all: "psycopg2==2.9.9"
```

**On Windows ARM64**, neither helps: every Windows wheel of `psycopg2` 2.9.13,
`psycopg2-binary` and psycopg 3's binary package is `win_amd64`. Use 64-bit x64
Python (it runs emulated on ARM, see [Windows on ARM](../windows-arm.md)) or build
from source. **With 32-bit Python** the current releases have no `win32` wheels
either, but `psycopg2==2.9.9` still has them, for CPython 3.7 to 3.12.
`-t win-arm64` or `-t win32` in the commands above shows it.

If you need to build from source, install PostgreSQL's development files and
make sure `pg_config` is on `PATH`. On Windows, the build also needs a working
C compiler and the PostgreSQL headers and libraries.

## Next

- [Failed building wheel on Alpine or ARM](../failed-building-wheel.md) for other
  ways to find packages that build from source.
- [Inputs](../inputs.md) for the package formats wheelgap can check.
