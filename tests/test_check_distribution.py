"""Tests for dev_tools/check_distribution.py: the content rules, the archive reader, the smoke run and main."""

from __future__ import annotations

import runpy
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from dev_tools import check_distribution as cd

GOOD_WHEEL = ["caverns_of_time/__init__.py", "caverns_of_time/py.typed", "caverns_of_time-1.dist-info/METADATA"]
GOOD_SDIST = ["pkg-1/LICENSE", "pkg-1/README.md", "pkg-1/pyproject.toml", "pkg-1"]


def test_good_names_have_no_problem() -> None:
    assert cd.content_problems(GOOD_WHEEL, GOOD_SDIST) == []


def test_each_kind_of_bad_names() -> None:
    assert cd.content_problems(["caverns_of_time/x.py"], GOOD_SDIST) == ["py.typed missing from the wheel"]
    assert cd.content_problems([*GOOD_WHEEL, "tests/a.py"], GOOD_SDIST) == ["wheel holds ['tests/a.py']"]
    assert cd.content_problems([*GOOD_WHEEL, "dev_tools/a.py"], GOOD_SDIST)[0].startswith("wheel holds")
    assert cd.content_problems(GOOD_WHEEL, ["pkg-1/LICENSE", "LICENSE2"]) == [
        "README.md missing from the sdist",
        "pyproject.toml missing from the sdist",
    ]


def _build(dist: Path, *, wheel: bool = True, sdist: bool = True, extra_wheel: str | None = None) -> None:
    dist.mkdir(exist_ok=True)
    if wheel:
        with zipfile.ZipFile(dist / "pkg-1-py3-none-any.whl", "w") as z:
            for name in GOOD_WHEEL + ([extra_wheel] if extra_wheel else []):
                z.writestr(name, "")
    if sdist:
        src = dist.parent / "src"
        src.mkdir(exist_ok=True)
        with tarfile.open(dist / "pkg-1.tar.gz", "w:gz") as t:
            for name in ("LICENSE", "README.md", "pyproject.toml"):
                (src / name).write_text("x")
                t.add(src / name, arcname=f"pkg-1/{name}")


def test_archive_reader_on_real_archives(tmp_path: Path) -> None:
    _build(tmp_path / "dist")
    wheel, sdist, problems = cd.find_archives(tmp_path / "dist")
    assert wheel and sdist and problems == []
    assert cd.archive_problems(wheel, sdist) == []


def test_archive_reader_reports_stray_wheel_file(tmp_path: Path) -> None:
    _build(tmp_path / "dist", extra_wheel="tests/x.py")
    wheel, sdist, _ = cd.find_archives(tmp_path / "dist")
    assert wheel and sdist
    assert cd.archive_problems(wheel, sdist) == ["wheel holds ['tests/x.py']"]


def test_missing_and_duplicate_files(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    _build(dist, wheel=False)
    wheel, sdist, problems = cd.find_archives(dist)
    assert wheel is None and sdist is not None
    assert problems == [f"expected one wheel in {dist}, found 0"]
    (dist / "other.tar.gz").write_bytes(b"")
    _, sdist, problems = cd.find_archives(dist)
    assert sdist is None and f"expected one sdist in {dist}, found 2" in problems


class _Run:
    def __init__(self, fail_at: int | None = None) -> None:
        self.calls: list[tuple[list[str], Any]] = []
        self.fail_at = fail_at

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((cmd, kwargs["cwd"]))
        code = 1 if self.fail_at == len(self.calls) else 0
        return subprocess.CompletedProcess(cmd, code, "chromie 0.1.0", "boom")


def test_smoke_run_commands_and_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = _Run()
    monkeypatch.setattr(cd.subprocess, "run", run)
    wheel = tmp_path / "pkg-1-py3-none-any.whl"
    assert cd.smoke_run(wheel) == []
    assert "installed wheel reports: chromie 0.1.0" in capsys.readouterr().out
    (venv_cmd, cwd), (pip_cmd, _), (chromie_cmd, _) = run.calls
    assert venv_cmd[1:3] == ["-m", "venv"]
    assert pip_cmd[1:] == ["install", f"{wheel.resolve()}[cli]"]
    assert chromie_cmd[1:] == ["--version"]
    assert pip_cmd[0].endswith("venv/bin/pip") and chromie_cmd[0].endswith("venv/bin/chromie")
    assert all(c == cwd for _, c in run.calls) and Path(cwd) != Path.cwd()


def test_smoke_run_failure_stops(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run = _Run(fail_at=2)
    monkeypatch.setattr(cd.subprocess, "run", run)
    problems = cd.smoke_run(tmp_path / "w.whl")
    assert len(run.calls) == 2 and len(problems) == 1 and "failed (1): boom" in problems[0]


def test_main_ok(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _build(tmp_path / "dist")
    seen: list[Path] = []
    monkeypatch.setattr(cd, "smoke_run", lambda w: seen.append(w) or [])
    assert cd.main([str(tmp_path / "dist")]) == 0
    assert len(seen) == 1 and "✅" in capsys.readouterr().out


def test_main_content_problem_skips_smoke(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _build(tmp_path / "dist", extra_wheel="tests/x.py")
    monkeypatch.setattr(cd, "smoke_run", lambda w: pytest.fail("smoke must not run"))
    assert cd.main([str(tmp_path / "dist")]) == 1
    assert "wheel holds" in capsys.readouterr().err


def test_main_missing_wheel_and_smoke_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _build(tmp_path / "dist", wheel=False)
    assert cd.main([str(tmp_path / "dist")]) == 1
    assert "expected one wheel" in capsys.readouterr().err
    _build(tmp_path / "dist")
    monkeypatch.setattr(cd, "smoke_run", lambda w: ["smoke broke"])
    assert cd.main([str(tmp_path / "dist")]) == 1
    assert "smoke broke" in capsys.readouterr().err


def test_main_default_dir_is_dist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    assert cd.main([]) == 1


def test_script_entry_exits_with_main_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["check_distribution.py"])
    monkeypatch.delitem(sys.modules, "dev_tools.check_distribution")
    with pytest.raises(SystemExit) as e:
        runpy.run_module("dev_tools.check_distribution", run_name="__main__")
    assert e.value.code == 1
