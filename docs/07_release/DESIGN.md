# Phase 07: release — design

**Status:** built: 790 tests pass (11 new), mypy clean on darwin and win32, `check_dist.py` and `check_installed.py` checked on a local build, the workflow passes the GitHub schema check. The workflow has not run on GitHub yet. See §8. Phase 07 of [INTENT.md §9](../INTENT.md#9-order-of-work).
Requirement: R-NF-1 (one package for every platform), and a way to give a
fixed version to IntegratedViewer.

## 1. Summary

A tag `v<version>` starts a release workflow. The workflow builds the
package one time, tests the built wheel on every platform, and attaches the
wheel and the sdist to a GitHub Release. There is no PyPI upload.

The library is pure Python. One wheel, `py3-none-any`, installs on every
platform. The platform parts are in the dependencies, and
`scripts/check_wheels.py` checks them already. Thus the workflow builds one
time, and tests the same file on each platform.

| | As-is | To-be |
|---|---|---|
| Release | None. A user installs from a path to a checkout | A tag `v0.1.0` gives a GitHub Release with `remotefilesystem-0.1.0-py3-none-any.whl` and `remotefilesystem-0.1.0.tar.gz` |
| Build | Not done in CI | One `uv build` on `ubuntu-latest` |
| Test of the package | CI tests the source tree only | The built wheel is installed in a clean environment and the tests run on it, on 3 OS × Python 3.12 and 3.13 |
| Version | `0.1.0` in `pyproject.toml`, not checked | The tag must agree with `pyproject.toml`, or the release stops |
| Package contents | Not checked | `scripts/check_dist.py` checks the wheel tag, the modules, `py.typed`, and that no tests or scripts are in it |
| Type information | No `py.typed`: mypy in IV does not use the types of the library | `src/remotefilesystem/py.typed` |
| `description` | `Add your description here` | One real line |
| Install from a release | Not written | README: install from the release wheel URL, or from a git tag |

### 1.1 Philosophy

- Build one time; test and ship the same file.
- Test the package as a user installs it, not the source tree.
- The tag is the trigger; `pyproject.toml` is the truth for the version.
- Stop the release at the first failed check; publish nothing partial.
- Give the workflow the smallest permissions it needs.
- No new run-time dependency, and no stored secret.
- Checks are plain functions, tested with fakes.

## 2. High-level design

```mermaid
sequenceDiagram
    participant Dev as Developer
    participant GH as GitHub
    participant B as build job (ubuntu)
    participant T as test-wheel jobs (3 OS x 2 Python)
    participant R as release job (ubuntu)

    Dev->>GH: git push origin v0.1.0
    GH->>B: start (tag v0.1.0)
    B->>B: uv build
    B->>B: check_dist.py dist/ --tag v0.1.0
    B->>GH: upload artifact "dist"
    GH->>T: start, after build
    T->>GH: download artifact "dist"
    T->>T: uv sync --no-install-project, uv pip install the wheel
    T->>T: check that remotefilesystem comes from site-packages
    T->>T: pytest, mypy on tests
    GH->>R: start, after every test-wheel job passes
    R->>GH: download artifact "dist"
    R->>GH: gh release create v0.1.0 dist/* --verify-tag --generate-notes
```

If one job fails, the release job does not start, and no release is made.

## 3. Low-level design

### 3.1 `.github/workflows/release.yml`

- Trigger: `push` of tags `v*`, and `workflow_dispatch` with an input `tag`
  (to run again on a tag that exists).
- Top-level `permissions: contents: read`. Only the `release` job has
  `contents: write`.
- `concurrency: release-${{ tag }}`, `cancel-in-progress: false`.
- Job `build` (`ubuntu-latest`):
  1. `actions/checkout@v4` at the tag; `astral-sh/setup-uv@v6`.
  2. `uv build` (it writes `dist/`).
  3. `uv run scripts/check_dist.py dist --tag <tag>`.
  4. `actions/upload-artifact@v4`, name `dist`, path `dist/`, `if-no-files-found: error`.
- Job `test-wheel` (`needs: build`), matrix `os` × `python`, as in `ci.yml`,
  `fail-fast: false`:
  1. Checkout at the tag (for `tests/` and `scripts/mock-server/`); setup-uv.
  2. Download the artifact `dist`.
  3. `uv sync --python <python> --no-install-project` (dev group, without the project).
  4. `uv pip install dist/*.whl` (bash shell, so the glob works on Windows).
  5. `uv run --no-sync python scripts/check_installed.py`: the module file is
     under `site-packages`, not under `src/`.
  6. `uv run --no-sync pytest -q`.
  7. `uv run --no-sync mypy tests` (the types come from the installed `py.typed` package).
- Job `release` (`needs: test-wheel`, `ubuntu-latest`, `contents: write`):
  1. Download the artifact `dist`.
  2. `gh release create <tag> dist/* --verify-tag --generate-notes`, with
     `--prerelease` when the version has `a`, `b`, `rc` or `dev`.
     `GH_TOKEN: ${{ github.token }}`.

`ci.yml` does not change.

### 3.2 `scripts/check_dist.py`

```mermaid
classDiagram
    class DistReport {
        +errors: list~str~
        +ok() bool
    }
    class check_dist {
        +project_version(pyproject: Path) str
        +tag_version(tag: str) str
        +check(dist_dir: Path, version: str, source_modules: set~str~) DistReport
        +source_modules(src: Path) set~str~
        +main(argv) int
    }
    check_dist --> DistReport
```

Checks, each a line in `DistReport.errors` when it fails:

1. The tag is `v` plus the version in `pyproject.toml` (PEP 440 normalized on both sides).
2. `dist/` has exactly one wheel and one sdist, and both carry the version.
3. The wheel tag is `py3-none-any`.
4. The wheel has every `.py` file of `src/remotefilesystem/`, and
   `remotefilesystem/py.typed`.
5. The wheel has no `tests/`, `scripts/`, `docs/`, `example/`, `__pycache__`
   or `.pyc`.
6. The `METADATA` of the wheel has `Requires-Python: >=3.12` and the
   dependencies of `pyproject.toml`.

Standard library only (`zipfile`, `tarfile`, `tomllib`, `re`). The script
has a PEP 723 header with no dependencies, as `check_wheels.py` has.

### 3.3 `scripts/check_installed.py`

About ten lines: import `remotefilesystem`; fail with exit code 1 if its
`__file__` is not under a `site-packages` folder, or if `py.typed` is not
next to it. Print the path and the version from `importlib.metadata`.

## 4. Pseudo code

```python
# scripts/check_dist.py
def tag_version(tag):
    if not tag.startswith("v"): raise ValueError("a release tag starts with v")
    return normalize(tag[1:])

def check(dist_dir, version, source_modules, requires):
    report = DistReport([])
    wheels = list(dist_dir.glob("*.whl")); sdists = list(dist_dir.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        report.errors.append(f"dist has {len(wheels)} wheels and {len(sdists)} sdists, not 1 and 1")
        return report
    name, wheel_version, tag = parse_wheel_name(wheels[0].name)
    if wheel_version != version: report.errors.append(...)
    if tag != "py3-none-any": report.errors.append(...)
    names = set(zipfile.ZipFile(wheels[0]).namelist())
    for module in source_modules:                     # "remotefilesystem/cache/_db.py", ...
        if module not in names: report.errors.append(f"missing {module}")
    if "remotefilesystem/py.typed" not in names: report.errors.append("missing py.typed")
    for name in names:
        if is_forbidden(name): report.errors.append(f"must not ship {name}")
    metadata = read_metadata(wheels[0])
    check Requires-Python and Requires-Dist against requires
    return report

def main(argv):
    dist_dir, tag = parse(argv)
    version = project_version(Path("pyproject.toml"))
    errors = []
    if tag_version(tag) != version: errors.append(f"tag {tag} does not agree with version {version}")
    errors += check(dist_dir, version, source_modules(Path("src")), requires_of(pyproject)).errors
    for e in errors: print("error:", e)
    print("dist is good" if not errors else f"{len(errors)} problems")
    return 1 if errors else 0
```

## 5. Files to change

| File | Change |
|---|---|
| `.github/workflows/release.yml` | New. §3.1 |
| `scripts/check_dist.py` | New. §3.2 |
| `scripts/check_installed.py` | New. §3.3 |
| `src/remotefilesystem/py.typed` | New, empty |
| `pyproject.toml` | `description = "Read files in remote archives, also nested ones, over HTTP range requests, with a local cache"` |
| `tests/test_check_dist.py` | New. §6 |
| `README.md` | Installation: install from a release (wheel URL, and `git+…@v0.1.0`), keep the path way for development. Development: how to make a release (change `version`, commit, `git tag v<version>`, push the tag). ASD-STE100 |
| `docs/INTENT.md` | §9: a row for phase 07 |

## 6. Verification

Unit tests, `tests/test_check_dist.py`, with fake `dist/` folders that the
test writes with `zipfile` and `tarfile` (no real build in the test):

1. A good dist gives no errors.
2. Tag `v0.1.1` with version `0.1.0`: one error. Tag `0.1.0` (no `v`): error.
3. `v0.1.0rc1` and `0.1.0-rc.1` agree (PEP 440 normalization).
4. Two wheels, or no sdist: error.
5. Wheel tag `cp312-cp312-win_amd64`: error.
6. A wheel without `remotefilesystem/cache/_db.py`: error that names the file.
7. A wheel without `py.typed`: error.
8. A wheel with `tests/test_x.py` or a `.pyc`: error.
9. `METADATA` without one dependency of `pyproject.toml`: error.
10. `source_modules` on a fake `src/` tree lists the `.py` files and skips `__pycache__`.

Local checks, by the agent:

- `uv build && uv run scripts/check_dist.py dist --tag v0.1.0` prints `dist is good`.
- In a scratch folder: `uv venv`, install the wheel, run `scripts/check_installed.py`: it passes. From the repository with `uv run` (editable): it fails, as it must.
- `pytest`, and `mypy src tests` for darwin and win32: clean.
- The workflow YAML parses (`python -c "import yaml…"` with a dev-only run, or `uvx check-jsonschema --builtin-schema vendor.github-workflows`).

Check on GitHub, by the user (a push of a tag is outward-facing):

- First a pre-release tag `v0.1.0rc1` (with `version = "0.1.0rc1"`): the
  release is marked pre-release and has two files. Then delete it, or keep it.
- Then `v0.1.0`.

## 7. Backlog (not in this phase)

- PyPI or TestPyPI with trusted publishing.
- Signed artifacts (`actions/attest-build-provenance`).
- A changelog file in place of `--generate-notes`.
- A version from the git tag (`uv_build` does not do dynamic versions).

## 8. As built

| # | Difference | Why |
|---|---|---|
| 1 | `check_dist.main` has `--root` (the repository root) | The test runs `main` on a fake repository |
| 2 | `check_dist` also checks that the sdist has `pyproject.toml` and the right version, and reports a bad wheel name | Cheap, and a bad sdist is as bad as a bad wheel |
| 3 | When `dist/` does not have one wheel and one sdist, `check` gives only that error | The other checks have no file to look at |
| 4 | `Requires-Dist` is compared as text with `pyproject.toml`, without spaces and case; no markers or extras | The project has none |
| 5 | `normalize` takes epoch, pre (also `alpha`, `beta`, `c`, `pre`, `preview`), post and dev; not local versions (`+…`) | A release tag has no local version |
| 6 | The workflow keeps the tag in `env.TAG: inputs.tag \|\| github.ref_name`; the release job sets `GH_REPO` | `workflow_dispatch` and push share one path; the release job has no checkout |
| 7 | Pre-release: the bash pattern `(a\|b\|rc\|dev)[.-]?[0-9]*$` on the tag | Checked: `v0.1.0`, `v1.10.0`, `v0.1.0.post1` are final; `a1`, `b2`, `rc1`, `.dev1` are pre-releases |
| 8 | The test puts the script module in `sys.modules` before it runs it | A dataclass needs its module there |
| 9 | `.gitignore` has `dist/` | `uv build` writes there |
| 10 | One macOS job (Python 3.13), with `timeout-minutes: 30`, in `ci.yml` and `release.yml` | GitHub cancelled queued macOS arm64 jobs for lack of capacity; one job asks for fewer runners. The timeout counts run time only, not the wait in the queue |
| 11 | No macOS job in `ci.yml` or `release.yml`; row 10 is replaced | GitHub cancelled the one macOS job too, with no runner. The user tests on macOS locally before a release |
