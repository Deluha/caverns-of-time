"""Stop hook: run the fast checkers once when a response ends.

With uncommitted files in the repo, runs the convention checker, the
guidance-integrity checker and ruff; a failure exits 2 so Claude Code hands the
output (capped) back to the model instead of stopping. It blocks a stop once:
when Claude Code is already continuing because of a stop hook, it exits 0. It
never runs the test suite, mypy or the verify. Any unexpected error, a timeout
included, exits 0: the hook must never trap a session. Stdlib only.
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import post_edit_check as shared  # noqa: E402

CHECKS: tuple[tuple[str, ...], ...] = (
    ("dev_tools/check_conventions.py",),
    ("dev_tools/check_guidance_integrity.py",),
    ("-m", "ruff", "check", "."),
)
# The checkers cover the whole repo, so a failure may sit in a file this session never touched.
NOTICE = "Fix failures in files this session changed; report the others to the user, do not edit them.\n"


def already_blocked(raw: str) -> bool:
    """Whether Claude Code is already continuing because a stop hook blocked."""
    return bool(json.loads(raw).get("stop_hook_active"))


def has_uncommitted_changes() -> bool:
    return bool(shared.run(["git", "status", "--porcelain"]).stdout.strip())


def failures() -> str:
    """The output of every failing checker, each under a line naming its command, or ''."""
    report = ""
    for arguments in CHECKS:
        result = shared.run([sys.executable, *arguments])
        if result.returncode == 0 or ("ruff" in arguments and "No module named ruff" in result.stderr):
            continue
        report += f"python {' '.join(arguments)} failed:\n{result.stdout}{result.stderr}"
    return report


def main() -> int:
    try:
        if already_blocked(sys.stdin.read()) or not has_uncommitted_changes():
            return 0
        report = failures()
    except Exception:
        return 0
    if report:
        sys.stderr.write(NOTICE + shared.cap(report, shared.MAX_LINES - 1))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
