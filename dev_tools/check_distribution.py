"""Distribution check: the built wheel and sdist hold what they must, and the wheel runs.

`python dev_tools/check_distribution.py [DIST_DIR]` (default `dist`) checks the contents (exactly one wheel
and one sdist; `caverns_of_time/py.typed` in the wheel and nothing under `tests/` or `dev_tools/`;
`LICENSE`, `README.md` and `pyproject.toml` in the sdist), then installs the wheel with `[cli]` in a fresh
venv and runs `chromie --version` from a temporary directory outside the checkout, so the installed wheel is
what runs. Used by ci-tests and release. Linux only (the venv's `bin/` layout). Exit 0 ok, 1 a problem.
Stdlib only.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path

WHEEL_MARKER = "caverns_of_time/py.typed"
WHEEL_FORBIDDEN = ("tests/", "dev_tools/")
SDIST_REQUIRED = ("LICENSE", "README.md", "pyproject.toml")


def content_problems(wheel_names: Iterable[str], sdist_names: Iterable[str]) -> list[str]:
    """Problems in the member names of the wheel and the sdist (sdist names with their top folder)."""
    wheel = list(wheel_names)
    problems = []
    if WHEEL_MARKER not in wheel:
        problems.append("py.typed missing from the wheel")
    stray = [n for n in wheel if n.startswith(WHEEL_FORBIDDEN)]
    if stray:
        problems.append(f"wheel holds {stray[:5]}")
    members = {n.split("/", 1)[1] for n in sdist_names if "/" in n}
    problems += [f"{need} missing from the sdist" for need in SDIST_REQUIRED if need not in members]
    return problems


def find_archives(dist_dir: Path) -> tuple[Path | None, Path | None, list[str]]:
    """The one wheel and the one sdist of *dist_dir* (None when not exactly one) and the problems."""
    problems = []
    found = []
    for pattern, label in (("*.whl", "wheel"), ("*.tar.gz", "sdist")):
        matches = sorted(dist_dir.glob(pattern))
        if len(matches) != 1:
            problems.append(f"expected one {label} in {dist_dir}, found {len(matches)}")
        found.append(matches[0] if len(matches) == 1 else None)
    return found[0], found[1], problems


def archive_problems(wheel: Path, sdist: Path) -> list[str]:
    """Read the member names of both archives and return `content_problems` of them."""
    with zipfile.ZipFile(wheel) as z:
        wheel_names = z.namelist()
    with tarfile.open(sdist) as t:
        sdist_names = t.getnames()
    return content_problems(wheel_names, sdist_names)


def smoke_run(wheel: Path) -> list[str]:
    """Install *wheel* with `[cli]` in a fresh venv and run `chromie --version` from outside the checkout."""
    with tempfile.TemporaryDirectory() as tmp:
        venv = Path(tmp) / "venv"
        steps = [
            [sys.executable, "-m", "venv", str(venv)],
            [str(venv / "bin" / "pip"), "install", f"{wheel.resolve()}[cli]"],
            [str(venv / "bin" / "chromie"), "--version"],
        ]
        for cmd in steps:
            result = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True)
            if result.returncode:
                return [f"`{' '.join(cmd[:3])}` failed ({result.returncode}): {result.stderr.strip()[-500:]}"]
    print(f"installed wheel reports: {result.stdout.strip()}")
    return []


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the built wheel and sdist, and run the wheel.")
    parser.add_argument("dist_dir", nargs="?", default="dist", type=Path, help="Directory with the build output.")
    args = parser.parse_args(argv)

    wheel, sdist, problems = find_archives(args.dist_dir)
    if wheel and sdist:
        problems += archive_problems(wheel, sdist)
    if wheel and not problems:
        problems += smoke_run(wheel)

    if problems:
        print("❌ distribution check failed:\n", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print("✅ distribution: contents ok, chromie --version runs from the installed wheel")
    return 0


if __name__ == "__main__":
    sys.exit(main())
