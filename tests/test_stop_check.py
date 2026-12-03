# .claude/hooks/stop_check.py: the Stop hook blocks once (exit 2, capped report under a
# header naming each failing checker), lets a stop through when it already blocked or
# the tree is clean, runs only the fast checkers, fails open (exit 0) on anything
# unexpected; and every hook file `.claude/settings.json` names exists.

import importlib.util
import io
import json
import pathlib
import re
import subprocess

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("stop_check", _ROOT / ".claude" / "hooks" / "stop_check.py")
stop = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(stop)

_CONVENTIONS = "dev_tools/check_conventions.py"
_GUIDANCE = "dev_tools/check_guidance_integrity.py"


def _install(monkeypatch, stdin, status="M file.py\n", results=None):
    """Fake the shared `run`; *results* maps a checker's last argument path or 'ruff' to (code, out, err)."""
    calls = []
    results = results or {}

    def run(command):
        calls.append(command)
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 0, status, "")
        key = "ruff" if "ruff" in command else command[1]
        code, out, err = results.get(key, (0, "", ""))
        return subprocess.CompletedProcess(command, code, out, err)

    monkeypatch.setattr(stop.shared, "run", run)
    monkeypatch.setattr(stop.sys, "stdin", io.StringIO(stdin))
    err = io.StringIO()
    monkeypatch.setattr(stop.sys, "stderr", err)
    return calls, err


def test_stop_hook_active_runs_nothing(monkeypatch):
    calls, _ = _install(monkeypatch, json.dumps({"stop_hook_active": True}))
    assert stop.main() == 0
    assert calls == []


def test_clean_tree_runs_only_git(monkeypatch):
    calls, _ = _install(monkeypatch, "{}", status="")
    assert stop.main() == 0
    assert [c[0] for c in calls] == ["git"]


def test_dirty_tree_with_passing_checkers_returns_0(monkeypatch):
    calls, err = _install(monkeypatch, "{}")
    assert stop.main() == 0
    assert len(calls) == 1 + len(stop.CHECKS)
    assert err.getvalue() == ""


def test_a_failing_checker_blocks_with_its_header(monkeypatch):
    _, err = _install(monkeypatch, "{}", results={_CONVENTIONS: (1, "C2 print()\n", "")})
    assert stop.main() == 2
    assert err.getvalue().startswith(stop.NOTICE + "python dev_tools/check_conventions.py failed:\nC2 print()")


def test_two_failing_checkers_are_both_reported(monkeypatch):
    _, err = _install(monkeypatch, "{}", results={_CONVENTIONS: (1, "C2\n", ""), "ruff": (1, "F401\n", "")})
    assert stop.main() == 2
    text = err.getvalue()
    assert "check_conventions.py failed:" in text
    assert "python -m ruff check . failed:" in text


def test_a_missing_ruff_is_ignored(monkeypatch):
    _install(monkeypatch, "{}", results={"ruff": (1, "", "No module named ruff")})
    assert stop.main() == 0


def test_a_long_failure_is_capped(monkeypatch):
    out = "\n".join(f"line {i}" for i in range(200))
    _, err = _install(monkeypatch, "{}", results={_GUIDANCE: (1, out, "")})
    assert stop.main() == 2
    assert len(err.getvalue().splitlines()) == 61


def test_garbage_stdin_returns_0(monkeypatch):
    for raw in ("", "not json", "[]"):
        _install(monkeypatch, raw)
        assert stop.main() == 0


def test_an_exception_from_run_returns_0(monkeypatch):
    def boom(command):
        raise subprocess.TimeoutExpired(command, 60)

    _install(monkeypatch, "{}")
    monkeypatch.setattr(stop.shared, "run", boom)
    assert stop.main() == 0


def test_no_checker_runs_the_test_suite():
    for arguments in stop.CHECKS:
        assert not {"pytest", "mypy", "verify"} & {part for arg in arguments for part in re.split(r"\W+", arg)}


def test_settings_json_names_existing_hook_files():
    settings = json.loads((_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [
        hook["command"]
        for groups in settings["hooks"].values()
        for group in groups
        for hook in group["hooks"]
    ]
    names = {name for command in commands for name in re.findall(r"\.claude/hooks/([\w.\-]+)", command)}
    assert len(names) >= 3
    for name in names:
        assert (_ROOT / ".claude" / "hooks" / name).is_file()
