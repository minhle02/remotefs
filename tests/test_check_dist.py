"""``scripts/check_dist.py`` on fake ``dist/`` folders (phase 07 section 6). No real build runs here."""

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_dist.py"
VERSION = "0.1.0"
REQUIRES = ["httpx>=0.29.0", "zstandard>=0.26.0"]
MODULES = {"remotefilesystem/__init__.py", "remotefilesystem/cache/_db.py"}


def load_script() -> Any:
    spec = importlib.util.spec_from_file_location("check_dist", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_dist"] = module  # a dataclass looks its module up here
    spec.loader.exec_module(module)
    return module


check_dist = load_script()


def metadata(requires: list[str]) -> str:
    lines = ["Metadata-Version: 2.3", "Name: remotefilesystem", f"Version: {VERSION}", "Requires-Python: >=3.12"]
    lines += [f"Requires-Dist: {requirement}" for requirement in requires]
    return "\n".join(lines) + "\n"


def write_dist(folder: Path, *, wheel_tag: str = "py3-none-any", files: set[str] | None = None,
               extra: tuple[str, ...] = (), requires: list[str] | None = None, wheels: int = 1,
               sdist: bool = True) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    names = (MODULES | {"remotefilesystem/py.typed"}) if files is None else files
    for index in range(wheels):
        version = VERSION if index == 0 else "0.1.1"
        with zipfile.ZipFile(folder / f"remotefilesystem-{version}-{wheel_tag}.whl", "w") as archive:
            for name in sorted(names | set(extra)):
                archive.writestr(name, "")
            archive.writestr(f"remotefilesystem-{version}.dist-info/METADATA",
                             metadata(REQUIRES if requires is None else requires))
    if sdist:
        with tarfile.open(folder / f"remotefilesystem-{VERSION}.tar.gz", "w:gz") as tar:
            data = b"[project]\n"
            info = tarfile.TarInfo(f"remotefilesystem-{VERSION}/pyproject.toml")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return folder


def run_check(folder: Path) -> list[str]:
    report = check_dist.check(folder, VERSION, MODULES, REQUIRES)
    assert report.ok() == (not report.errors)
    return list(report.errors)


def test_a_good_dist_has_no_errors(tmp_path: Path):
    assert run_check(write_dist(tmp_path / "dist")) == []


def test_a_tag_must_be_v_plus_the_version(tmp_path: Path):
    assert check_dist.tag_version("v0.1.0") == VERSION
    assert check_dist.tag_version("v0.1.1") != VERSION
    with pytest.raises(ValueError, match="starts with v"):
        check_dist.tag_version("0.1.0")


def test_main_stops_on_a_tag_that_disagrees(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    root = tmp_path / "repo"
    (root / "src" / "remotefilesystem" / "cache").mkdir(parents=True)
    for name in MODULES:
        (root / "src" / name).write_text("")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "remotefilesystem"\nversion = "{VERSION}"\ndependencies = {REQUIRES!r}\n'.replace("'", '"'))
    dist = write_dist(tmp_path / "dist")
    assert check_dist.main([str(dist), "--tag", "v0.1.0", "--root", str(root)]) == 0
    assert "dist is good" in capsys.readouterr().out
    assert check_dist.main([str(dist), "--tag", "v0.1.1", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "tag v0.1.1 does not agree with version 0.1.0" in out
    assert check_dist.main([str(dist), "--tag", "0.1.0", "--root", str(root)]) == 1
    assert "starts with v" in capsys.readouterr().out


def test_pep_440_forms_agree():
    assert check_dist.tag_version("v0.1.0rc1") == check_dist.normalize("0.1.0-rc.1") == "0.1.0rc1"
    assert check_dist.normalize("0.1.0.dev1") == "0.1.0.dev1"
    assert check_dist.normalize("1.0-alpha.2") == "1.0a2"
    assert check_dist.normalize("1.0.0") == "1.0.0"
    assert check_dist.is_prerelease("0.1.0-rc.1") and check_dist.is_prerelease("0.1.0.dev1")
    assert not check_dist.is_prerelease("0.1.0")


def test_two_wheels_or_no_sdist_is_an_error(tmp_path: Path):
    assert "2 wheels and 1 sdists" in run_check(write_dist(tmp_path / "a", wheels=2))[0]
    assert "1 wheels and 0 sdists" in run_check(write_dist(tmp_path / "b", sdist=False))[0]


def test_a_platform_wheel_is_an_error(tmp_path: Path):
    errors = run_check(write_dist(tmp_path / "dist", wheel_tag="cp312-cp312-win_amd64"))
    assert errors == ["the wheel tag is cp312-cp312-win_amd64, not py3-none-any"]


def test_a_missing_module_is_named(tmp_path: Path):
    files = {"remotefilesystem/__init__.py", "remotefilesystem/py.typed"}
    assert run_check(write_dist(tmp_path / "dist", files=files)) == ["the wheel misses remotefilesystem/cache/_db.py"]


def test_a_missing_py_typed_is_an_error(tmp_path: Path):
    errors = run_check(write_dist(tmp_path / "dist", files=set(MODULES)))
    assert errors == ["the wheel misses remotefilesystem/py.typed"]


def test_tests_and_compiled_files_must_not_ship(tmp_path: Path):
    errors = run_check(write_dist(tmp_path / "dist", extra=("tests/test_x.py", "remotefilesystem/_db.cpython-312.pyc")))
    assert len(errors) == 2
    assert any("tests/test_x.py" in error for error in errors)
    assert any(".pyc" in error for error in errors)


def test_a_missing_dependency_in_metadata_is_an_error(tmp_path: Path):
    errors = run_check(write_dist(tmp_path / "dist", requires=["httpx>=0.29.0"]))
    assert errors == ["METADATA does not have the dependency zstandard>=0.26.0"]


def test_source_modules_lists_py_files_and_skips_caches(tmp_path: Path):
    package = tmp_path / "src" / "remotefilesystem"
    (package / "cache").mkdir(parents=True)
    (package / "__pycache__").mkdir()
    (package / "__init__.py").write_text("")
    (package / "cache" / "_db.py").write_text("")
    (package / "py.typed").write_text("")
    (package / "__pycache__" / "x.py").write_text("")
    (package / "__pycache__" / "x.cpython-312.pyc").write_text("")
    assert check_dist.source_modules(tmp_path / "src") == {"remotefilesystem/__init__.py", "remotefilesystem/cache/_db.py"}
