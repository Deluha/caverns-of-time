"""PostToolUse hook for Edit/Write: run the fast check for the edited file.

After a Python file inside the repo is edited, runs ruff on it and the convention
checker; after a markdown file, the guidance-integrity checker. A failure exits 2
so Claude Code feeds the output back to the model, capped at MAX_LINES lines. Any
unexpected error, a timeout included, exits 0: the hook must never block editing.
Stdlib only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

REPO_ROOT = os.environ.get("CLAUDE_PROJECT_DIR") or os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
# What a hook feeds back to the model is capped: the first lines name the problem.
MAX_LINES = 60
TIMEOUT_SECONDS = 60
CHECKED_SUFFIXES = (".py", ".md")


def edited_file(raw: str) -> str | None:
    """The edited .py or .md path inside the repo, else None."""
    try:
        path = json.loads(raw)["tool_input"]["file_path"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(path, str) or "\0" in path or not path.endswith(CHECKED_SUFFIXES):
        return None
    root, full = (os.path.realpath(p) for p in (REPO_ROOT, path))
    return path if full.startswith(root + os.sep) else None


def run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)


def cap(report: str, limit: int = MAX_LINES) -> str:
    """*report* cut to its first *limit* lines, with one line saying how many were dropped."""
    lines = report.splitlines()
    if len(lines) <= limit:
        return report
    dropped = len(lines) - limit
    return "\n".join(lines[:limit]) + f"\n… {dropped} more lines not shown; run the check for the full output\n"


def failures(path: str) -> str:
    """Combined output of the first failing check, or ''."""
    if path.endswith(".md"):
        guidance = run([sys.executable, "dev_tools/check_guidance_integrity.py"])
        return guidance.stdout + guidance.stderr if guidance.returncode != 0 else ""
    ruff = run([sys.executable, "-m", "ruff", "check", "--force-exclude", path])
    if ruff.returncode != 0 and "No module named ruff" not in ruff.stderr:
        return ruff.stdout + ruff.stderr
    conventions = run([sys.executable, "dev_tools/check_conventions.py"])
    return conventions.stdout + conventions.stderr if conventions.returncode != 0 else ""


def main() -> int:
    try:
        path = edited_file(sys.stdin.read())
        report = failures(path) if path else ""
    except Exception:
        return 0
    if report:
        sys.stderr.write(cap(report))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
