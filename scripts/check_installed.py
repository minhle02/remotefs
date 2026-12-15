# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Check that ``remotefilesystem`` is the installed package, not the source tree.

    uv run --no-sync python scripts/check_installed.py

Exit code 0: the module is in a ``site-packages`` folder and ``py.typed`` is next to it.
Exit code 1: it is not (for example, an editable install of the checkout).
"""

from __future__ import annotations

import sys
from importlib.metadata import version
from pathlib import Path

import remotefilesystem


def main() -> int:
    module = Path(remotefilesystem.__file__).resolve()
    print(f"remotefilesystem {version('remotefilesystem')} from {module}")
    if "site-packages" not in module.parts:
        print("error: the module is not under a site-packages folder", file=sys.stderr)
        return 1
    if not (module.parent / "py.typed").is_file():
        print("error: py.typed is not next to the module", file=sys.stderr)
        return 1
    print("installed package is good")
    return 0


if __name__ == "__main__":
    sys.exit(main())
