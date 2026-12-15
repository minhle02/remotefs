"""Check R-NF-1: every run-time dependency has a binary wheel for each platform we support.

    uv run scripts/check_wheels.py

For each target, it asks ``uv pip compile`` to resolve ``pyproject.toml`` with wheels only.
The resolver fails on a package that has no wheel for the target, and names the package.
Exit code 0: every target resolves. Exit code 1: a target does not; the output says which.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHONS = ("3.12", "3.13")
TARGETS = (
    "x86_64-pc-windows-msvc",
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
)


def resolve(target: str, python: str) -> tuple[bool, str]:
    """(True, "") if all dependencies have wheels for ``target``; else (False, what uv says)."""
    command = ["uv", "pip", "compile", str(ROOT / "pyproject.toml"), "--python-platform", target,
               "--python-version", python, "--only-binary", ":all:", "--no-header", "-q"]
    done = subprocess.run(command, capture_output=True, text=True, check=False, cwd=ROOT)
    return done.returncode == 0, (done.stderr or done.stdout).strip()


def main() -> int:
    failures = 0
    for python in PYTHONS:
        for target in TARGETS:
            ok, message = resolve(target, python)
            print(f"{'ok  ' if ok else 'FAIL'} python {python}  {target}")
            if not ok:
                failures += 1
                print("\n".join(f"     {line}" for line in message.splitlines()[-6:]))
    if failures:
        print(f"{failures} target(s) without a wheel for a dependency", file=sys.stderr)
        return 1
    print("every dependency has a wheel for every target")
    return 0


if __name__ == "__main__":
    sys.exit(main())
