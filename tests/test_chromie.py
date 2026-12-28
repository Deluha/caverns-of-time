"""Chromie: dsn resolution, the parser, the `log`, `status`, `drift`, `as-of`, `diff`, `timewalk`, `show`, console."""

from __future__ import annotations

import errno
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from psycopg.conninfo import make_conninfo

import caverns_of_time
from caverns_of_time import chromie, console, epochs, nozdormu
from caverns_of_time.nozdormu import Changeset, Step
from tests.conftest import (
    DUMP,
    LATER,
    MALFORMED_DSNS,
    MISREAD_DSNS,
    REFUSED_DSNS,
    UNREADABLE_DSNS,
    record_row,
    refusing_connect,
    timeline,
    write_dump,
)

# --- resolve_dsn -------------------------------------------------------------------------


def test_resolve_dsn_argument_wins_over_environment() -> None:
    assert chromie.resolve_dsn("arg", {chromie.ENV_DSN: "env"}) == "arg"


def test_resolve_dsn_uses_the_environment() -> None:
    assert chromie.resolve_dsn(None, {chromie.ENV_DSN: "env"}) == "env"


def test_resolve_dsn_ignores_empty_strings() -> None:
    assert chromie.resolve_dsn("", {chromie.ENV_DSN: "env"}) == "env"
    assert chromie.resolve_dsn(None, {chromie.ENV_DSN: ""}) is None


def test_resolve_dsn_is_none_without_argument_or_environment() -> None:
    assert chromie.resolve_dsn(None, {}) is None


# --- main --------------------------------------------------------------------------------


def test_main_without_a_command_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as raised:
        chromie.main([])
    assert raised.value.code == chromie.EXIT_USAGE == 2


def test_version_prints_the_version_and_exits_0_without_a_connection(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(chromie.ENV_DSN, raising=False)
    with pytest.raises(SystemExit) as raised:
        chromie.main(["--version"])
    assert raised.value.code == 0
    assert capsys.readouterr().out == f"chromie {caverns_of_time.__version__}\n"


# --- console -----------------------------------------------------------------------------


def test_table_pads_columns_and_aligns_right(capsys: pytest.CaptureFixture[str]) -> None:
    console.table(["name", "n"], [["alpha", 5], ["b", 120]], right=[1])
    assert capsys.readouterr().out == "name     n\nalpha    5\nb      120\n"


def test_table_prints_none_as_a_dash_and_strips_trailing_space(capsys: pytest.CaptureFixture[str]) -> None:
    console.table(["a", "b"], [["x", None]])
    assert capsys.readouterr().out == "a  b\nx  -\n"


def test_table_without_headers_prints_no_header_and_sizes_columns_from_the_rows(
    capsys: pytest.CaptureFixture[str],
) -> None:
    console.table(None, [["a", 1], ["bbb", None]])
    assert capsys.readouterr().out == "a    1\nbbb  -\n"
    console.table(None, [])
    assert capsys.readouterr().out == ""


def test_success_and_info_go_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    console.success("done")
    console.info("note")
    captured = capsys.readouterr()
    assert captured.out == "✅ done\nℹ️ note\n"
    assert captured.err == ""


def test_warning_and_error_go_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    console.warning("careful")
    console.error("broken")
    captured = capsys.readouterr()
    assert captured.err == "⚠️ careful\n❌ broken\n"
    assert captured.out == ""


@pytest.mark.parametrize(
    ("value", "written"), [("SELECT 1;", "SELECT 1;\n"), ("SELECT 1;\n", "SELECT 1;\n"), ("a\n\n", "a\n\n"), ("", "\n")]
)
def test_text_writes_the_value_as_it_is_ending_in_one_newline(
    capsys: pytest.CaptureFixture[str], value: str, written: str
) -> None:
    console.text(value)
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (written, "")


def test_emit_json_round_trips(capsys: pytest.CaptureFixture[str]) -> None:
    document = {"a": [1, 2], "b": None}
    console.emit_json(document)
    out = capsys.readouterr().out
    assert out.endswith("\n")
    assert json.loads(out) == {"schema_version": 1, **document}
    assert next(iter(json.loads(out))) == "schema_version"


@pytest.mark.parametrize("answer", ["y\n", "YES\n", " Yes \n", "y"])
def test_confirm_is_true_for_y_and_yes(
    answer: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    assert console.confirm("Go on?") is True
    assert capsys.readouterr().err == "Go on? [y/N] "


@pytest.mark.parametrize("answer", ["n\n", "no\n", "\n", "", "yep\n", "maybe\n"])
def test_confirm_is_false_for_anything_else_and_for_end_of_input(
    answer: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    assert console.confirm("Go on?") is False
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "Go on? [y/N] ")


def test_confirm_is_false_on_ctrl_c_and_ends_the_prompt_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Interrupted(io.StringIO):
        def readline(self, size: int | None = -1, /) -> str:
            raise KeyboardInterrupt

    monkeypatch.setattr(sys, "stdin", Interrupted())
    assert console.confirm("Go on?") is False
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "Go on? [y/N] \n")


def test_interactive_follows_stdin_being_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert console.interactive() is False


def _no_stdin(kind: str) -> io.StringIO | None:
    """What `sys.stdin` is after `<&-` (None), or a stdin object the caller closed."""
    if kind == "closed by the shell":
        return None
    closed = io.StringIO("y\n")
    closed.close()
    return closed


@pytest.mark.parametrize("kind", ["closed by the shell", "closed object"])
def test_without_a_stdin_nobody_can_be_asked(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", _no_stdin(kind))
    assert console.interactive() is False
    assert console.confirm("Go on?") is False


@pytest.mark.parametrize("kind", ["closed by the shell", "closed object"])
def test_baseline_without_a_stdin_needs_yes(
    kind: str,
    ledger_conn: Any,
    db_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    nozdormu.install(ledger_conn)
    ledger_conn.commit()
    monkeypatch.setattr(sys, "stdin", _no_stdin(kind))
    code, _, err = _run(capsys, "baseline", str(_changeset_directory(tmp_path)), "--dsn", db_dsn)
    assert code == chromie.EXIT_USAGE
    assert err == "❌ baseline needs --yes when not run interactively\n"


# --- log and status ------------------------------------------------------------------------

STEP_FILES = {
    "1_schema.sql": "CREATE SCHEMA nozdormu_test",
    "2_table.sql": "CREATE TABLE nozdormu_test.t (id int)",
}


def _changeset_directory(tmp_path: Path, name: str = "app") -> Path:
    directory = tmp_path / name
    directory.mkdir()
    for file_name, sql in STEP_FILES.items():
        (directory / file_name).write_text(sql, encoding="utf-8")
    return directory


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = chromie.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.parametrize(
    "argv",
    [("log",), ("epochs",), ("status", "{dir}"), ("apply", "{dir}", "--dry-run", "--yes")],
    ids=lambda argv: argv[0],
)
def test_every_json_document_is_an_object_with_the_schema_version(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    _, out, _ = _run(capsys, *(a.format(dir=directory) for a in argv), "--dsn", db_dsn, "--format", "json")
    assert json.loads(out)["schema_version"] == 1


def test_main_without_a_connection_string_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(chromie.ENV_DSN, raising=False)
    code, out, err = _run(capsys, "log")
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "No connection string" in err


def test_log_refuses_a_negative_limit(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        chromie.main(["log", "--limit", "-1"])
    assert raised.value.code == chromie.EXIT_USAGE
    assert "--limit" in capsys.readouterr().err


def test_a_refused_connection_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    refused = "host=127.0.0.1 port=1 dbname=x connect_timeout=2"
    code, out, err = _run(capsys, "log", "--dsn", refused)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "cannot connect" in err


def test_a_missing_driver_is_a_usage_error_naming_the_extra(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "psycopg", None)  # `import psycopg` now raises ImportError
    code, out, err = _run(capsys, "log", "--dsn", "host=127.0.0.1 dbname=x")
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "caverns-of-time[cli]" in err


def test_an_unexpected_error_is_a_usage_error_never_a_finding(
    monkeypatch: pytest.MonkeyPatch, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(args: object, connection: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(chromie, "_log", broken)
    code, out, err = _run(capsys, "log", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert err == "❌ RuntimeError: boom\n"


def test_log_refuses_a_limit_that_is_not_a_number() -> None:
    with pytest.raises(SystemExit) as raised:
        chromie.main(["log", "--limit", "many"])
    assert raised.value.code == chromie.EXIT_USAGE


def test_log_refuses_a_limit_above_the_bigint_maximum_with_exit_2(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    nozdormu.install(ledger_conn)
    code, out, err = _run(capsys, "log", "--dsn", db_dsn, "--limit", "9223372036854775808")
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "limit" in err


def test_log_without_an_installed_ledger_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "log", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "call install()" in err


OWN_LABELS = [
    "ledger", "fingerprint", "epochs", "privileges", "fingerprint_server",
    "acknowledgement", "drift", "archive", "schema_dump",
]  # fmt: skip


def test_install_creates_the_ledger_then_says_it_is_up_to_date(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "install", "--dsn", db_dsn)
    lines = out.splitlines()
    assert (code, err) == (0, "")
    assert lines[0].split() == ["VERSION", "LABEL", "OUTCOME"]
    assert [line.split() for line in lines[1:-1]] == [
        [str(n), label, "applied"] for n, label in enumerate(OWN_LABELS, start=1)
    ]
    assert lines[-1] == "✅ Install complete — 9 own steps recorded."
    assert [e.label for e in nozdormu.history(ledger_conn, changeset="caverns", limit=None)] == OWN_LABELS[::-1]
    assert _run(capsys, "install", "--dsn", db_dsn) == (0, "ℹ️ Nothing to install — the ledger is up to date.\n", "")


def test_install_json_lists_the_rows_written_then_an_empty_list(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "install", "--dsn", db_dsn, "--format", "json")
    rows = json.loads(out)["rows"]
    assert (code, err) == (0, "")
    assert [row["label"] for row in rows] == OWN_LABELS
    assert re.search(r"[+-]\d\d:\d\d$", rows[0]["recorded_at"])
    code, out, _ = _run(capsys, "install", "--dsn", db_dsn, "--format", "json")
    assert (code, json.loads(out)) == (0, {"schema_version": 1, "rows": []})


def test_install_on_a_read_only_session_is_refused_with_exit_2(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    read_only = make_conninfo(db_dsn, options="-c default_transaction_read_only=on")
    code, out, err = _run(capsys, "install", "--dsn", read_only)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "read-only" in err
    with ledger_conn.cursor() as cursor:
        cursor.execute("SELECT to_regclass('caverns.ledger')")
        assert cursor.fetchone() == (None,)
    ledger_conn.rollback()


def _installed_and_applied(conn: Any, directory: Path) -> Changeset:
    """Install the ledger and apply the directory's changeset, so the ledger holds four rows."""
    changeset = Changeset.from_directory(directory.name, directory)
    nozdormu.install(conn)
    nozdormu.apply(conn, changeset)
    return changeset


def test_log_of_a_ledger_without_rows_says_so(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with ledger_conn.cursor() as cursor:  # a schema-only restore: the table, but no row
        cursor.execute(nozdormu._LEDGER_DDL_SQL)
    ledger_conn.commit()
    assert _run(capsys, "log", "--dsn", db_dsn) == (0, "ℹ️ Nothing to show — the ledger is empty.\n", "")
    code, out, _ = _run(capsys, "log", "--dsn", db_dsn, "--format", "json")
    assert (code, json.loads(out)) == (0, {"schema_version": 1, "rows": []})


def test_log_shows_the_ledger_newest_first(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _installed_and_applied(ledger_conn, _changeset_directory(tmp_path))
    code, out, err = _run(capsys, "log", "--dsn", db_dsn)
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[0].split() == ["VERSION", "CHANGESET", "LABEL", "OUTCOME", "RECORDED_AT", "(UTC)", "BY"]
    assert [line.split()[:4] for line in lines[1:]] == [
        ["11", "app", "2_table", "applied"],
        ["10", "app", "1_schema", "applied"],
        ["9", "caverns", "schema_dump", "applied"],
        ["8", "caverns", "archive", "applied"],
        ["7", "caverns", "drift", "applied"],
        ["6", "caverns", "acknowledgement", "applied"],
        ["5", "caverns", "fingerprint_server", "applied"],
        ["4", "caverns", "privileges", "applied"],
        ["3", "caverns", "epochs", "applied"],
        ["2", "caverns", "fingerprint", "applied"],
        ["1", "caverns", "ledger", "applied"],
    ]
    assert re.fullmatch(r"\s*11\s+app\s+2_table\s+applied\s+\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+\S+", lines[1])


def test_log_limit_and_changeset(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _installed_and_applied(ledger_conn, _changeset_directory(tmp_path))
    _, out, _ = _run(capsys, "log", "--dsn", db_dsn, "--limit", "1")
    assert [line.split()[0] for line in out.splitlines()[1:]] == ["11"]
    _, out, _ = _run(capsys, "log", "--dsn", db_dsn, "--limit", "0")
    assert len(out.splitlines()) == 12
    _, out, _ = _run(capsys, "log", "--dsn", db_dsn, "--changeset", "caverns")
    assert [line.split()[0] for line in out.splitlines()[1:]] == ["9", "8", "7", "6", "5", "4", "3", "2", "1"]
    code, out, _ = _run(capsys, "log", "--dsn", db_dsn, "--changeset", "nobody")
    assert (code, out) == (0, "ℹ️ Nothing to show — changeset nobody has no ledger rows.\n")


def test_log_json_has_every_ledger_field(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _installed_and_applied(ledger_conn, _changeset_directory(tmp_path))
    code, out, err = _run(capsys, "log", "--dsn", db_dsn, "--format", "json", "--limit", "2")
    rows = json.loads(out)["rows"]
    assert (code, err) == (0, "")
    assert [row["version"] for row in rows] == [11, 10]
    assert set(rows[0]) == {
        "version", "changeset", "label", "checksum", "outcome", "fingerprint", "error",
        "duration_ms", "recorded_at", "recorded_by", "caverns_version",
    }  # fmt: skip
    assert rows[0]["label"] == "2_table"
    assert re.search(r"[+-]\d\d:\d\d$", rows[0]["recorded_at"])


def test_status_of_applied_steps_succeeds(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert (code, err) == (0, "")
    assert [line.split() for line in out.splitlines()] == [
        ["LABEL", "STATUS", "VERSION", "RISK"],
        ["1_schema", "applied", "10", "safe"],
        ["2_table", "applied", "11", "safe"],
        ["✅", "All", "2", "steps", "of", "changeset", "app", "applied."],
    ]


def test_status_of_a_pending_step_is_a_finding(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert code == chromie.EXIT_FINDING
    assert [line.split() for line in out.splitlines()] == [
        ["LABEL", "STATUS", "VERSION", "RISK"],
        ["1_schema", "pending", "-", "safe"],
        ["2_table", "pending", "-", "safe"],
    ]
    assert err == "❌ 2 of 2 steps of changeset app not applied: 1_schema (pending), 2_table (pending).\n"


def test_status_takes_the_changeset_name_from_the_option(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    code, _, err = _run(capsys, "status", str(directory), "--dsn", db_dsn, "--changeset", "other")
    assert code == chromie.EXIT_FINDING
    assert "of changeset other not applied" in err


def test_status_json_shape(ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    (directory / "3_later.sql").write_text("ANALYZE", encoding="utf-8")
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (chromie.EXIT_FINDING, "")
    assert json.loads(out) == {
        "schema_version": 1,
        "changeset": "app",
        "steps": [
            {"label": "1_schema", "status": "applied", "version": 10, "risk": "safe", "findings": []},
            {"label": "2_table", "status": "applied", "version": 11, "risk": "safe", "findings": []},
            {"label": "3_later", "status": "pending", "version": None, "risk": "safe", "findings": []},
        ],
    }


def test_status_of_a_step_before_the_baseline_is_a_finding(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    nozdormu.baseline(ledger_conn, nozdormu.Changeset.from_directory("app", directory))
    (directory / "0_early.sql").write_text("ANALYZE", encoding="utf-8")
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert code == chromie.EXIT_FINDING
    assert [line.split() for line in out.splitlines()] == [
        ["LABEL", "STATUS", "VERSION", "RISK"],
        ["0_early", "before_baseline", "11", "safe"],
        ["1_schema", "applied", "10", "safe"],
        ["2_table", "applied", "11", "safe"],
    ]
    assert err == "❌ 1 of 3 steps of changeset app not applied: 0_early (before_baseline).\n"


def test_status_json_of_applied_steps_succeeds(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (0, "")
    assert [step["status"] for step in json.loads(out)["steps"]] == ["applied", "applied"]


RISKY_STEPS = {
    "3_drop.sql": "DROP TABLE nozdormu_test.t",
    "4_idx.sql": "CREATE INDEX t_id ON nozdormu_test.t (id);\nALTER TABLE nozdormu_test.t ALTER COLUMN id SET NOT NULL",
    "5_odd.sql": "FROBNICATE nozdormu_test.t",
}


def _write_steps(directory: Path, steps: dict[str, str]) -> None:
    for file_name, sql in steps.items():
        (directory / file_name).write_text(sql, encoding="utf-8")


def test_status_shows_each_steps_risk_with_its_reasons(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    _write_steps(directory, RISKY_STEPS)
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert code == chromie.EXIT_FINDING
    rows = out.splitlines()
    assert rows[0].split() == ["LABEL", "STATUS", "VERSION", "RISK"]
    assert [row.split(None, 3)[3] for row in rows[1:]] == [
        "safe",
        "safe",
        "destructive (DROP TABLE)",
        "lock_hazard (CREATE INDEX without CONCURRENTLY, SET NOT NULL)",
        "unknown (unrecognised statement)",
    ]


def test_status_lists_the_steps_that_need_an_acknowledgement(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    _write_steps(directory, RISKY_STEPS)
    _, _, err = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert err.splitlines()[1] == (
        "⚠️ 3 steps need an acknowledgement to apply: 3_drop (destructive), 4_idx (lock_hazard), 5_odd (unknown)."
    )


def test_status_acknowledgement_warning_is_singular_for_one_step(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    _write_steps(directory, {"3_drop.sql": RISKY_STEPS["3_drop.sql"]})
    _, _, err = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert err.splitlines()[1] == "⚠️ 1 step needs an acknowledgement to apply: 3_drop (destructive)."


def test_status_skips_applied_and_unknown_status_steps_in_the_warning(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    _write_steps(directory, {"3_drop.sql": RISKY_STEPS["3_drop.sql"], "3_drop.check.sql": "SELECT true"})
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert code == chromie.EXIT_FINDING
    assert "3_drop    unknown" in out
    assert "acknowledgement" not in err


def test_status_has_no_warning_when_every_step_is_applied_even_if_risky(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    _write_steps(directory, {"3_drop.sql": RISKY_STEPS["3_drop.sql"]})
    changeset = Changeset.from_directory(directory.name, directory)
    nozdormu.apply(ledger_conn, changeset, acknowledge=frozenset({"3_drop"}))
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert (code, err) == (0, "")
    assert "3_drop    applied" in out
    assert "destructive (DROP TABLE)" in out


def test_status_has_no_warning_when_the_pending_steps_are_safe(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nozdormu.install(ledger_conn)
    _, _, err = _run(capsys, "status", str(_changeset_directory(tmp_path)), "--dsn", db_dsn)
    assert "acknowledgement" not in err


def test_status_json_carries_risk_and_findings(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    _write_steps(directory, {"3_drop.sql": RISKY_STEPS["3_drop.sql"]})
    code, out, err = _run(capsys, "status", str(directory), "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (chromie.EXIT_FINDING, "")
    steps = json.loads(out)["steps"]
    assert steps[0]["risk"] == "safe"
    assert steps[0]["findings"] == []
    assert steps[2] == {
        "label": "3_drop",
        "status": "pending",
        "version": None,
        "risk": "destructive",
        "findings": [{"risk": "destructive", "statement": 1, "reason": "DROP TABLE"}],
    }


def test_status_of_a_missing_directory_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nozdormu.install(ledger_conn)
    code, out, err = _run(capsys, "status", str(tmp_path / "missing"), "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "missing' is not a directory" in err


def test_status_without_an_installed_ledger_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "status", str(_changeset_directory(tmp_path)), "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "call install()" in err


# --- drift ---------------------------------------------------------------------------------

ADD_COLUMN = "ALTER TABLE nozdormu_test.t ADD COLUMN extra text"
CHECK_FILE = "2_table.check.sql"
TABLE_CHECK = "SELECT to_regclass('nozdormu_test.t') IS NOT NULL"


def _out_of_band(conn: Any, *statements: str) -> None:
    conn.rollback()
    with conn.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
    conn.commit()


def test_drift_of_an_unchanged_database_is_clean(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    code, out, err = _run(capsys, "drift", str(directory), "--dsn", db_dsn)
    assert (code, err) == (0, "")
    first, last = out.splitlines()
    assert re.fullmatch(
        r"ℹ️ Comparing with the fingerprint at ledger version 11 \(schemas: .*nozdormu_test.*\)\.", first
    )
    assert last == "✅ No drift — the live schema matches the fingerprint at ledger version 11."


def test_drift_lists_each_difference_and_exits_1(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _installed_and_applied(ledger_conn, _changeset_directory(tmp_path))
    _out_of_band(ledger_conn, "DROP TABLE nozdormu_test.t", "CREATE TABLE nozdormu_test.u (id int)")
    code, out, err = _run(capsys, "drift", "--dsn", db_dsn, "--schema", "nozdormu_test")
    assert code == chromie.EXIT_FINDING
    assert out.splitlines() == [
        "ℹ️ Comparing with the fingerprint at ledger version 11 (schemas: nozdormu_test).",
        "-  table   nozdormu_test.t",
        "+  table   nozdormu_test.u",
        "-  column  nozdormu_test.t.id",
        "+  column  nozdormu_test.u.id",
    ]
    assert err == "❌ Drift: 4 differences.\n"


def test_drift_says_difference_in_the_singular(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _installed_and_applied(ledger_conn, _changeset_directory(tmp_path))
    _out_of_band(ledger_conn, ADD_COLUMN)
    code, out, err = _run(capsys, "drift", "--dsn", db_dsn, "--schema", "nozdormu_test")
    assert (code, err) == (chromie.EXIT_FINDING, "❌ Drift: 1 difference.\n")
    assert out.splitlines()[1:] == ["+  column  nozdormu_test.t.extra"]


def test_drift_narrows_to_the_schemas_named(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _installed_and_applied(ledger_conn, _changeset_directory(tmp_path))
    _out_of_band(ledger_conn, ADD_COLUMN)
    code, out, _ = _run(capsys, "drift", "--dsn", db_dsn, "--schema", "public")
    assert code == 0 and "(schemas: public)" in out
    code, out, _ = _run(capsys, "drift", "--dsn", db_dsn, "--schema", "public", "--schema", "nozdormu_test")
    assert code == chromie.EXIT_FINDING and "(schemas: nozdormu_test, public)" in out


def test_drift_reports_a_step_whose_check_is_now_false(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    (directory / CHECK_FILE).write_text(TABLE_CHECK, encoding="utf-8")
    _installed_and_applied(ledger_conn, directory)
    _out_of_band(ledger_conn, "DROP TABLE nozdormu_test.t")
    code, out, err = _run(capsys, "drift", str(directory), "--dsn", db_dsn, "--schema", "nozdormu_test")
    assert code == chromie.EXIT_FINDING
    assert out.splitlines()[1:] == [
        "-  table   nozdormu_test.t",
        "-  column  nozdormu_test.t.id",
        "~  step    app/2_table: recorded applied, check now false",
    ]
    assert err == "❌ Drift: 3 differences.\n"
    code, out, _ = _run(capsys, "drift", str(directory), "--dsn", db_dsn, "--changeset", "other", "--schema", "public")
    assert code == 0  # another changeset has no recorded steps: nothing disagrees, and public is unchanged


def test_drift_json_of_a_clean_database(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _installed_and_applied(ledger_conn, _changeset_directory(tmp_path))
    code, out, err = _run(capsys, "drift", "--dsn", db_dsn, "--format", "json", "--schema", "nozdormu_test")
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "schema_version": 1,
        "fingerprint_version": 11,
        "schemas": ["nozdormu_test"],
        "differences": [],
        "disagreements": [],
    }


def test_drift_json_of_a_drifted_database(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    (directory / CHECK_FILE).write_text(TABLE_CHECK, encoding="utf-8")
    _installed_and_applied(ledger_conn, directory)
    _out_of_band(ledger_conn, "DROP TABLE nozdormu_test.t")
    code, out, err = _run(
        capsys, "drift", str(directory), "--dsn", db_dsn, "--format", "json", "--schema", "nozdormu_test"
    )
    assert (code, err) == (chromie.EXIT_FINDING, "")
    assert json.loads(out) == {
        "schema_version": 1,
        "fingerprint_version": 11,
        "schemas": ["nozdormu_test"],
        "differences": [
            {"kind": "table", "name": "nozdormu_test.t", "change": "removed"},
            {"kind": "column", "name": "nozdormu_test.t.id", "change": "removed"},
        ],
        "disagreements": [{"changeset": "app", "label": "2_table", "version": 11}],
    }


def test_drift_takes_the_changeset_name_from_the_option(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    (directory / CHECK_FILE).write_text(TABLE_CHECK, encoding="utf-8")
    _installed_and_applied(ledger_conn, directory)
    _out_of_band(ledger_conn, "DROP TABLE nozdormu_test.t")
    _, out, _ = _run(capsys, "drift", str(directory), "--dsn", db_dsn, "--format", "json", "--changeset", "app")
    assert [d["label"] for d in json.loads(out)["disagreements"]] == ["2_table"]


def test_drift_changeset_without_a_directory_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    nozdormu.install(ledger_conn)
    code, out, err = _run(capsys, "drift", "--dsn", db_dsn, "--changeset", "app")
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "--changeset needs a DIRECTORY" in err


def test_drift_without_a_fingerprint_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    nozdormu.install(ledger_conn)
    code, out, err = _run(capsys, "drift", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "no fingerprint is recorded yet" in err


def test_drift_without_an_installed_ledger_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "drift", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "call install()" in err


def test_drift_of_an_unwatched_schema_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _installed_and_applied(ledger_conn, _changeset_directory(tmp_path))
    code, _, err = _run(capsys, "drift", "--dsn", db_dsn, "--schema", "caverns")
    assert code == chromie.EXIT_USAGE and "'caverns' is not watched" in err


# --- as-of -----------------------------------------------------------------------------------

USERS = "CREATE TABLE nozdormu_test.users (id int PRIMARY KEY, email text, nickname text, active boolean, tags jsonb)"
TAKEN = r"taken \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC"


def _epoch_of(conn: Any, *statements: str, name: str = "run-42") -> epochs.Epoch:
    """Caverns installed, nozdormu_test.users created, filled by *statements* and snapshotted as epoch *name*."""
    nozdormu.install(conn)
    with conn.cursor() as cursor:
        for statement in ("CREATE SCHEMA nozdormu_test", USERS, *statements):
            cursor.execute(statement)
    conn.commit()
    epochs.register(conn, "nozdormu_test", "users")
    return epochs.snapshot(conn, name)


def test_as_of_prints_the_header_and_the_table(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    taken = _epoch_of(
        ledger_conn,
        "INSERT INTO nozdormu_test.users VALUES (10, 'bob@example.org', NULL, false, '{\"a\": 1}'),"
        " (2, 'ann@example.org', 'annie', true, '[1, \"x\"]')",
    )
    code, out, err = _run(capsys, "as-of", "run-42", "nozdormu_test.users", "--dsn", db_dsn)
    assert (code, err) == (0, "")
    header, *lines = out.splitlines()
    assert re.fullmatch(
        rf"ℹ️ nozdormu_test\.users at epoch run-42 \(ledger version {taken.ledger_version}, {TAKEN}\):"
        r" 2 rows, key \(id\)\.",
        header,
    )
    assert [line.split() for line in lines] == [
        ["id", "email", "nickname", "active", "tags"],
        ["2", "ann@example.org", "annie", "true", '[1,"x"]'],
        ["10", "bob@example.org", "-", "false", '{"a":1}'],
    ]


def test_as_of_says_one_row_in_the_singular_and_prints_no_table_for_none(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _epoch_of(ledger_conn, "INSERT INTO nozdormu_test.users (id) VALUES (1)")
    _, out, _ = _run(capsys, "as-of", "run-42", "nozdormu_test.users", "--dsn", db_dsn)
    assert out.splitlines()[0].endswith("): 1 row, key (id).")
    assert out.splitlines()[2].split() == ["1", "-", "-", "-", "-"]
    with ledger_conn.cursor() as cursor:
        cursor.execute("DELETE FROM nozdormu_test.users")
    ledger_conn.commit()
    epochs.snapshot(ledger_conn, "empty")
    code, out, _ = _run(capsys, "as-of", "empty", "nozdormu_test.users", "--dsn", db_dsn)
    assert code == 0 and len(out.splitlines()) == 1 and out.endswith("): 0 rows, key (id).\n")


def test_as_of_limits_to_twenty_rows_by_default_and_says_so(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _epoch_of(ledger_conn, "INSERT INTO nozdormu_test.users (id) SELECT generate_series(1, 25)")
    code, out, _ = _run(capsys, "as-of", "run-42", "nozdormu_test.users", "--dsn", db_dsn)
    lines = out.splitlines()
    assert code == 0 and lines[0].endswith("): 25 rows, key (id).")
    assert [line.split()[0] for line in lines[2:-1]] == [str(i) for i in range(1, 21)]
    assert lines[-1] == "ℹ️ Showing 20 of 25 rows — --limit 0 shows all."
    _, out, _ = _run(capsys, "as-of", "run-42", "nozdormu_test.users", "--dsn", db_dsn, "--limit", "0")
    assert len(out.splitlines()) == 2 + 25 and "Showing" not in out
    _, out, _ = _run(capsys, "as-of", "run-42", "nozdormu_test.users", "--dsn", db_dsn, "--limit", "3")
    assert out.splitlines()[-1] == "ℹ️ Showing 3 of 25 rows — --limit 0 shows all."


def test_as_of_json_shape(ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    taken = _epoch_of(
        ledger_conn,
        "INSERT INTO nozdormu_test.users VALUES (2, 'ann@example.org', NULL, true, '{\"a\": [1]}'),"
        " (1, 'x', 'y', NULL, NULL)",
    )
    code, out, err = _run(capsys, "as-of", "run-42", "nozdormu_test.users", "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "schema_version": 1,
        "epoch": "run-42",
        "ledger_version": taken.ledger_version,
        "taken_at": taken.taken_at.isoformat(),
        "schema": "nozdormu_test",
        "table": "users",
        "key": ["id"],
        "columns": [
            {"name": "id", "type": "integer"},
            {"name": "email", "type": "text"},
            {"name": "nickname", "type": "text"},
            {"name": "active", "type": "boolean"},
            {"name": "tags", "type": "jsonb"},
        ],
        "row_count": 2,
        "rows": [
            {"id": 1, "email": "x", "nickname": "y", "active": None, "tags": None},
            {"id": 2, "email": "ann@example.org", "nickname": None, "active": True, "tags": {"a": [1]}},
        ],
    }
    _, out, _ = _run(
        capsys, "as-of", "run-42", "nozdormu_test.users", "--dsn", db_dsn, "--format", "json", "--limit", "1"
    )
    parsed = json.loads(out)
    assert (parsed["row_count"], len(parsed["rows"])) == (2, 1)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("nope", "nozdormu_test.users"), "no epoch is named 'nope'"),
        (("run-42", "nozdormu_test.other"), "epoch 'run-42' has no table nozdormu_test.other"),
        (("run-42", "a.b.c"), "epoch 'run-42' has no table a.b.c"),
    ],
)
def test_as_of_of_an_unknown_epoch_or_a_missing_table_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...], message: str
) -> None:
    _epoch_of(ledger_conn)
    code, out, err = _run(capsys, "as-of", *argv, "--dsn", db_dsn)
    assert (code, out, err) == (chromie.EXIT_USAGE, "", f"❌ {message}\n")


def test_as_of_of_a_deleted_epoch_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    taken = _epoch_of(ledger_conn)
    with ledger_conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO caverns.epoch_deletion (epoch, caverns_version) VALUES (%s, 'test')", (taken.epoch,)
        )
    ledger_conn.commit()
    code, out, err = _run(capsys, "as-of", "run-42", "nozdormu_test.users", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert re.fullmatch(r"❌ epoch 'run-42' was deleted at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\n", err)


def test_as_of_without_an_installed_ledger_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "as-of", "run-42", "public.users", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "call install()" in err


@pytest.mark.parametrize("table", ["public", ".users", "public.", "."])
def test_as_of_refuses_a_table_that_is_not_schema_dot_table(table: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        chromie.main(["as-of", "run-42", table])
    assert raised.value.code == chromie.EXIT_USAGE
    assert f"expected SCHEMA.TABLE, got {table!r}" in capsys.readouterr().err


def test_as_of_splits_the_table_at_the_first_dot() -> None:
    args = chromie.build_parser().parse_args(["as-of", "e", "s.a.b"])
    assert args.table == ("s", "a.b")
    assert (args.epoch, args.limit) == ("e", chromie.DEFAULT_LIMIT)


def test_as_of_refuses_a_bad_limit(capsys: pytest.CaptureFixture[str]) -> None:
    for limit in ("-1", "many"):
        with pytest.raises(SystemExit) as raised:
            chromie.main(["as-of", "e", "s.t", "--limit", limit])
        assert raised.value.code == chromie.EXIT_USAGE
    assert "--limit" in capsys.readouterr().err


# --- diff ------------------------------------------------------------------------------------

CODES = "CREATE TABLE nozdormu_test.codes (code text PRIMARY KEY, label text)"
MIXED_LINES = [
    "~  column  nozdormu_test.codes.label: text → character varying(5)",
    '~  row     nozdormu_test.codes (code="x"): label',
    "-  column  nozdormu_test.users.tags",
    "+  column  nozdormu_test.users.age",
    "+  row     nozdormu_test.users (id=3)",
    "-  row     nozdormu_test.users (id=1)",
    "~  row     nozdormu_test.users (id=2): nickname",
]


def _two_epochs(conn: Any, *between: str) -> tuple[epochs.Epoch, epochs.Epoch]:
    """Caverns installed, `users` and `codes` filled and snapshotted as run-1; *between* run, then run-2."""
    nozdormu.install(conn)
    with conn.cursor() as cursor:
        for statement in (
            "CREATE SCHEMA nozdormu_test",
            USERS,
            CODES,
            "INSERT INTO nozdormu_test.users VALUES (1, 'ann@example.org', NULL, true, NULL),"
            " (2, 'bob@example.org', 'bobby', true, '[1]')",
            "INSERT INTO nozdormu_test.codes VALUES ('x', 'old'), ('y', 'same')",
        ):
            cursor.execute(statement)
    conn.commit()
    epochs.register(conn, "nozdormu_test", "users")
    epochs.register(conn, "nozdormu_test", "codes")
    first = epochs.snapshot(conn, "run-1")
    with conn.cursor() as cursor:
        for statement in between:
            cursor.execute(statement)
    conn.commit()
    return first, epochs.snapshot(conn, "run-2")


MIXED_CHANGES = (
    "DELETE FROM nozdormu_test.users WHERE id = 1",
    "INSERT INTO nozdormu_test.users VALUES (3, 'cy@example.org', NULL, false, NULL)",
    "UPDATE nozdormu_test.users SET nickname = 'bob' WHERE id = 2",
    "ALTER TABLE nozdormu_test.users DROP COLUMN tags, ADD COLUMN age int",
    "UPDATE nozdormu_test.codes SET label = 'new' WHERE code = 'x'",
    "ALTER TABLE nozdormu_test.codes ALTER COLUMN label TYPE varchar(5)",
)


def test_diff_prints_each_difference_and_exits_1(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = _two_epochs(ledger_conn, *MIXED_CHANGES)
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn)
    assert code == chromie.EXIT_FINDING
    assert out.splitlines() == [
        f"ℹ️ Comparing epoch run-1 (ledger version {first.ledger_version})"
        f" with run-2 (ledger version {second.ledger_version}).",
        *MIXED_LINES,
    ]
    assert err == "❌ 7 differences in 2 tables.\n"


def test_diff_says_difference_and_table_in_the_singular(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_epochs(ledger_conn, "UPDATE nozdormu_test.codes SET label = 'new' WHERE code = 'y'")
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn)
    assert (code, err) == (chromie.EXIT_FINDING, "❌ 1 difference in 1 table.\n")
    assert out.splitlines()[1:] == ['~  row  nozdormu_test.codes (code="y"): label']


def test_diff_quotes_a_string_key_as_json(ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    _two_epochs(ledger_conn, "INSERT INTO nozdormu_test.codes VALUES ('é\"q', 'n')")
    _, out, _ = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn)
    assert out.splitlines()[1:] == ['+  row  nozdormu_test.codes (code="é\\"q")']


def test_diff_prints_a_table_in_one_epoch_only_as_added_or_removed(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_epochs(ledger_conn)
    with ledger_conn.cursor() as cursor:
        cursor.execute("CREATE TABLE nozdormu_test.extra (id int PRIMARY KEY)")
    ledger_conn.commit()
    epochs.register(ledger_conn, "nozdormu_test", "extra")
    epochs.snapshot(ledger_conn, "run-3")
    code, out, err = _run(capsys, "diff", "run-2", "run-3", "--dsn", db_dsn)
    assert (code, err) == (chromie.EXIT_FINDING, "❌ 1 difference in 1 table.\n")
    assert out.splitlines()[1:] == ["+  table  nozdormu_test.extra"]
    _, out, _ = _run(capsys, "diff", "run-3", "run-2", "--dsn", db_dsn)
    assert out.splitlines()[1:] == ["-  table  nozdormu_test.extra"]


def test_diff_of_identical_epochs_succeeds(ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    first, second = _two_epochs(ledger_conn)
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"ℹ️ Comparing epoch run-1 (ledger version {first.ledger_version})"
        f" with run-2 (ledger version {second.ledger_version}).",
        "✅ No differences between epochs run-1 and run-2.",
    ]


def test_diff_narrows_to_the_tables_named(ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    _two_epochs(ledger_conn, *MIXED_CHANGES)
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn, "--table", "nozdormu_test.codes")
    assert (code, err) == (chromie.EXIT_FINDING, "❌ 2 differences in 1 table.\n")
    assert out.splitlines()[1:] == MIXED_LINES[:2]
    both = ("--table", "nozdormu_test.users", "--table", "nozdormu_test.codes")
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn, *both)
    assert (code, out.splitlines()[1:], err) == (chromie.EXIT_FINDING, MIXED_LINES, "❌ 7 differences in 2 tables.\n")


def test_diff_of_a_table_neither_epoch_has_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_epochs(ledger_conn)
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn, "--table", "nozdormu_test.nope")
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert err == "❌ neither epoch 'run-1' nor 'run-2' has table nozdormu_test.nope\n"


@pytest.mark.parametrize("table", ["public", ".users", "public.", "."])
def test_diff_refuses_a_table_that_is_not_schema_dot_table(table: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        chromie.main(["diff", "a", "b", "--table", table])
    assert raised.value.code == chromie.EXIT_USAGE
    assert f"expected SCHEMA.TABLE, got {table!r}" in capsys.readouterr().err


def test_diff_parses_the_epochs_and_the_repeatable_table() -> None:
    parser = chromie.build_parser()
    assert parser.parse_args(["diff", "a", "b"]).table is None
    args = parser.parse_args(["diff", "a", "b", "--table", "s.t", "--table", "u.v.w"])
    assert (args.old, args.new, args.table) == ("a", "b", [("s", "t"), ("u", "v.w")])


def test_diff_json_shape(ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    first, second = _two_epochs(ledger_conn, *MIXED_CHANGES)
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (chromie.EXIT_FINDING, "")
    assert json.loads(out) == {
        "schema_version": 1,
        "old": {"epoch": "run-1", "ledger_version": first.ledger_version},
        "new": {"epoch": "run-2", "ledger_version": second.ledger_version},
        "tables": [
            {
                "schema": "nozdormu_test",
                "table": "codes",
                "change": "changed",
                "key": ["code"],
                "columns": [
                    {"name": "label", "change": "changed", "old_type": "text", "new_type": "character varying(5)"}
                ],
                "added": [],
                "removed": [],
                "changed": [{"key": {"code": "x"}, "old": {"label": "old"}, "new": {"label": "new"}}],
            },
            {
                "schema": "nozdormu_test",
                "table": "users",
                "change": "changed",
                "key": ["id"],
                "columns": [
                    {"name": "tags", "change": "removed", "old_type": "jsonb", "new_type": None},
                    {"name": "age", "change": "added", "old_type": None, "new_type": "integer"},
                ],
                "added": [{"id": 3}],
                "removed": [{"id": 1}],
                "changed": [{"key": {"id": 2}, "old": {"nickname": "bobby"}, "new": {"nickname": "bob"}}],
            },
        ],
    }


def test_diff_json_of_identical_epochs_succeeds(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = _two_epochs(ledger_conn)
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "schema_version": 1,
        "old": {"epoch": "run-1", "ledger_version": first.ledger_version},
        "new": {"epoch": "run-2", "ledger_version": second.ledger_version},
        "tables": [],
    }


@pytest.mark.parametrize("argv", [("nope", "run-2"), ("run-1", "nope")])
def test_diff_of_an_unknown_epoch_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    _two_epochs(ledger_conn)
    code, out, err = _run(capsys, "diff", *argv, "--dsn", db_dsn)
    assert (code, out, err) == (chromie.EXIT_USAGE, "", "❌ no epoch is named 'nope'\n")


def test_diff_of_a_key_that_changed_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_epochs(ledger_conn)
    epochs.register(ledger_conn, "nozdormu_test", "users", key=["email"])
    epochs.snapshot(ledger_conn, "run-3")
    code, out, err = _run(capsys, "diff", "run-2", "run-3", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert err.startswith(
        "❌ the key of nozdormu_test.users differs between epochs 'run-2' (id integer) and 'run-3' (email text)"
    )
    code, _, _ = _run(capsys, "diff", "run-2", "run-3", "--dsn", db_dsn, "--table", "nozdormu_test.codes")
    assert code == 0


def test_diff_without_an_installed_ledger_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "diff", "run-1", "run-2", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "call install()" in err


# --- epochs and delete-epoch -----------------------------------------------------------------

EPOCH_HEADERS = ["EPOCH", "NAME", "LEDGER", "TAKEN_AT", "(UTC)", "BY", "TABLES", "ROWS", "DELETED", "(UTC)"]
USER_ROWS = (
    "INSERT INTO nozdormu_test.users VALUES (1, 'ann@example.org', NULL, true, NULL),"
    " (2, 'bob@example.org', 'bobby', true, '[1]')"
)


def _three_epochs_of_users(conn: Any) -> list[epochs.Epoch]:
    """`users` with two rows snapshotted as run-1, run-2 and run-3."""
    first = _epoch_of(conn, USER_ROWS, name="run-1")
    return [first, *(epochs.snapshot(conn, name) for name in ("run-2", "run-3"))]


def _kept_rows(conn: Any) -> list[tuple[str, int]]:
    """(epoch name, rows kept) for every epoch."""
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT e.name, count(r.epoch) FROM caverns.epoch e LEFT JOIN caverns.epoch_row r ON r.epoch = e.epoch"
            " GROUP BY e.name ORDER BY e.name"
        )
        rows = [(name, count) for name, count in cursor.fetchall()]
    conn.commit()
    return rows


def _token_ends(line: str) -> list[int]:
    return [match.end() for match in re.finditer(r"\S+", line)]


def test_epochs_prints_the_epochs_newest_first_with_a_dash_for_a_live_one(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    run1, run2, run3 = _three_epochs_of_users(ledger_conn)
    epochs.delete(ledger_conn, ["run-2"])
    code, out, err = _run(capsys, "epochs", "--dsn", db_dsn)
    assert (code, err) == (0, "")
    header, *lines = out.splitlines()
    assert header.split() == EPOCH_HEADERS
    rows = [line.split() for line in lines]
    assert [r[:3] for r in rows] == [[str(e.epoch), e.name, str(e.ledger_version)] for e in (run3, run2, run1)]
    assert [r[6:8] for r in rows] == [["1", "2"]] * 3  # tables, rows
    assert [r[8:] for r in (rows[0], rows[2])] == [["-"], ["-"]]
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", " ".join(rows[1][8:]))
    ends = _token_ends(header)
    for line in lines:  # EPOCH, LEDGER, TABLES and ROWS are right-aligned under their headers
        assert [_token_ends(line)[i] for i in (0, 2, 6, 7)] == [ends[i] for i in (0, 2, 6, 7)]


def test_epochs_json_shape(ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    _epoch_of(ledger_conn, USER_ROWS, name="run-1")
    run2 = epochs.snapshot(ledger_conn, "run-2")
    (deleted,) = epochs.delete(ledger_conn, ["run-1"])
    code, out, err = _run(capsys, "epochs", "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (0, "")
    newest, oldest = json.loads(out)["epochs"]
    assert newest == {
        "epoch": run2.epoch,
        "name": "run-2",
        "ledger_version": run2.ledger_version,
        "taken_at": run2.taken_at.isoformat(),
        "taken_by": run2.taken_by,
        "caverns_version": run2.caverns_version,
        "deleted_at": None,
        "tables": [
            {
                "schema": "nozdormu_test",
                "table": "users",
                "key": ["id"],
                "columns": [
                    {"name": "id", "type": "integer"},
                    {"name": "email", "type": "text"},
                    {"name": "nickname", "type": "text"},
                    {"name": "active", "type": "boolean"},
                    {"name": "tags", "type": "jsonb"},
                ],
                "row_count": 2,
            }
        ],
    }
    assert deleted.deleted_at is not None
    assert (oldest["name"], oldest["deleted_at"]) == ("run-1", deleted.deleted_at.isoformat())


def test_epochs_limit(ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    _three_epochs_of_users(ledger_conn)
    code, out, _ = _run(capsys, "epochs", "--dsn", db_dsn, "--limit", "2", "--format", "json")
    assert (code, [e["name"] for e in json.loads(out)["epochs"]]) == (0, ["run-3", "run-2"])
    code, out, _ = _run(capsys, "epochs", "--dsn", db_dsn, "--limit", "0", "--format", "json")
    assert [e["name"] for e in json.loads(out)["epochs"]] == ["run-3", "run-2", "run-1"]


def test_epochs_with_none_says_so_and_json_is_an_empty_list(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    nozdormu.install(ledger_conn)
    assert _run(capsys, "epochs", "--dsn", db_dsn) == (0, "ℹ️ Nothing to show — no epoch is recorded.\n", "")
    assert _run(capsys, "epochs", "--dsn", db_dsn, "--format", "json") == (
        0,
        '{\n  "schema_version": 1,\n  "epochs": []\n}\n',
        "",
    )


def test_epochs_without_an_installed_ledger_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "epochs", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "call install()" in err


def test_delete_epoch_with_yes_deletes_and_says_so(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _three_epochs_of_users(ledger_conn)
    code, out, err = _run(capsys, "delete-epoch", "run-1", "run-3", "--yes", "--dsn", db_dsn)
    assert (code, err) == (0, "")
    assert out == "✅ Deleted epoch run-3 (2 rows in 1 table).\n✅ Deleted epoch run-1 (2 rows in 1 table).\n"
    assert _kept_rows(ledger_conn) == [("run-1", 0), ("run-2", 2), ("run-3", 0)]


def test_delete_epoch_json_lists_the_deleted_epochs(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _three_epochs_of_users(ledger_conn)
    code, out, err = _run(capsys, "delete-epoch", "run-2", "run-2", "--yes", "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (0, "")
    (deleted,) = json.loads(out)["epochs"]
    assert deleted["name"] == "run-2"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT.*[+-]\d\d:\d\d", deleted["deleted_at"])
    assert deleted["tables"][0]["row_count"] == 2
    assert _kept_rows(ledger_conn) == [("run-1", 2), ("run-2", 0), ("run-3", 2)]


def test_delete_epoch_dry_run_deletes_nothing(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _three_epochs_of_users(ledger_conn)
    code, out, err = _run(capsys, "delete-epoch", "run-1", "run-2", "--dry-run", "--dsn", db_dsn)
    assert (code, err) == (0, "")
    first, second, last = out.splitlines()  # newest first, as delete returns them
    assert re.fullmatch(rf"ℹ️ Would delete epoch run-2 \(2 rows in 1 table, {TAKEN}\)\.", first)
    assert re.fullmatch(rf"ℹ️ Would delete epoch run-1 \(2 rows in 1 table, {TAKEN}\)\.", second)
    assert last == "ℹ️ Dry run — nothing deleted."
    code, out, err = _run(capsys, "delete-epoch", "run-1", "--dry-run", "--yes", "--dsn", db_dsn, "--format", "json")
    assert (code, err) == (0, "")
    (planned,) = json.loads(out)["epochs"]
    assert (planned["name"], planned["deleted_at"]) == ("run-1", None)
    assert _kept_rows(ledger_conn) == [("run-1", 2), ("run-2", 2), ("run-3", 2)]
    assert _query_count(ledger_conn) == 0


def _query_count(conn: Any) -> int:
    with conn.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM caverns.epoch_deletion")
        (count,) = cursor.fetchone()
    conn.commit()
    return int(count)


def test_delete_epoch_without_yes_needs_a_terminal(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _three_epochs_of_users(ledger_conn)
    monkeypatch.setattr(console, "interactive", lambda: False)
    code, out, err = _run(capsys, "delete-epoch", "run-1", "--dsn", db_dsn)
    assert (code, out, err) == (chromie.EXIT_USAGE, "", "❌ delete-epoch needs --yes when not run interactively\n")
    assert _query_count(ledger_conn) == 0


def test_delete_epoch_interactive_yes_deletes(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _three_epochs_of_users(ledger_conn)
    monkeypatch.setattr(console, "interactive", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    code, out, err = _run(capsys, "delete-epoch", "run-1", "run-2", "--dsn", db_dsn)
    assert code == 0
    assert err == "Delete 2 epochs (run-2, run-1) and their 4 rows? [y/N] "
    assert out.count("✅ Deleted epoch") == 2
    assert _kept_rows(ledger_conn) == [("run-1", 0), ("run-2", 0), ("run-3", 2)]


@pytest.mark.parametrize("answer", ["n\n", "\n", ""])
def test_delete_epoch_interactive_no_or_end_of_input_deletes_nothing(
    answer: str,
    ledger_conn: Any,
    db_dsn: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _three_epochs_of_users(ledger_conn)
    monkeypatch.setattr(console, "interactive", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    code, out, err = _run(capsys, "delete-epoch", "run-1", "--dsn", db_dsn)
    assert (code, out) == (0, "ℹ️ Aborted — no changes were made.\n")
    assert err == "Delete 1 epoch (run-1) and their 2 rows? [y/N] "
    assert _kept_rows(ledger_conn) == [("run-1", 2), ("run-2", 2), ("run-3", 2)]
    assert _query_count(ledger_conn) == 0


@pytest.mark.parametrize(
    ("names", "message"),
    [
        (("run-1", "nope"), "no epoch is named 'nope'"),
        (("run-1", "run-2"), r"epoch 'run-2' was deleted at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC"),
    ],
)
def test_delete_epoch_of_an_unknown_or_deleted_epoch_is_a_usage_error_and_deletes_nothing(
    names: tuple[str, ...], message: str, ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _three_epochs_of_users(ledger_conn)
    epochs.delete(ledger_conn, ["run-2"])
    code, out, err = _run(capsys, "delete-epoch", *names, "--yes", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert re.fullmatch(f"❌ {message}\n", err)
    assert _kept_rows(ledger_conn) == [("run-1", 2), ("run-2", 0), ("run-3", 2)]
    code, _, err = _run(capsys, "delete-epoch", *names, "--dry-run", "--dsn", db_dsn)
    assert code == chromie.EXIT_USAGE
    assert re.fullmatch(f"❌ {message}\n", err)


def test_delete_epoch_needs_an_epoch_name(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        chromie.main(["delete-epoch", "--yes", "--dsn", "x"])
    assert raised.value.code == chromie.EXIT_USAGE
    assert "EPOCH" in capsys.readouterr().err


# --- timewalk ------------------------------------------------------------------------------

BOOM = "SELECT 1 / 0"
LATER_LABELS = ("email", "orders", "orders_idx")  # the steps `timeline` applies, in order
LATER_SQL = tuple(step.sql for step in LATER.steps)


def _timewalk(
    capsys: pytest.CaptureFixture[str], version: int, db_dsn: str, scratch_dsn: str, *argv: str
) -> tuple[int, str, str]:
    return _run(capsys, "timewalk", str(version), "--dsn", db_dsn, "--scratch-dsn", scratch_dsn, *argv)


def _step_directory(tmp_path: Path, sql: str, name: str = "supplied") -> tuple[Path, Step]:
    """A changeset directory of one step `boom`, and that step as the ledger would hold it."""
    directory = tmp_path / name
    directory.mkdir()
    file = directory / "boom.sql"
    file.write_text(sql, encoding="utf-8")
    return directory, Step.from_file(file)


def test_timewalk_prints_the_replayed_rows_and_the_match(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, versions = timeline(ledger_conn, tmp_path)
    code, out, err = _timewalk(capsys, versions[-1], db_dsn, scratch_dsn)
    lines = out.splitlines()
    assert (code, err) == (chromie.EXIT_OK, "")
    assert lines[0] == f"ℹ️ Timewalk to ledger version {versions[-1]} from the schema dump of version {base}."
    assert [line.split() for line in lines[1:-2]] == [
        ["VERSION", "CHANGESET", "LABEL", "REPLAYED"],
        *([str(v), "app_later", label, "archive"] for v, label in zip(versions, LATER_LABELS, strict=True)),
    ]
    assert lines[2].startswith(f"{versions[0]:>7}  app_later")  # the version is right-aligned under VERSION
    assert lines[-2] == f"ℹ️ Comparing with the fingerprint at ledger version {versions[-1]}."
    assert lines[-1] == f"✅ The rebuilt schema matches the fingerprint recorded at version {versions[-1]}."
    assert scratch_dsn not in out + err


def test_timewalk_reads_the_scratch_connection_string_from_the_environment(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    monkeypatch.setenv(chromie.ENV_SCRATCH_DSN, scratch_dsn)
    code, out, err = _run(capsys, "timewalk", str(versions[-1]), "--dsn", db_dsn)
    assert (code, err) == (chromie.EXIT_OK, "")
    assert out.splitlines()[-1].startswith("✅ The rebuilt schema matches")


def test_timewalk_to_the_baseline_says_nothing_was_replayed(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, _ = timeline(ledger_conn, tmp_path)
    code, out, err = _timewalk(capsys, base, db_dsn, scratch_dsn)
    assert (code, err) == (chromie.EXIT_OK, "")
    assert out.splitlines() == [
        f"ℹ️ Timewalk to ledger version {base} from the schema dump of version {base}.",
        f"ℹ️ Nothing to replay — no ledger row after the schema dump of version {base}.",
        f"ℹ️ Comparing with the fingerprint at ledger version {base}.",
        f"✅ The rebuilt schema matches the fingerprint recorded at version {base}.",
    ]


def test_timewalk_to_a_version_without_a_fingerprint_compares_nothing(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    code, out, err = _timewalk(capsys, versions[0], db_dsn, scratch_dsn)
    assert (code, err) == (chromie.EXIT_OK, "")
    assert out.splitlines()[-1] == (
        f"ℹ️ No fingerprint recorded at version {versions[0]}: the rebuilt schema was not compared."
    )


def test_timewalk_json_shape(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, versions = timeline(ledger_conn, tmp_path)
    code, out, err = _timewalk(capsys, versions[-1], db_dsn, scratch_dsn, "--format", "json")
    assert (code, err) == (chromie.EXIT_OK, "")
    assert json.loads(out) == {
        "schema_version": 1,
        "version": versions[-1],
        "dump_version": base,
        "replayed": [
            {"version": v, "changeset": "app_later", "label": label, "source": "archive"}
            for v, label in zip(versions, LATER_LABELS, strict=True)
        ],
        "skipped": [],
        "fingerprint_version": versions[-1],
        "differences": [],
    }


def test_timewalk_lists_a_difference_and_exits_1(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timeline(ledger_conn, tmp_path)
    _out_of_band(ledger_conn, "ALTER TABLE nozdormu_test.users ADD COLUMN nickname text")
    more = Changeset("app_more", [Step("more", "CREATE TABLE nozdormu_test.more (id integer)")])
    (entry,) = nozdormu.apply(ledger_conn, more, on_drift="warn")
    code, out, err = _timewalk(capsys, entry.version, db_dsn, scratch_dsn)
    assert code == chromie.EXIT_FINDING
    assert out.splitlines()[-1] == "-  column  nozdormu_test.users.nickname"
    assert out.splitlines()[-2] == (f"ℹ️ Comparing with the fingerprint at ledger version {entry.version}.")
    assert err == "❌ Rebuild differs: 1 difference.\n"


def test_timewalk_json_lists_a_difference(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timeline(ledger_conn, tmp_path)
    _out_of_band(ledger_conn, "ALTER TABLE nozdormu_test.users ADD COLUMN nickname text")
    more = Changeset("app_more", [Step("more", "CREATE TABLE nozdormu_test.more (id integer)")])
    (entry,) = nozdormu.apply(ledger_conn, more, on_drift="warn")
    code, out, _ = _timewalk(capsys, entry.version, db_dsn, scratch_dsn, "--format", "json")
    assert code == chromie.EXIT_FINDING
    assert json.loads(out)["differences"] == [
        {"kind": "column", "name": "nozdormu_test.users.nickname", "change": "removed"}
    ]


def test_timewalk_exits_1_for_an_accepted_row_and_lists_it(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    legacy = Changeset("app_legacy", [Step("legacy", "SELECT 1", check="SELECT true")])
    (entry,) = nozdormu.apply(ledger_conn, legacy, accept=["legacy"])
    code, out, err = _timewalk(capsys, entry.version, db_dsn, scratch_dsn)
    assert code == chromie.EXIT_FINDING
    assert [line.split() for line in out.splitlines()][-3][-4:] == ["app_legacy", "legacy", "skipped", "(accepted)"]
    assert err == "⚠️ 1 failed or accepted row left out: the rebuilt schema may differ from the recorded one.\n"


def test_timewalk_json_lists_a_skipped_row_with_its_reason(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timeline(ledger_conn, tmp_path)
    legacy = Changeset("app_legacy", [Step("legacy", "SELECT 1", check="SELECT true")])
    (entry,) = nozdormu.apply(ledger_conn, legacy, accept=["legacy"])
    code, out, _ = _timewalk(capsys, entry.version, db_dsn, scratch_dsn, "--format", "json")
    assert code == chromie.EXIT_FINDING
    assert json.loads(out)["skipped"] == [
        {"version": entry.version, "changeset": "app_legacy", "label": "legacy", "reason": "accepted"}
    ]


def test_timewalk_does_not_count_a_skipped_caverns_row(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timeline(ledger_conn, tmp_path)
    own = record_row(ledger_conn, Step("later_own", "SELECT 'a later release'"), changeset="caverns")
    code, out, err = _timewalk(capsys, own, db_dsn, scratch_dsn)
    assert (code, err) == (chromie.EXIT_OK, "")
    assert out.splitlines()[-2].split()[-4:] == ["caverns", "later_own", "skipped", "(caverns)"]


def test_timewalk_replays_a_row_from_a_changeset_directory(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timeline(ledger_conn, tmp_path)
    directory, step = _step_directory(tmp_path, "SELECT 1")
    version = record_row(ledger_conn, step)  # written by hand: nothing archived its SQL
    code, _, err = _timewalk(capsys, version, db_dsn, scratch_dsn)  # without the directory the row is refused
    assert (code, "boom" in err) == (chromie.EXIT_USAGE, True)
    code, out, err = _timewalk(capsys, version, db_dsn, scratch_dsn, "--changeset", str(directory))
    assert (code, err) == (chromie.EXIT_OK, "")
    assert out.splitlines()[-2].split() == [str(version), "app_later", "boom", "changeset"]


def test_timewalk_of_a_failing_step_is_a_finding(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timeline(ledger_conn, tmp_path)
    directory, step = _step_directory(tmp_path, BOOM)
    version = record_row(ledger_conn, step)
    code, out, err = _timewalk(capsys, version, db_dsn, scratch_dsn, "--changeset", str(directory))
    assert (code, out) == (chromie.EXIT_FINDING, "")
    assert err.splitlines()[:2] == [f"❌ Step failed: boom (ledger version {version})", "22012: division by zero"]
    assert scratch_dsn not in err


def test_timewalk_of_a_failing_step_prints_nothing_on_stdout_in_json(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timeline(ledger_conn, tmp_path)
    directory, step = _step_directory(tmp_path, BOOM)
    version = record_row(ledger_conn, step)
    argv = ("--changeset", str(directory), "--format", "json")
    code, out, err = _timewalk(capsys, version, db_dsn, scratch_dsn, *argv)
    assert (code, out) == (chromie.EXIT_FINDING, "")
    assert err.startswith(f"❌ Step failed: boom (ledger version {version})\n22012: division by zero")


def test_timewalk_names_the_scratch_database_when_it_cannot_connect(
    ledger_conn: Any, scratch_dsn: str, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    absent = scratch_dsn.replace("caverns_test_scratch", "caverns_test_absent")
    code, out, err = _timewalk(capsys, versions[-1], db_dsn, absent)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert err.startswith("❌ cannot connect to the scratch database: ")
    assert absent not in err and "password" not in err


def test_timewalk_refuses_the_source_as_the_scratch_database(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    code, out, err = _timewalk(capsys, versions[-1], db_dsn, db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "the scratch database is the source database" in err


def test_timewalk_of_an_unknown_version_is_a_usage_error(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    code, out, _ = _timewalk(capsys, versions[-1] + 100, db_dsn, scratch_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")


def test_timewalk_without_a_scratch_connection_string_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(chromie.ENV_SCRATCH_DSN, raising=False)
    code, out, err = _run(capsys, "timewalk", "3", "--dsn", db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "No scratch connection string" in err and chromie.ENV_SCRATCH_DSN in err


def test_timewalk_of_a_missing_changeset_directory_is_a_usage_error(
    ledger_conn: Any,
    scratch_conn: Any,
    scratch_dsn: str,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = _timewalk(capsys, 3, db_dsn, scratch_dsn, "--changeset", str(tmp_path / "missing"))
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "missing" in err


def test_timewalk_never_echoes_a_connection_string(
    ledger_conn: Any, scratch_conn: Any, scratch_dsn: str, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    unreachable = make_conninfo(scratch_dsn, dbname="caverns_no_such_database")
    code, out, err = _timewalk(capsys, 3, db_dsn, unreachable)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "cannot connect" in err and unreachable not in err and scratch_dsn not in err


@pytest.mark.parametrize("version", ["0", "-1", "two"])
def test_timewalk_refuses_a_version_that_is_not_a_positive_integer(version: str) -> None:
    with pytest.raises(SystemExit) as raised:
        chromie.main(["timewalk", version])
    assert raised.value.code == chromie.EXIT_USAGE


# --- show ----------------------------------------------------------------------------------


def _show(capsys: pytest.CaptureFixture[str], version: int, db_dsn: str, *argv: str) -> tuple[int, str, str]:
    return _run(capsys, "show", str(version), "--dsn", db_dsn, *argv)


def test_show_prints_the_sql_verbatim_and_nothing_else(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    code, out, err = _show(capsys, versions[2], db_dsn)  # a step that carries the no-transaction marker line
    assert (code, err) == (chromie.EXIT_OK, "")
    assert out == f"{LATER_SQL[2]}\n"
    code, out, err = _show(capsys, versions[1], db_dsn)
    assert (code, out, err) == (chromie.EXIT_OK, f"{LATER_SQL[1]}\n", "")


def test_show_prints_an_own_step_from_caverns_own_changeset(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    timeline(ledger_conn, tmp_path)
    code, out, err = _show(capsys, 1, db_dsn)
    assert (code, err) == (chromie.EXIT_OK, "")
    assert out == nozdormu.own_changeset().steps[0].sql.rstrip("\n") + "\n"
    assert "CREATE TABLE" in out and not out.startswith(("ℹ", "✅"))


def test_show_json_shape(ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    code, out, err = _show(capsys, versions[0], db_dsn, "--format", "json")
    assert (code, err) == (chromie.EXIT_OK, "")
    shown = json.loads(out)
    assert list(shown) == ["schema_version", "version", "changeset", "label", "checksum", "outcome", "source", "sql"]
    assert shown == {
        "schema_version": 1,
        "version": versions[0],
        "changeset": "app_later",
        "label": "email",
        "checksum": LATER.steps[0].checksum,
        "outcome": "applied",
        "source": "archive",
        "sql": LATER.steps[0].sql,
    }


def test_show_json_of_an_own_step_has_the_changeset_source(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    timeline(ledger_conn, tmp_path)
    code, out, _ = _show(capsys, 1, db_dsn, "--format", "json")
    shown = json.loads(out)
    assert (code, shown["changeset"], shown["label"], shown["source"]) == (
        chromie.EXIT_OK,
        "caverns",
        "ledger",
        "changeset",
    )


@pytest.mark.parametrize("format_", ["text", "json"])
def test_show_of_a_row_without_archived_sql_exits_2_with_nothing_on_stdout(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], format_: str
) -> None:
    timeline(ledger_conn, tmp_path)
    version = record_row(ledger_conn, Step("manual", "SELECT 1"))
    code, out, err = _show(capsys, version, db_dsn, "--format", format_)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert err == (
        f"❌ Version {version} (changeset app_later, step manual) has no archived SQL"
        " — the row predates the step archive.\n"
    )


@pytest.mark.parametrize("format_", ["text", "json"])
def test_show_of_an_unknown_version_exits_2(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], format_: str
) -> None:
    timeline(ledger_conn, tmp_path)
    code, out, err = _show(capsys, 1_000_000, db_dsn, "--format", format_)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "1000000" in err


def test_show_without_an_installed_ledger_exits_2(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _show(capsys, 1, db_dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "install" in err


def test_show_never_echoes_a_connection_string(
    ledger_conn: Any, db_dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    unreachable = make_conninfo(db_dsn, dbname="caverns_no_such_database")
    code, out, err = _show(capsys, 1, unreachable)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "cannot connect" in err and unreachable not in err and db_dsn not in err


@pytest.mark.parametrize("version", ["0", "-1", "two"])
def test_show_refuses_a_version_that_is_not_a_positive_integer(version: str) -> None:
    with pytest.raises(SystemExit) as raised:
        chromie.main(["show", version])
    assert raised.value.code == chromie.EXIT_USAGE


# --- apply -------------------------------------------------------------------------------


def _apply(
    capsys: pytest.CaptureFixture[str], db_dsn: str, directory: Path, *argv: str, yes: bool = True
) -> tuple[int, str, str]:
    return _run(capsys, "apply", str(directory), "--dsn", db_dsn, *(["--yes"] if yes else []), *argv)


def _ledger_count(conn: Any) -> int:
    conn.rollback()
    return len(nozdormu.history(conn, limit=None))


def test_apply_runs_the_pending_steps_then_says_there_is_nothing_to_apply(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    code, out, err = _apply(capsys, db_dsn, directory)
    lines = out.splitlines()
    assert (code, err) == (0, "")
    assert lines[0].split() == ["LABEL", "STATUS", "VERSION", "RISK", "ACTION"]
    assert [line.split() for line in lines[1:3]] == [
        ["1_schema", "pending", "-", "safe", "run"],
        ["2_table", "pending", "-", "safe", "run"],
    ]
    assert lines[3].split() == ["VERSION", "LABEL", "OUTCOME"]
    assert [line.split() for line in lines[4:6]] == [["10", "1_schema", "applied"], ["11", "2_table", "applied"]]
    assert lines[-1] == "✅ Apply complete — 2 steps recorded for changeset app."
    expected = (0, "ℹ️ Nothing to apply — every step of changeset app is applied.\n", "")
    assert _apply(capsys, db_dsn, directory) == expected


def test_apply_dry_run_shows_the_plan_and_writes_nothing(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    before = _ledger_count(ledger_conn)
    code, out, err = _apply(capsys, db_dsn, directory, "--dry-run", yes=False)
    lines = out.splitlines()
    assert (code, err) == (0, "")
    assert lines[0].split() == ["LABEL", "STATUS", "VERSION", "RISK", "ACTION"]
    assert lines[1].split()[-1] == "run"
    assert lines[-1] == "ℹ️ Dry run — nothing applied."
    assert _ledger_count(ledger_conn) == before


def test_apply_of_a_step_that_cannot_run_exits_2_and_its_dry_run_prints_the_plan(
    capsys: pytest.CaptureFixture[str], db_dsn: str, ledger_conn: Any, tmp_path: Path
) -> None:
    nozdormu.install(ledger_conn)
    directory = tmp_path / "app"
    directory.mkdir()
    _write_steps(directory, {"001_undo.sql": "ROLLBACK"})
    code, out, err = _apply(capsys, db_dsn, directory, "--dry-run", yes=False)
    assert (code, err) == (chromie.EXIT_OK, "") and "001_undo" in out
    code, out, err = _apply(capsys, db_dsn, directory, "--acknowledge", "001_undo")
    assert code == chromie.EXIT_USAGE and err.startswith("❌ step '001_undo' cannot run: ROLLBACK ")
    assert _ledger_count(ledger_conn) == len(nozdormu.own_changeset().steps)


def test_apply_unattended_without_yes_is_a_usage_error(
    ledger_conn: Any,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    before = _ledger_count(ledger_conn)
    monkeypatch.setattr(console, "interactive", lambda: False)
    code, _, err = _apply(capsys, db_dsn, directory, yes=False)
    assert (code, err) == (chromie.EXIT_USAGE, "❌ apply needs --yes when not run interactively\n")
    assert _ledger_count(ledger_conn) == before


@pytest.mark.parametrize(("answer", "applies"), [("y\n", True), ("n\n", False), ("", False)])
def test_apply_interactive_asks_and_declining_writes_nothing(
    answer: str,
    applies: bool,
    ledger_conn: Any,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    before = _ledger_count(ledger_conn)
    monkeypatch.setattr(console, "interactive", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    code, out, err = _apply(capsys, db_dsn, directory, yes=False)
    assert (code, err) == (0, "Apply 2 steps of changeset app? [y/N] ")
    assert ("Apply complete" in out) is applies
    assert ("Aborted — no changes were made." in out) is not applies
    assert _ledger_count(ledger_conn) == before + (2 if applies else 0)


def test_apply_after_another_runner_finished_during_the_question_says_nothing_to_apply(
    ledger_conn: Any,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    before = _ledger_count(ledger_conn)

    def other_runner_finishes(question: str) -> bool:
        nozdormu.apply(ledger_conn, chromie._directory_changeset(str(directory), None))
        return True

    monkeypatch.setattr(console, "interactive", lambda: True)
    monkeypatch.setattr(console, "confirm", other_runner_finishes)
    code, out, err = _apply(capsys, db_dsn, directory, yes=False)
    assert (code, err) == (0, "")
    assert out.splitlines()[-1] == "ℹ️ Nothing to apply — every step of changeset app is applied."
    assert _ledger_count(ledger_conn) == before + 2


def test_apply_without_an_installed_ledger_names_chromie_install(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _apply(capsys, db_dsn, _changeset_directory(tmp_path))
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "chromie install" in err


def test_apply_guard_refusal_names_acknowledge_and_the_flag_lets_the_step_run(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    _write_steps(directory, {"3_drop.sql": "DROP TABLE nozdormu_test.t"})
    code, _, err = _apply(capsys, db_dsn, directory)
    assert code == chromie.EXIT_USAGE
    assert "Murozond refuses" in err and "--acknowledge LABEL" in err
    code, out, err = _apply(capsys, db_dsn, directory, "--acknowledge", "3_drop")
    assert code == 0
    assert "✅ Apply complete — 1 step recorded for changeset app." in out


def test_apply_conflict_names_reapply_and_accept_and_accept_records_it(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    _write_steps(directory, {"2_table.sql": "CREATE TABLE nozdormu_test.t (id int, x int)"})
    code, _, err = _apply(capsys, db_dsn, directory)
    assert code == chromie.EXIT_USAGE
    assert "2_table (conflict)" in err and "--reapply LABEL" in err and "--accept LABEL" in err
    code, out, _ = _apply(capsys, db_dsn, directory, "--dry-run", "--accept", "2_table")
    assert code == 0 and out.splitlines()[2].split()[-1] == "accept"
    code, out, _ = _apply(capsys, db_dsn, directory, "--accept", "2_table")
    assert code == 0 and out.splitlines()[-2].split()[1:] == ["2_table", "accepted"]
    assert nozdormu.history(ledger_conn, limit=1)[0].outcome == "accepted"


def test_apply_dry_run_marks_a_step_that_would_be_refused(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    _write_steps(directory, {"2_table.sql": "CREATE TABLE nozdormu_test.t (id int, x int)"})
    code, out, _ = _apply(capsys, db_dsn, directory, "--dry-run")
    assert code == 0 and out.splitlines()[2].split()[-1] == "refused"


def test_apply_a_failing_step_exits_1_with_the_database_error(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    _write_steps(directory, {"2_table.sql": f"{STEP_FILES['2_table.sql']};\n{STEP_FILES['2_table.sql']}"})
    code, out, err = _apply(capsys, db_dsn, directory)
    assert code == chromie.EXIT_FINDING, err
    assert '❌ Step failed: 2_table (ledger version 11)\n42P07: relation "t" already exists\n' in err
    assert nozdormu.history(ledger_conn, limit=1)[0].outcome == "failed"


def test_apply_accepts_a_zero_lock_timeout_and_refuses_a_negative_one(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    code, out, _ = _apply(capsys, db_dsn, directory, "--lock-timeout", "0")
    assert code == 0 and "Apply complete" in out
    with pytest.raises(SystemExit) as raised:
        chromie.main(["apply", str(directory), "--lock-timeout", "-1"])
    assert raised.value.code == chromie.EXIT_USAGE


def test_apply_json_prints_the_rows_written_and_the_plan_of_a_dry_run(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    code, out, _ = _apply(capsys, db_dsn, directory, "--dry-run", "--format", "json")
    plan = json.loads(out)
    assert code == 0 and plan["changeset"] == "app"
    assert [(s["label"], s["action"]) for s in plan["steps"]] == [("1_schema", "run"), ("2_table", "run")]
    code, out, _ = _apply(capsys, db_dsn, directory, "--format", "json")
    result = json.loads(out)
    assert code == 0 and result["changeset"] == "app"
    assert [row["label"] for row in result["written"]] == ["1_schema", "2_table"]
    code, out, _ = _apply(capsys, db_dsn, directory, "--format", "json")
    assert (code, json.loads(out)) == (0, {"schema_version": 1, "changeset": "app", "written": []})


def test_apply_drift_refusal_names_on_drift_warn_and_the_flag_proceeds(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    _out_of_band(ledger_conn, ADD_COLUMN)
    _write_steps(directory, {"3_more.sql": "CREATE TABLE nozdormu_test.u (id int)"})
    code, _, err = _apply(capsys, db_dsn, directory)
    assert code == chromie.EXIT_USAGE
    assert "differs from the fingerprint" in err and "--on-drift warn" in err
    code, out, _ = _apply(capsys, db_dsn, directory, "--on-drift", "warn")
    assert code == 0 and "✅ Apply complete — 1 step recorded for changeset app." in out


def test_apply_a_flag_that_does_not_fit_a_step_is_refused_with_the_librarys_hint(
    ledger_conn: Any,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    monkeypatch.setattr(console, "interactive", lambda: False)
    code, out, _ = _apply(capsys, db_dsn, directory, "--dry-run", "--accept", "1_schema")
    assert code == 0 and out.splitlines()[1].split()[-1] == "refused"
    code, _, err = _apply(capsys, db_dsn, directory, "--accept", "1_schema", yes=False)
    assert code == chromie.EXIT_USAGE and "--yes" not in err
    _write_steps(directory, {"1_schema.check.sql": "SELECT true"})  # present without a ledger row: unknown
    code, out, _ = _apply(capsys, db_dsn, directory, "--dry-run", "--reapply", "1_schema")
    assert code == 0 and out.splitlines()[1].split()[-2:] == ["safe", "refused"]


def test_apply_unattended_without_yes_on_a_conflict_names_the_flags_not_yes(
    ledger_conn: Any,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    _write_steps(directory, {"2_table.sql": "CREATE TABLE nozdormu_test.t (id int, x int)"})
    monkeypatch.setattr(console, "interactive", lambda: False)
    code, _, err = _apply(capsys, db_dsn, directory, yes=False)
    assert code == chromie.EXIT_USAGE and "--reapply LABEL" in err and "--yes" not in err


def test_apply_with_every_step_applied_still_validates_the_labels(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _installed_and_applied(ledger_conn, directory)
    code, out, err = _apply(capsys, db_dsn, directory, "--acknowledge", "typo")
    assert code == chromie.EXIT_USAGE and out == "" and "typo" in err


def _baseline(
    capsys: pytest.CaptureFixture[str], db_dsn: str, directory: Path, *argv: str, yes: bool = True
) -> tuple[int, str, str]:
    return _run(capsys, "baseline", str(directory), "--dsn", db_dsn, *(["--yes"] if yes else []), *argv)


def test_baseline_records_every_step_and_status_then_shows_them_applied(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    first = _ledger_count(ledger_conn) + 1
    code, out, err = _baseline(capsys, db_dsn, directory)
    lines = out.splitlines()
    assert (code, err) == (0, "")
    assert [line.split() for line in lines[1:3]] == [
        [str(first), "1_schema", "baseline"],
        [str(first + 1), "2_table", "baseline"],
    ]
    assert lines[-1] == (
        f"✅ Baseline complete — changeset app recorded through step 2_table (ledger versions {first}–{first + 1};"
        " schemas: every schema but pg_*, information_schema and caverns)."
    )
    code, out, _ = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert code == 0 and out.count("  applied  ") == 2


def test_baseline_through_records_a_prefix_and_later_steps_stay_pending(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    code, out, err = _baseline(capsys, db_dsn, directory, "--through", "1_schema")
    assert (code, err) == (0, "")
    assert "recorded through step 1_schema (ledger version " in out
    code, out, _ = _run(capsys, "status", str(directory), "--dsn", db_dsn)
    assert code == chromie.EXIT_FINDING
    assert [line.split()[:2] for line in out.splitlines()[1:3]] == [["1_schema", "applied"], ["2_table", "pending"]]


def test_baseline_ignores_a_check_that_errors_on_a_step_past_through(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    _write_steps(directory, {"2_table.check.sql": "SELECT true FROM nozdormu_test.missing"})
    nozdormu.install(ledger_conn)
    code, _, err = _baseline(capsys, db_dsn, directory, "--through", "1_schema")
    assert (code, err) == (0, "")


def test_baseline_through_an_unknown_step_is_a_usage_error(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nozdormu.install(ledger_conn)
    code, out, err = _baseline(capsys, db_dsn, _changeset_directory(tmp_path), "--through", "nope")
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert "no step 'nope'" in err


def test_baseline_names_its_schemas_and_refuses_a_missing_one(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    code, out, err = _baseline(capsys, db_dsn, directory, "--schema", "no_such_schema")
    assert (code, out) == (chromie.EXIT_USAGE, "") and "no_such_schema" in err
    ledger_conn.rollback()
    code, out, _ = _baseline(capsys, db_dsn, directory, "--schema", "public", "--schema", "caverns_not")
    assert code == chromie.EXIT_USAGE
    code, out, err = _baseline(capsys, db_dsn, directory, "--schema", "public")
    assert (code, err) == (0, "") and out.splitlines()[-1].endswith("; schemas: public).")


def test_baseline_dry_run_lists_steps_and_schemas_and_writes_nothing(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    before = _ledger_count(ledger_conn)
    code, out, err = _baseline(capsys, db_dsn, directory, "--dry-run", "--schema", "public", yes=False)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "ℹ️ Would record 2 steps of changeset app: 1_schema, 2_table",
        "ℹ️ Schemas watched: public",
        "ℹ️ Dry run — nothing recorded.",
    ]
    assert _ledger_count(ledger_conn) == before


def test_baseline_json_of_a_run_and_of_a_dry_run(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    code, out, _ = _baseline(capsys, db_dsn, directory, "--dry-run", "--format", "json")
    assert (code, json.loads(out)) == (
        0,
        {"schema_version": 1, "changeset": "app", "steps": ["1_schema", "2_table"], "schemas": None, "dump": None},
    )
    code, out, _ = _baseline(capsys, db_dsn, directory, "--format", "json")
    payload = json.loads(out)
    assert code == 0 and payload["changeset"] == "app"
    assert [(e["label"], e["outcome"]) for e in payload["written"]] == [
        ("1_schema", "baseline"),
        ("2_table", "baseline"),
    ]


def test_a_second_baseline_is_refused(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    assert _baseline(capsys, db_dsn, directory)[0] == 0
    code, out, err = _baseline(capsys, db_dsn, directory)
    assert (code, out) == (chromie.EXIT_USAGE, "") and "already has ledger rows" in err


def test_baseline_unattended_without_yes_is_a_usage_error_and_declining_aborts(
    ledger_conn: Any,
    db_dsn: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    before = _ledger_count(ledger_conn)
    monkeypatch.setattr(console, "interactive", lambda: False)
    code, _, err = _baseline(capsys, db_dsn, directory, yes=False)
    assert (code, err) == (chromie.EXIT_USAGE, "❌ baseline needs --yes when not run interactively\n")
    monkeypatch.setattr(console, "interactive", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))
    code, out, err = _baseline(capsys, db_dsn, directory, "--through", "1_schema", yes=False)
    assert (code, out) == (0, "ℹ️ Aborted — no changes were made.\n")
    assert "Record 1 step of changeset app through step 1_schema as already applied" in err
    assert err.rstrip().endswith("A baseline cannot be undone. [y/N]")
    assert _ledger_count(ledger_conn) == before


def test_baseline_without_an_installed_ledger_names_chromie_install(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _baseline(capsys, db_dsn, _changeset_directory(tmp_path))
    assert (code, out) == (chromie.EXIT_USAGE, "") and "chromie install" in err


def test_baseline_keeps_a_valid_dump_and_refuses_one_with_data(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    bad = write_dump(tmp_path, DUMP + "INSERT INTO nozdormu_test.users VALUES (1, 'x');\n")
    code, out, _ = _baseline(capsys, db_dsn, directory, "--dump", str(bad))
    assert (code, out) == (chromie.EXIT_USAGE, "")
    ledger_conn.rollback()
    (tmp_path / "good").mkdir()
    good = write_dump(tmp_path / "good", DUMP)
    code, out, err = _baseline(capsys, db_dsn, directory, "--dump", str(good))
    assert (code, err) == (0, "")
    ledger_conn.rollback()
    with ledger_conn.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM caverns.schema_dump")
        assert cursor.fetchone() == (1,)


# --- a malformed connection string is never quoted -----------------------------------------


def _assert_not_quoted(printed: str, dsn: str, fragments: tuple[str, ...]) -> None:
    leaked = [number for number, part in enumerate((dsn, *fragments)) if part in printed]
    assert leaked == [], "the connection string, or part of it, was printed"


@pytest.mark.parametrize(("dsn", "fragments"), MALFORMED_DSNS)
def test_a_malformed_dsn_is_never_quoted(
    dsn: str, fragments: tuple[str, ...], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if (dsn, fragments) in MISREAD_DSNS:
        refusing_connect(monkeypatch, dsn)
    code, out, err = _run(capsys, "log", "--dsn", dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert err.startswith("❌ cannot connect: the connection string is malformed") and "percent-encode" in err
    _assert_not_quoted(out + err, dsn, fragments)


@pytest.mark.parametrize(("dsn", "fragments"), MALFORMED_DSNS)
def test_a_malformed_scratch_dsn_is_never_quoted(
    dsn: str, fragments: tuple[str, ...], db_dsn: str, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    if (dsn, fragments) in MISREAD_DSNS:
        refusing_connect(monkeypatch, dsn)
    code, out, err = _timewalk(capsys, 1, db_dsn, dsn)
    assert (code, out) == (chromie.EXIT_USAGE, "")
    assert err.startswith("❌ cannot connect to the scratch database: the connection string is malformed")
    _assert_not_quoted(out + err, dsn, fragments)


def test_a_malformed_dsn_from_the_environment_is_never_quoted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dsn, fragments = UNREADABLE_DSNS[0]
    monkeypatch.setenv(chromie.ENV_DSN, dsn)
    code, out, err = _run(capsys, "log")
    assert code == chromie.EXIT_USAGE and "malformed" in err
    _assert_not_quoted(out + err, dsn, fragments)


@pytest.mark.parametrize("dsn", REFUSED_DSNS)
def test_an_ordinary_connection_failure_keeps_the_drivers_message(dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = _run(capsys, "log", "--dsn", dsn)
    assert code == chromie.EXIT_USAGE and "cannot connect: " in err
    assert "127.0.0.1" in err and "malformed" not in err and "cret" not in err


# --- an argument mistake never quotes a connection string ----------------------------------

_URI, _URI_SECRETS = MISREAD_DSNS[0]
_PAIRS = ("host=h", "user=u", "password=s3cret")


@pytest.mark.parametrize(
    "argv",
    [
        ("--dsn", _URI, "log"),
        (f"--dsn={_URI}", "log"),
        ("log", _URI),
        ("log", "--dns", _URI),
        ("log", "--scratch-dsn", _URI),
        ("log", "--limit", _URI),
        ("log", "--dsn", *_PAIRS),
        ("--dsn", "PASSWORD=s3cret", "host=h", "log"),
        ("log", "--dsn", "host=h", "Password", "=", "s3cret"),
        ("log", "--password", "s3cret"),
        ("log", "--dsn", "host=h", "password:s3cret"),
        ("status", _URI),
        ("status", "--dsn", "host=h", "password=s3cret"),
        ("drift", _URI),
        ("apply", _URI),
        ("baseline", _URI),
        ("baseline", "steps", "--dump", _URI),
        ("timewalk", "3", "--changeset", _URI),
    ],
)
def test_an_argument_mistake_never_quotes_a_connection_string(
    argv: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        chromie.main(list(argv))
    captured = capsys.readouterr()
    assert (stopped.value.code, captured.out) == (chromie.EXIT_USAGE, "")
    _assert_not_quoted(captured.err, _URI, ("s3cret", *_URI_SECRETS))
    assert captured.err.startswith("usage: chromie")
    assert "may hold a connection string" in captured.err and "CAVERNS_DSN" in captured.err


def test_an_unquoted_dsn_before_the_command_does_not_print_its_password(capsys: pytest.CaptureFixture[str]) -> None:
    # argparse quotes only the first word here, so its own message stays.
    with pytest.raises(SystemExit) as stopped:
        chromie.main(["--dsn", *_PAIRS, "log"])
    captured = capsys.readouterr()
    assert stopped.value.code == chromie.EXIT_USAGE
    _assert_not_quoted(captured.out + captured.err, " ".join(_PAIRS), ("s3cret",))


@pytest.mark.parametrize("name", ["password notes", "password=x"])
def test_an_existing_path_that_looks_like_a_connection_string_is_accepted(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / name).mkdir()
    args = chromie.build_parser().parse_args(["baseline", name, "--dump", name])
    assert (args.directory, args.dump) == (name, Path(name))


@pytest.mark.parametrize("name", ["password=x", "password=" + "x" * 5000, "password=\0"])
def test_a_missing_path_that_looks_like_a_connection_string_is_refused(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        chromie.build_parser().parse_args(["status", name])
    assert "may hold a connection string" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("log", "--nope"), "unrecognized arguments: --nope"),
        (("log", "--limit", "password"), "argument --limit: 'password' is not an integer"),
        (("no-such-command",), "invalid choice: 'no-such-command'"),
    ],
)
def test_an_ordinary_argument_mistake_keeps_argparses_message(
    argv: tuple[str, ...], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        chromie.main(list(argv))
    assert stopped.value.code == chromie.EXIT_USAGE
    assert message in capsys.readouterr().err


# --- output that cannot be written ---------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]


def _spawn(dsn: str, *argv: str, stdout: int = subprocess.PIPE, **variables: str) -> subprocess.CompletedProcess[bytes]:
    """`chromie` in a process of its own; the connection string goes through the environment."""
    environ = {**os.environ, chromie.ENV_DSN: dsn, **variables}
    command = [sys.executable, "-m", "caverns_of_time.chromie", *argv]
    return subprocess.run(command, cwd=REPO_ROOT, env=environ, stdout=stdout, stderr=subprocess.PIPE, timeout=60)


def _spawn_into_a_closed_pipe(dsn: str, *argv: str, **variables: str) -> subprocess.CompletedProcess[bytes]:
    """`_spawn` with stdout a pipe whose reader is already gone."""
    reader, writer = os.pipe()
    os.close(reader)
    try:
        return _spawn(dsn, *argv, stdout=writer, **variables)
    finally:
        os.close(writer)


@pytest.mark.parametrize("encoding", ["ascii", "cp1252", "latin-1"])
def test_an_output_encoding_without_the_icons_does_not_fail_a_command(
    encoding: str, ledger_conn: Any, db_dsn: str, tmp_path: Path
) -> None:
    installed = _spawn(db_dsn, "install", PYTHONIOENCODING=encoding)
    assert (installed.returncode, installed.stderr) == (0, b"")
    applied = _spawn(db_dsn, "apply", str(_changeset_directory(tmp_path)), "--yes", PYTHONIOENCODING=encoding)
    assert (applied.returncode, applied.stderr) == (0, b"")
    assert rb"\u2705 Apply complete" in applied.stdout
    assert [e.label for e in nozdormu.history(ledger_conn, changeset="app")] == ["2_table", "1_schema"]


@pytest.mark.parametrize("unbuffered", ["", "1"], ids=["buffered", "unbuffered"])
def test_a_closed_stdout_pipe_does_not_stop_or_fail_a_command(
    unbuffered: str, ledger_conn: Any, db_dsn: str, tmp_path: Path
) -> None:
    nozdormu.install(ledger_conn)
    directory = str(_changeset_directory(tmp_path))
    for argv in (("apply", directory, "--yes"), ("log",), ("--help",), ("--version",)):
        run = _spawn_into_a_closed_pipe(db_dsn, *argv, PYTHONUNBUFFERED=unbuffered)
        assert (run.returncode, run.stderr) == (0, b""), argv
    assert [e.label for e in nozdormu.history(ledger_conn, changeset="app")] == ["2_table", "1_schema"]


@pytest.mark.parametrize("unbuffered", ["", "1"], ids=["buffered", "unbuffered"])
def test_a_finding_still_exits_1_with_a_closed_stdout_pipe(
    unbuffered: str, ledger_conn: Any, db_dsn: str, tmp_path: Path
) -> None:
    nozdormu.install(ledger_conn)
    directory = str(_changeset_directory(tmp_path))
    run = _spawn_into_a_closed_pipe(db_dsn, "status", directory, PYTHONUNBUFFERED=unbuffered)
    assert run.returncode == chromie.EXIT_FINDING
    assert run.stderr.decode().startswith("❌ 2 of 2 steps")
    assert b"BrokenPipe" not in run.stderr


def test_a_usage_error_still_exits_2_with_both_pipes_closed() -> None:
    reader, writer = os.pipe()
    os.close(reader)
    try:
        command = [sys.executable, "-m", "caverns_of_time.chromie", "no-such-command"]
        run = subprocess.run(command, cwd=REPO_ROOT, stdout=writer, stderr=writer, timeout=60)
    finally:
        os.close(writer)
    assert run.returncode == chromie.EXIT_USAGE


def test_a_stdout_closed_by_the_shell_does_not_fail_a_command(ledger_conn: Any, db_dsn: str) -> None:
    nozdormu.install(ledger_conn)
    command = ["sh", "-c", 'exec "$0" -m caverns_of_time.chromie show 1 >&-', sys.executable]
    environ = {**os.environ, chromie.ENV_DSN: db_dsn}
    run = subprocess.run(command, cwd=REPO_ROOT, env=environ, stderr=subprocess.PIPE, timeout=60)
    assert (run.returncode, run.stderr) == (0, b"")


def test_show_refuses_sql_that_stdout_cannot_encode_and_writes_nothing(
    ledger_conn: Any, db_dsn: str, tmp_path: Path
) -> None:
    nozdormu.install(ledger_conn)
    changeset = Changeset("app", [Step("snow", "SELECT '\u2603'")])
    nozdormu.apply(ledger_conn, changeset, acknowledge=["snow"])
    version = str(nozdormu.history(ledger_conn, changeset="app")[0].version)
    run = _spawn(db_dsn, "show", version, PYTHONIOENCODING="ascii")
    assert (run.returncode, run.stdout) == (chromie.EXIT_USAGE, b"")
    assert b"PYTHONIOENCODING=utf-8" in run.stderr and b"--format json" in run.stderr
    run = _spawn(db_dsn, "show", version, PYTHONIOENCODING="utf-8")
    assert (run.returncode, run.stdout) == (0, "SELECT '\u2603'\n".encode())


@pytest.mark.parametrize("stream", ["closed by the shell", "broken pipe"])
def test_confirm_answers_no_when_the_question_cannot_be_written(stream: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\ny\n"))
    if stream == "closed by the shell":
        monkeypatch.setattr(sys, "stderr", None)
        assert console.confirm("Go on?") is False
        return
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "w") as broken:
        monkeypatch.setattr(sys, "stderr", broken)
        assert console.confirm("Go on?") is False
        assert console.confirm("Go on?") is False  # also once the stream is known to be lost


# --- baseline --dry-run and its dump -------------------------------------------------------


@pytest.mark.parametrize("output", ["text", "json"])
@pytest.mark.parametrize(
    "content",
    [None, b"PGDMP\x01", b"COPY nozdormu_test.users (id) FROM stdin;\n1\n\\.\n"],
    ids=["missing", "custom format", "data"],
)
def test_baseline_dry_run_refuses_a_dump_the_real_run_would_refuse(
    content: bytes | None, output: str, ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: Any
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    before = _ledger_count(ledger_conn)
    dump = tmp_path / "dump.sql"
    if content is not None:
        dump.write_bytes(content)
    argv = ("--dump", str(dump), "--format", output)
    dry = _baseline(capsys, db_dsn, directory, "--dry-run", *argv, yes=False)
    real = _baseline(capsys, db_dsn, directory, *argv)
    assert dry == real
    assert dry[:2] == (chromie.EXIT_USAGE, "") and "dump.sql" in dry[2]
    assert _ledger_count(ledger_conn) == before


def test_baseline_dry_run_with_a_usable_dump_records_nothing(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _changeset_directory(tmp_path)
    nozdormu.install(ledger_conn)
    before = _ledger_count(ledger_conn)
    dump = write_dump(tmp_path)
    code, out, err = _baseline(capsys, db_dsn, directory, "--dry-run", "--dump", str(dump), yes=False)
    assert (code, err) == (0, "") and f"Schema dump kept: {dump}" in out
    assert _ledger_count(ledger_conn) == before


# --- the user's error handler, streams that fail and embedding callers ---------------------


@pytest.mark.parametrize(
    ("handler", "code", "shown"),
    [
        ("replace", 0, b"SELECT '?'\n"),
        ("backslashreplace", 0, b"SELECT '\\u2603'\n"),
        ("surrogateescape", 2, b""),
        ("strict", 2, b""),
    ],
)
def test_show_respects_the_error_handler_the_user_chose(
    handler: str, code: int, shown: bytes, ledger_conn: Any, db_dsn: str
) -> None:
    nozdormu.install(ledger_conn)
    changeset = Changeset("app", [Step("snow", "SELECT '\u2603'")])
    nozdormu.apply(ledger_conn, changeset, acknowledge=["snow"])
    version = str(nozdormu.history(ledger_conn, changeset="app")[0].version)
    run = _spawn(db_dsn, "show", version, PYTHONIOENCODING=f"ascii:{handler}")
    assert (run.returncode, run.stdout) == (code, shown)


@pytest.mark.parametrize(("handler", "icon"), [("replace", b"?? "), ("surrogateescape", rb"\u2139")])
def test_an_icon_is_escaped_only_where_the_handler_would_refuse_it(
    handler: str, icon: bytes, ledger_conn: Any, db_dsn: str
) -> None:
    nozdormu.install(ledger_conn)
    run = _spawn(db_dsn, "install", PYTHONIOENCODING=f"ascii:{handler}")
    assert (run.returncode, run.stderr) == (0, b"")
    assert run.stdout.startswith(icon)


def _spawn_onto_a_full_disk(dsn: str, stream: str, *argv: str, unbuffered: str) -> subprocess.CompletedProcess[bytes]:
    """`_spawn` with *stream* (`stdout` or `stderr`) on `/dev/full`, where every write fails for want of space."""
    environ = {**os.environ, chromie.ENV_DSN: dsn, "PYTHONUNBUFFERED": unbuffered}
    command = [sys.executable, "-m", "caverns_of_time.chromie", *argv]
    with open("/dev/full", "wb") as full:
        streams: dict[str, Any] = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, stream: full}
        return subprocess.run(command, cwd=REPO_ROOT, env=environ, timeout=60, **streams)


@pytest.mark.parametrize("unbuffered", ["", "1"], ids=["buffered", "unbuffered"])
def test_a_full_disk_behind_stderr_keeps_the_exit_code(unbuffered: str, ledger_conn: Any, db_dsn: str) -> None:
    nozdormu.install(ledger_conn)
    for dsn, argv in ((db_dsn, ("show", "9999")), ("", ("log",)), (db_dsn, ("no-such-command",))):
        run = _spawn_onto_a_full_disk(dsn, "stderr", *argv, unbuffered=unbuffered)
        assert (run.returncode, run.stdout) == (chromie.EXIT_USAGE, b""), argv


@pytest.mark.parametrize(
    ("unbuffered", "command"),
    [("", "log"), ("1", "log"), ("", "--help"), ("", "show")],
    ids=["buffered", "unbuffered", "help", "show"],
)
def test_a_full_disk_behind_stdout_exits_2_with_one_error_line(
    unbuffered: str, command: str, ledger_conn: Any, db_dsn: str
) -> None:
    nozdormu.install(ledger_conn)
    argv = (command, "1") if command == "show" else (command,)
    run = _spawn_onto_a_full_disk(db_dsn, "stdout", *argv, unbuffered=unbuffered)
    assert run.returncode == chromie.EXIT_USAGE
    lines = run.stderr.decode().splitlines()
    assert len(lines) == 1 and lines[0].startswith("❌ OSError: ")


class _Failing:
    """A stream of an embedding caller whose writes raise *error*; it has no `flush` and no `fileno`."""

    def __init__(self, error: OSError) -> None:
        self.error = error

    def write(self, value: str) -> int:
        raise self.error


class _FailingText(io.StringIO):
    """The same as a text stream, whose `fileno` raises `UnsupportedOperation`."""

    def __init__(self, error: OSError) -> None:
        super().__init__()
        self.error = error

    def write(self, value: str) -> int:
        raise self.error


@pytest.mark.parametrize("kind", [_Failing, _FailingText])
def test_a_failed_write_is_raised_only_for_stdout_and_a_real_error(
    kind: type[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for error in (BrokenPipeError(), ConnectionResetError()):
        monkeypatch.setattr(sys, "stdout", kind(error))
        console.info("lost")
    monkeypatch.setattr(sys, "stderr", kind(OSError(errno.ENOSPC, "full")))
    console.error("lost")
    monkeypatch.setattr(sys, "stdout", kind(OSError(errno.EIO, "broken disk")))
    with pytest.raises(OSError, match="broken disk"):
        console.info("not lost quietly")
    console.info("the stream is lost now")


@pytest.mark.parametrize("name", ["stdout", "stderr"])
def test_a_closed_stream_counts_as_absent(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, name, closed)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    console.info("note")
    console.error("broken")
    console.text("SELECT 1")
    assert console.confirm("Go on?") is (name == "stdout")
    argv = ["--version"] if name == "stdout" else ["no-such-command"]
    with pytest.raises(SystemExit) as raised:
        chromie.main(argv)
    assert raised.value.code == (0 if name == "stdout" else chromie.EXIT_USAGE)
    assert getattr(sys, name) is closed


class _WriteOnly:
    """A stream with `write` alone."""

    def __init__(self) -> None:
        self.written = ""

    def write(self, value: str) -> int:
        self.written += value
        return len(value)


def test_a_stream_without_flush_is_not_flushed(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _WriteOnly()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.delenv(chromie.ENV_DSN, raising=False)
    assert chromie.main(["log"]) == chromie.EXIT_USAGE


@pytest.mark.parametrize("handler", ["strict", "surrogateescape", "replace"])
@pytest.mark.parametrize("argv", [["--version"], ["log"]], ids=["system exit", "return"])
def test_main_gives_the_callers_stdout_its_error_handler_back(
    handler: str, argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8", errors=handler)
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.delenv(chromie.ENV_DSN, raising=False)
    if argv == ["log"]:
        assert chromie.main(argv) == chromie.EXIT_USAGE
    else:
        with pytest.raises(SystemExit):
            chromie.main(argv)
        assert raw.getvalue().startswith(b"chromie ")  # flushed
    assert stream.errors == handler


def test_a_dead_pipe_holding_the_callers_text_does_not_stop_the_command(
    ledger_conn: Any, db_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    read, write = os.pipe()
    os.close(read)
    closed = io.StringIO()
    closed.close()
    with open(write, "w", encoding="utf-8") as stream:
        stream.write("the caller's own, not yet flushed")
        monkeypatch.setattr(sys, "stdout", stream)
        monkeypatch.setattr(sys, "stderr", closed)
        assert chromie.main(["install", "--dsn", db_dsn]) == 0
        assert (sys.stdout, sys.stderr) == (stream, closed)
    assert nozdormu.history(ledger_conn)


class _GonePipe(io.RawIOBase):
    """A raw stream without a descriptor whose reader is gone, so every write keeps failing, as a socket's does."""

    gone = True

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        if self.gone:
            raise BrokenPipeError
        return len(data)


def test_a_lost_stream_that_keeps_failing_does_not_change_the_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _GonePipe()
    stream = io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", stream)
    try:
        with pytest.raises(SystemExit) as raised:
            chromie.main(["--version"])
        assert raised.value.code == 0
    finally:
        raw.gone = False  # so that closing the stream does not fail


@pytest.mark.parametrize(("descriptor", "argv"), [(1, "['--version']"), (2, "['log']")], ids=["stdout", "stderr"])
def test_a_descriptor_the_caller_closed_does_not_break_the_exit_code(descriptor: int, argv: str) -> None:
    # `os.open` reuses the closed number for the null device, which must then stay open for the flush at shutdown.
    # A stdout with an error handler of the user's own is not reconfigured, so its write is what fails.
    code = (
        f"import os, sys; from caverns_of_time import chromie; os.close({descriptor}); sys.exit(chromie.main({argv}))"
    )
    environ = {**os.environ, chromie.ENV_DSN: "", "PYTHONIOENCODING": "utf-8:replace", "PYTHONUNBUFFERED": ""}
    run = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=environ, capture_output=True, timeout=60)
    assert run.returncode == chromie.EXIT_USAGE
    assert b"Exception ignored" not in run.stderr
