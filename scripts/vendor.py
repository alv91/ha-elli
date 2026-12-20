"""Copy pyeebus and elli-eebus into custom_components/elli/_vendor.

Home Assistant then runs exactly the library code that is in this repository, without
installing anything, and an older elli-eebus or pyeebus from PyPI that is still installed
cannot shadow it. Absolute ``pyeebus`` imports of elli-eebus become relative ones.

    python scripts/vendor.py ../pyeebus ../elli-eebus
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "custom_components" / "elli" / "_vendor"
SKIP = {"cli.py", "__main__.py"}  # command line tools are not needed in Home Assistant
LICENSE_NOTE = "Both are MIT licensed; each package keeps its LICENSE file."


def _source(repo: Path) -> str:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    version = re.search(r'^version = "([^"]+)"', (repo / "pyproject.toml").read_text(), re.MULTILINE)
    dirty = " (with uncommitted changes)" if git("status", "--porcelain", "--", "src") else ""
    return f"{repo.name} {version.group(1) if version else '?'}, commit {git('rev-parse', 'HEAD')}{dirty}"


def _copy(repo: Path, package: str, target: Path) -> None:
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(repo / "src" / package, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", *SKIP))
    shutil.copy(repo / "LICENSE", target / "LICENSE")


def _rewrite(package: Path) -> None:
    for path in package.rglob("*.py"):
        text = path.read_text()
        depth = len(path.relative_to(package).parts)  # ellieebus/x.py -> "..pyeebus"
        new = re.sub(r"^(\s*)from pyeebus(\.|\s)", lambda m, depth=depth: f"{m.group(1)}from {'.' * (depth + 1)}pyeebus{m.group(2)}",
                     text, flags=re.MULTILINE)
        if re.search(r"^\s*import pyeebus", new, re.MULTILINE):
            raise SystemExit(f"{path}: 'import pyeebus' cannot be made relative")
        path.write_text(new)


def main(pyeebus: str, elli_eebus: str) -> None:
    pyeebus_repo, elli_repo = Path(pyeebus).resolve(), Path(elli_eebus).resolve()
    TARGET.mkdir(parents=True, exist_ok=True)
    _copy(pyeebus_repo, "pyeebus", TARGET / "pyeebus")
    _copy(elli_repo, "ellieebus", TARGET / "ellieebus")
    _rewrite(TARGET / "ellieebus")
    (TARGET / "__init__.py").write_text(
        '"""Vendored libraries, written by scripts/vendor.py: do not edit by hand.\n\n'
        f"- {_source(pyeebus_repo)}\n- {_source(elli_repo)}\n\n{LICENSE_NOTE}\n\"\"\"\n")
    print((TARGET / "__init__.py").read_text())


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2])
