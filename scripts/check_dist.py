# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Check the files in ``dist/`` before a release (phase 07).

    uv run scripts/check_dist.py dist --tag v0.1.0

It checks that the tag agrees with ``pyproject.toml``, that ``dist/`` has one wheel and one sdist
with the version, that the wheel is ``py3-none-any``, that it has every module and ``py.typed``,
that it has no tests or scripts, and that its ``METADATA`` has the dependencies.
Exit code 0: ``dist is good``. Exit code 1: the output lists each problem.
"""

from __future__ import annotations

import argparse
import re
import sys
import tarfile
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "remotefilesystem"
FORBIDDEN_FOLDERS = ("tests", "scripts", "docs", "example")

_VERSION = re.compile(
    r"""^v?(?:(?P<epoch>\d+)!)?(?P<release>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre>alpha|a|beta|b|preview|pre|rc|c)[-_.]?(?P<pre_n>\d*))?
    (?:-(?P<post_n1>\d+)|[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_n2>\d*))?
    (?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>\d*))?$""",
    re.VERBOSE,
)
_PRE = {"alpha": "a", "a": "a", "beta": "b", "b": "b", "c": "rc", "pre": "rc", "preview": "rc", "rc": "rc"}


@dataclass
class DistReport:
    errors: list[str] = field(default_factory=list)

    def ok(self) -> bool:
        return not self.errors


def normalize(version: str) -> str:
    """The PEP 440 normal form of ``version``, for the forms that a release uses."""
    match = _VERSION.match(version.strip().lower())
    if match is None:
        raise ValueError(f"not a version: {version!r}")
    release = ".".join(str(int(part)) for part in match["release"].split("."))
    text = f"{int(match['epoch'])}!{release}" if match["epoch"] else release
    if match["pre"]:
        text += _PRE[match["pre"]] + str(int(match["pre_n"] or 0))
    if match["post_n1"] or match["post"]:
        text += ".post" + str(int(match["post_n1"] or match["post_n2"] or 0))
    if match["dev"]:
        text += ".dev" + str(int(match["dev_n"] or 0))
    return text


def is_prerelease(version: str) -> bool:
    return re.search(r"(a|b|rc|dev)\d+", normalize(version)) is not None


def project_version(pyproject: Path) -> str:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return normalize(data["project"]["version"])


def project_requires(pyproject: Path) -> list[str]:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return list(data["project"].get("dependencies", []))


def tag_version(tag: str) -> str:
    if not tag.startswith("v"):
        raise ValueError("a release tag starts with v")
    return normalize(tag[1:])


def source_modules(src: Path) -> set[str]:
    """Each ``.py`` file of the package under ``src``, as a path in the wheel (with ``/``)."""
    return {path.relative_to(src).as_posix() for path in (src / PACKAGE).rglob("*.py")
            if "__pycache__" not in path.parts}


def _requirement_key(requirement: str) -> str:
    return re.sub(r"[\s()]", "", requirement).lower()


def _is_forbidden(name: str) -> str | None:
    parts = name.split("/")
    if "__pycache__" in parts or name.endswith((".pyc", ".pyo")):
        return "compiled files"
    if parts[0] in FORBIDDEN_FOLDERS:
        return f"the folder {parts[0]}/"
    return None


def _metadata_lines(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.endswith(".dist-info/METADATA"):
                return archive.read(name).decode("utf-8").splitlines()
    return []


def check(dist_dir: Path, version: str, modules: set[str], requires: list[str]) -> DistReport:
    report = DistReport()
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        report.errors.append(f"dist has {len(wheels)} wheels and {len(sdists)} sdists, not 1 and 1")
        return report
    wheel, sdist = wheels[0], sdists[0]

    parts = wheel.name[: -len(".whl")].split("-")
    if len(parts) < 5:
        report.errors.append(f"the wheel name {wheel.name} is not a wheel name")
        return report
    if normalize(parts[1]) != version:
        report.errors.append(f"the wheel version {parts[1]} is not {version}")
    tag = "-".join(parts[-3:])
    if tag != "py3-none-any":
        report.errors.append(f"the wheel tag is {tag}, not py3-none-any")

    stem = sdist.name[: -len(".tar.gz")]
    name, _, sdist_version = stem.rpartition("-")
    if not name or normalize(sdist_version) != version:
        report.errors.append(f"the sdist version in {sdist.name} is not {version}")
    with tarfile.open(sdist) as tar:
        if not any(member.name.endswith("pyproject.toml") for member in tar.getmembers()):
            report.errors.append("the sdist has no pyproject.toml")

    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    for module in sorted(modules):
        if module not in names:
            report.errors.append(f"the wheel misses {module}")
    if f"{PACKAGE}/py.typed" not in names:
        report.errors.append(f"the wheel misses {PACKAGE}/py.typed")
    for entry in sorted(names):
        reason = _is_forbidden(entry)
        if reason:
            report.errors.append(f"the wheel must not ship {entry} ({reason})")

    lines = _metadata_lines(wheel)
    if "Requires-Python: >=3.12" not in lines:
        report.errors.append("METADATA does not have Requires-Python: >=3.12")
    have = {_requirement_key(line.split(":", 1)[1]) for line in lines if line.startswith("Requires-Dist:")}
    for requirement in requires:
        if _requirement_key(requirement) not in have:
            report.errors.append(f"METADATA does not have the dependency {requirement}")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the files in dist/ before a release.")
    parser.add_argument("dist", type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository root (default: this one)")
    args = parser.parse_args(argv)

    pyproject = args.root / "pyproject.toml"
    version = project_version(pyproject)
    errors: list[str] = []
    try:
        if tag_version(args.tag) != version:
            errors.append(f"tag {args.tag} does not agree with version {version}")
    except ValueError as problem:
        errors.append(f"tag {args.tag}: {problem}")
    errors += check(args.dist, version, source_modules(args.root / "src"), project_requires(pyproject)).errors
    for error in errors:
        print("error:", error)
    print("dist is good" if not errors else f"{len(errors)} problems")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
