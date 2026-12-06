# OpenAI Python SDK: three optional dependency pins on Python 3.15

The [OpenAI Python SDK](https://github.com/openai/openai-python) has a scheduled compatibility job that installs
all extras before running smoke tests. At
[`3098933be4ed4bd7fb4f7261679a8fc5c4fe8f26`](https://github.com/openai/openai-python/tree/3098933be4ed4bd7fb4f7261679a8fc5c4fe8f26),
**wheelgap 0.18.0** found wheels for all 73 checked packages on CPython 3.14. On CPython 3.15, the same selection
has three pins with source distributions and no compatible wheels. PyPI comparisons were made on 6 December 2026.

## Match the compatibility job

The [workflow](https://github.com/openai/openai-python/blob/3098933be4ed4bd7fb4f7261679a8fc5c4fe8f26/.github/workflows/ci.yml#L322-L369)
runs on `ubuntu-latest` and uses `uv sync --locked --all-extras`. It marks 3.15 experimental and allows builds in
that job. This study models the Linux x86_64 runner with a glibc 2.39 floor and checks 3.14 and 3.15 from the matrix.
The project's [uv settings](https://github.com/openai/openai-python/blob/3098933be4ed4bd7fb4f7261679a8fc5c4fe8f26/pyproject.toml#L89-L97)
select the `dev` and `pydantic-v2` groups by default.

Download the pinned files into an empty directory and run the lockfile scan.

```bash
base=https://raw.githubusercontent.com/openai/openai-python/3098933be4ed4bd7fb4f7261679a8fc5c4fe8f26
curl -fL "$base/uv.lock" -o uv.lock
curl -fL "$base/pyproject.toml" -o pyproject.toml
uvx --from wheelgap==0.18.0 wheelgap uv.lock --all-extras \
  -p 3.14 -p 3.15 -t linux-x86_64 --glibc 2.39 --offline --explain --color never
```

The combined scan exits 1. The table excerpt shows that only the 3.15 column has gaps.

```text
wheelgap 0.18.0 · uv.lock · 73 packages · Python 3.14, 3.15

package                    version  3.14 linux-x86_64  3.15 linux-x86_64
cffi (via sounddevice +2)  2.0.0    ✓                  ● source
numpy                      2.4.6    ✓                  ● source
pandas                     2.3.3    ✓                  ● source
```

The editable `openai` checkout is reported separately as skipped. This scan checks the dependency wheels recorded
in the lockfile. It does not build the SDK or run the job's smoke tests.

## Which extras expose the gaps?

For each row below, run the following command and append the selection in the first column.

```bash
uvx --from wheelgap==0.18.0 wheelgap uv.lock -p 3.15 -t linux-x86_64 \
  --glibc 2.39 --offline --explain --color never
```

| Selection to append | Package rows | Source builds |
| --- | ---: | --- |
| `--no-dev` | 13 | None |
| `--no-dev --extra datalib` | 19 | NumPy and pandas |
| `--no-dev --extra voice_helpers` | 17 | NumPy and cffi |

Here `--no-dev` drops the `dev` group and keeps the default `pydantic-v2` group. The
[extras](https://github.com/openai/openai-python/blob/3098933be4ed4bd7fb4f7261679a8fc5c4fe8f26/pyproject.toml#L42-L55)
show why these pins enter the selection. Both extras ask for NumPy, `datalib` also asks for pandas, and
`voice_helpers` reaches cffi through `sounddevice`. The full CI selection has additional paths to cffi.
For each selection, the package names and versions matched the output of uv 0.13.13's
`uv export --frozen --no-emit-project --no-hashes` with the same flags, after filtering its markers for the target.

## Check the pins and candidate upgrades with pip

The `--explain` output shows each pin's `cp314-cp314` Linux wheel rejected on CPython 3.15 because its Python
and ABI tags only fit CPython 3.14. To see the candidates shown below, replace `--offline` with `--suggest` in
the combined scan.

| Package | Locked version | Newer version suggested with a 3.15 wheel |
| --- | --- | --- |
| cffi | 2.0.0 | 2.1.0 |
| NumPy | 2.4.6 | 2.5.2 |
| pandas | 2.3.3 | 3.0.6 |

The wheel-only dry run below uses pip 26.3 and the manylinux tags for the same glibc floor. Each locked pin had a
wheel on 3.14 and returned `No matching distribution found` on 3.15. Each suggested version had a
`cp315-cp315` wheel on 3.15.

```bash
platforms=()
for minor in $(seq 39 -1 5); do
  platforms+=(--platform "manylinux_2_${minor}_x86_64")
done
platforms+=(--platform manylinux2014_x86_64 --platform manylinux2010_x86_64 --platform manylinux1_x86_64)
uvx --from pip==26.3 pip --isolated install --dry-run --ignore-installed \
  --no-deps --only-binary=:all: --index-url https://pypi.org/simple \
  --python-version 3.15 --implementation cp --abi cp315 "${platforms[@]}" 'cffi==2.0.0'
```

Repeat for the other pins and suggested versions. For 3.14, use `--python-version 3.14 --abi cp314`.
The newer releases are candidates to try in a future lock update. These checks establish wheel availability for
each release in isolation. A joint update still needs to satisfy the SDK's constraints and uv's release-age
policy, followed by the SDK's own compatibility tests. pandas 3.0.6 is a major-version upgrade, and NumPy 2.5.2
needs Python 3.12 or later (pandas 3.0.6 needs 3.11), while the SDK supports Python 3.10 or later.
