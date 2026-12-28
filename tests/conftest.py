"""Shared fixtures: the PostgreSQL test connection and its guards (tests/README.md).

The connection string comes from CAVERNS_TEST_DSN and must point at this machine.
Without it a database test is skipped with a notice, unless CAVERNS_REQUIRE_DB=1
(set by dev_tools/verify.py and CI), which turns the skip into a failure and also
fails a whole run in which no database test passed.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import psycopg
import psycopg2
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from caverns_of_time import _connection
from caverns_of_time.nozdormu import Changeset, Step, apply, baseline, history, install

DSN_VARIABLE = "CAVERNS_TEST_DSN"
REQUIRE_DB_VARIABLE = "CAVERNS_REQUIRE_DB"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
DB_FIXTURES = {"db_dsn", "db_conn", "ledger_conn", "second_conn", "scratch_conn", "scratch_dsn"}
DB_MARKER = "db"
LEDGER_DRIVERS = {"psycopg": psycopg, "psycopg2": psycopg2}
# The throwaway database `scratch_conn` creates beside the test database and drops after each test.
SCRATCH_DATABASE = "caverns_test_scratch"
# Schemas the ledger tests create objects in, dropped around each test: `caverns` is Caverns' own,
# `nozdormu_test` is where the test changesets build their tables.
LEDGER_TEST_DROPS = (
    "DROP SCHEMA IF EXISTS caverns CASCADE",
    "DROP SCHEMA IF EXISTS nozdormu_test CASCADE",
)
# What a role that runs Caverns (not its owner) needs on the own schema after `install`: the README's grants.
RUNNER_GRANTS = (
    "GRANT USAGE ON SCHEMA caverns TO {role}",
    "GRANT SELECT, INSERT ON caverns.ledger, caverns.fingerprint, caverns.epoch, caverns.epoch_source,"
    " caverns.epoch_row, caverns.epoch_deletion, caverns.acknowledgement, caverns.drift,"
    " caverns.step_archive, caverns.schema_dump TO {role}",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON caverns.epoch_table TO {role}",
    "GRANT DELETE ON caverns.epoch_row TO {role}",
)
WAIT_SECONDS = 10.0
# libpq reads these when the connection string leaves them out, or (PGHOSTADDR) even when
# it names a host, so any of them can redirect a local-looking connection string.
REDIRECTING_VARIABLES = ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")
_PROBLEM_KEY = pytest.StashKey[str]()
_db_test_ids: set[str] = set()
_db_tests_passed = 0


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test that takes a database fixture with `db`."""
    for item in items:
        if DB_FIXTURES & set(getattr(item, "fixturenames", ())):
            item.add_marker(getattr(pytest.mark, DB_MARKER))
            _db_test_ids.add(item.nodeid)


def resolve_dsn(environ: dict[str, str]) -> tuple[str | None, str | None]:
    """(dsn, problem): the test connection string, or why there is none.

    A problem with a dsn of None is a failure when the database is required and a
    skip otherwise; a non-local host is always a failure (the dsn is returned too).
    """
    dsn = environ.get(DSN_VARIABLE)
    if not dsn:
        return None, f"{DSN_VARIABLE} is not set — database tests did not run (tests/README.md)"
    target = next((f"${name}" for name in REDIRECTING_VARIABLES if environ.get(name)), None)
    target = f"wherever {target} says" if target else non_local_target(dsn)
    if target:
        return dsn, f"{DSN_VARIABLE} points at {target} — tests connect to this machine only"
    return dsn, None


def non_local_target(dsn: str) -> str | None:
    """What makes *dsn* reach beyond this machine, as libpq reads it, or None when it is local.

    Every entry of `host` and `hostaddr` must be local (a host list or a query parameter can name
    a second server), a host must be named (else libpq falls back to the environment) and a
    service file entry is refused because its target is not visible here.
    """
    try:
        info = conninfo_to_dict(dsn)
    except psycopg.Error:
        return "an unreadable connection string"
    if info.get("service"):
        return f"service `{info['service']}`"
    hosts = [h for key in ("host", "hostaddr") for h in str(info.get(key) or "").split(",") if h]
    if not info.get("host"):
        return "no named host"
    remote = [h for h in hosts if h not in LOCAL_HOSTS]
    return f"`{remote[0]}`" if remote else None


def missing_db_run_problem(environ: dict[str, str], db_tests_passed: int) -> str | None:
    """Why a run that requires the database is not acceptable, or None.

    With CAVERNS_REQUIRE_DB=1 at least one database test must have passed: a run that deselected
    them (`-m "not db"`) or lost the files that hold them is not a verified run (hard rule 8).
    """
    if environ.get(REQUIRE_DB_VARIABLE) == "1" and db_tests_passed == 0:
        return f"{REQUIRE_DB_VARIABLE}=1 but no database test passed — the database tests did not run"
    return None


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    global _db_tests_passed
    if report.when == "call" and report.passed and report.nodeid in _db_test_ids:
        _db_tests_passed += 1


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    problem = missing_db_run_problem(dict(os.environ), _db_tests_passed)
    if problem and exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    if problem:
        session.config.stash[_PROBLEM_KEY] = problem


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    problem = config.stash.get(_PROBLEM_KEY, None)
    if problem:
        terminalreporter.write_line(f"❌ {problem}", red=True)


@pytest.fixture(scope="session")
def db_dsn() -> str:
    """The local test connection string; skips or fails per the module docstring."""
    dsn, problem = resolve_dsn(dict(os.environ))
    if problem and (dsn or os.environ.get(REQUIRE_DB_VARIABLE) == "1"):
        pytest.fail(problem, pytrace=False)
    if dsn is None:
        pytest.skip(problem or "")
    return dsn


@contextmanager
def rolled_back_connection(dsn: str) -> Iterator[psycopg.Connection]:
    """A connection whose uncommitted work is rolled back on exit."""
    with psycopg.connect(dsn) as conn:
        try:
            yield conn
        finally:
            conn.rollback()


@pytest.fixture
def db_conn(db_dsn: str) -> Iterator[psycopg.Connection]:
    """A connection whose uncommitted work is rolled back when the test ends."""
    with rolled_back_connection(db_dsn) as conn:
        yield conn


def _drop_ledger_schemas(conn: Any) -> None:
    conn.rollback()
    with conn.cursor() as cursor:
        for statement in LEDGER_TEST_DROPS:
            cursor.execute(statement)
    conn.commit()


@pytest.fixture(params=sorted(LEDGER_DRIVERS))
def ledger_conn(request: pytest.FixtureRequest, db_dsn: str) -> Iterator[Any]:
    """A non-autocommit connection, on each supported driver, to a database without a ledger.

    Nozdormu commits, so `db_conn`'s rollback cannot isolate it: the schemas the ledger tests use are
    dropped before and after each test instead.
    """
    conn = LEDGER_DRIVERS[request.param].connect(db_dsn)
    try:
        _drop_ledger_schemas(conn)
        yield conn
        _drop_ledger_schemas(conn)
    finally:
        conn.close()


@pytest.fixture
def second_conn(request: pytest.FixtureRequest, ledger_conn: Any, db_dsn: str) -> Iterator[Any]:
    """A second non-autocommit connection on the driver of `ledger_conn`, for tests of two runners.

    It depends on `ledger_conn`, so it is closed first: its open transaction cannot block the schema drops.
    """
    conn = LEDGER_DRIVERS[request.node.callspec.params["ledger_conn"]].connect(db_dsn)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _admin_connection(dsn: str) -> Iterator[psycopg.Connection]:
    """An autocommit connection to the test instance, for the statements that cannot run in a transaction."""
    with psycopg.connect(dsn, autocommit=True) as admin:
        yield admin


@pytest.fixture
def scratch_conn(request: pytest.FixtureRequest, ledger_conn: Any, db_dsn: str) -> Iterator[Any]:
    """A non-autocommit connection, on the driver of `ledger_conn`, to an empty throwaway database for Timewalking.

    The database `SCRATCH_DATABASE` is created on the local test instance (the guarded `db_dsn`, its database name
    replaced) before the test, dropped first if a crashed run left it, and dropped with `FORCE` after. It depends
    on `ledger_conn`, so its connection is closed before that one's schema drops.
    """
    driver = LEDGER_DRIVERS[request.node.callspec.params["ledger_conn"]]
    name = sql.Identifier(SCRATCH_DATABASE)
    drop = sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name)
    with _admin_connection(db_dsn) as admin:
        admin.execute(drop)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(name))
    conn = None
    try:
        conn = driver.connect(make_conninfo(db_dsn, dbname=SCRATCH_DATABASE))
        yield conn
    finally:
        if conn is not None:
            conn.close()
        with _admin_connection(db_dsn) as admin:
            admin.execute(drop)


@pytest.fixture
def scratch_dsn(scratch_conn: Any, db_dsn: str) -> str:
    """The connection string of the throwaway database `scratch_conn` created: the guarded `db_dsn`, its database name
    replaced, for a test that drives `chromie timewalk`."""
    return make_conninfo(db_dsn, dbname=SCRATCH_DATABASE)


def watch_refused_lock_tries(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """An event set once a runner was refused Caverns' advisory lock and pauses before its next try.

    A polling runner is never queued in `pg_locks` and its try is gone from `pg_stat_activity` at once, so the
    pause itself is watched: the `time` module `_connection` sees is replaced, nothing of the database.
    """
    refused = threading.Event()

    def pause(seconds: float) -> None:
        refused.set()
        time.sleep(seconds)

    monkeypatch.setattr(_connection, "time", SimpleNamespace(monotonic=time.monotonic, sleep=pause), raising=False)
    return refused


def wait_for_a_refused_try(refused: threading.Event) -> None:
    """Block until the event of `watch_refused_lock_tries` is set, or fail after WAIT_SECONDS."""
    if not refused.wait(WAIT_SECONDS):
        pytest.fail(f"no runner was refused the advisory lock within {WAIT_SECONDS} s")


class WatchedCursor:
    """A cursor that calls *before* with each statement it is about to run."""

    def __init__(self, cursor: Any, before: Callable[[str], None]) -> None:
        self._cursor = cursor
        self._before = before

    def execute(self, query: str, params: Any = None) -> Any:
        self._before(query)
        return self._cursor.execute(query, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


def change_before(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, statement: str, change: Callable[[], object]
) -> list[str]:
    """Call *change* once, just before a `read_only` transaction of *module* runs *statement*: another session's
    commit between two statements of one read. The list returned holds *statement* once that happened."""
    original = module.read_only
    ran: list[str] = []

    def before(query: str) -> None:
        if query == statement and not ran:
            ran.append(query)
            change()

    @contextmanager
    def watched(connection: Any, **options: Any) -> Iterator[Any]:
        with original(connection, **options) as cursor:
            yield WatchedCursor(cursor, before)

    monkeypatch.setattr(module, "read_only", watched)
    return ran


def _execute_each(conn: Any, statements: tuple[str, ...]) -> list[Exception]:
    """Run each statement in a transaction of its own; the errors, none of which stops the rest."""
    failures: list[Exception] = []
    for statement in statements:
        try:
            with conn.cursor() as cursor:
                cursor.execute(statement)
            conn.commit()
        except Exception as error:
            conn.rollback()
            failures.append(error)
    return failures


@contextmanager
def throwaway_roles(conn: Any, *kinds: tuple[str, str]) -> Iterator[tuple[str, ...]]:
    """Create one cluster-wide role per `(kind, attributes)`, named `caverns_test_<kind>_<suffix>`, and drop them after.

    Roles are cluster-wide, so a leaked one outlives the test database: only the roles actually created are
    dropped, each drop (and the schema drops before them) independent, so one failing step neither stops the rest
    nor masks the error the test body raised. A failed cleanup with no body error raises its first error.
    """
    suffix = secrets.token_hex(4)
    created: list[str] = []
    try:
        for kind, attributes in kinds:
            role = f"caverns_test_{kind}_{suffix}"
            create = f"CREATE ROLE {role} {attributes}"
            with conn.cursor() as cursor:
                cursor.execute(create)
            conn.commit()
            created.append(role)
        yield tuple(created)
    finally:
        conn.rollback()
        failures = _execute_each(conn, ("RESET ROLE", *LEDGER_TEST_DROPS))
        for role in created:
            failures += _execute_each(conn, (f"DROP OWNED BY {role}", f"DROP ROLE IF EXISTS {role}"))
    if failures:
        raise failures[0]


# --- the connection strings of chromie's secrecy tests (test_chromie) ------------------------

# (connection string, the fragments of it that must not be printed). psycopg itself cannot read these.
UNREADABLE_DSNS = [
    ("postgresql://u:s3%zzcret@h/db", ("s3%zz", "zzcret")),
    ("postgresql://u:s3cret@[::1/db", ("s3cret",)),
    ("host=h password=a s3cret", ("s3cret",)),
    ("postgresql://u:kv8@[s3cret]@h", ("kv8", "s3cret")),
    ("postgresql://u:kv8\udcff@127.0.0.1:1/db", ("kv8", "udcff")),  # a byte that is not UTF-8
]
# These parse, so the driver goes on to resolve a host or a service; `refusing_connect` stands in for it.
MISREAD_DSNS = [
    ("postgresql://u:kv8@s3cret@h/db", ("kv8", "s3cret")),
    ("postgres://u:kv8/s3cret@h/db", ("kv8", "s3cret")),
    ("postgresql://u:4711/s3cret@h/db", ("4711", "s3cret")),
    ("postgresql://u:s3cret/db", ("s3cret",)),
    ("host=127.0.0.1 port=s3cret", ("s3cret",)),
    ("host=127.0.0.1,127.0.0.1 port=5432,s3cret", ("s3cret",)),
    ("host=127.0.0.1;port=1;user=u;password=s3cret;dbname=x", ("s3cret",)),
    ("host=127.0.0.1&password=s3cret", ("s3cret",)),
    ("postgresql://u@127.0.0.1:1/db&password=s3cret", ("s3cret",)),
    ("host=127.0.0.1 port=1 user=u/s3cret", ("s3cret",)),
    ("host=127.0.0.1 port=1 user=u,s3cret", ("s3cret",)),
    ("host=127.0.0.1 port=1 user=u|s3cret", ("s3cret",)),
    ("host=127.0.0.1 port=1 user='u s3cret'", ("s3cret",)),
    ("host=u:s3cret@127.0.0.1 port=1", ("s3cret",)),
    ("host=postgresql://u:s3cret@127.0.0.1:1/db", ("s3cret",)),
    ("dbname=postgresql://u:s3cret@h/db", ("s3cret",)),
    ("postgresql://u:p@s3cret%40h/db", ("s3cret",)),
    ("postgresql://u%3As3cret@h/db", ("s3cret",)),
    ("postgresql://u:4711/s3cret@h?dbname=mydb", ("s3cret",)),  # only the URI's `@` shows the misreading
    ("postgresql://127.0.0.1:90210991/db", ("90210991",)),
    ("host=127.0.0.1 port=65536", ("65536",)),
    (f"host=127.0.0.1 port={'7' * 5000}", ("7777",)),
    ("host=127.0.0.1 port=\u0664\u0662", ("\u0664\u0662",)),
]
MALFORMED_DSNS = UNREADABLE_DSNS + MISREAD_DSNS
# Well-formed strings nothing listens at: the failure keeps the driver's own message.
REFUSED_DSNS = [
    "host=127.0.0.1 port=1 dbname=x connect_timeout=2",
    "postgresql://u:s3%40cret@127.0.0.1:1/x?connect_timeout=2",
    "host=127.0.0.1,127.0.0.1 port=1, dbname=x connect_timeout=2",
    "host=127.0.0.1 port=1 dbname=x connect_timeout=2 options='-c search_path=x'",
    "host=127.0.0.1 port=65535 dbname=x connect_timeout=2",
    "host=127.0.0.1 port=1 user=me@example.com dbname=x connect_timeout=2",
    "postgresql://me%40example.com:fake@127.0.0.1:1/x?connect_timeout=2",
]


def refusing_connect(monkeypatch: pytest.MonkeyPatch, refused: str) -> None:
    """Make `psycopg.connect` fail for *refused* with a message that quotes it, without a name lookup."""
    connect = psycopg.connect

    def fake(dsn: str, *args: Any, **kwargs: Any) -> Any:
        if dsn == refused:
            raise psycopg.OperationalError(f"failed to resolve something in {dsn}")
        return connect(dsn, *args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", fake)


# --- the Timewalking fixtures shared by test_timewalking and test_chromie ---------------------

TOKEN = "fixture"  # pg_dump writes a random token here
# What `pg_dump --schema-only --no-owner --no-privileges --format=plain` writes (PostgreSQL 18), in short: it sets
# session settings (also `search_path`, to empty) that a restore must not leave behind.
DUMP = f"""--
-- PostgreSQL database dump
--

\\restrict {TOKEN}

SET statement_timeout = 0;
SET check_function_bodies = false;
SET client_encoding = 'UTF8';
SELECT pg_catalog.set_config('search_path', '', false);

CREATE SCHEMA nozdormu_test;

CREATE TABLE nozdormu_test.users (
    id integer NOT NULL,
    name text
);

ALTER TABLE ONLY nozdormu_test.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);

\\unrestrict {TOKEN}
"""
# The database the dump describes, as the baseline finds it.
SOURCE_SQL = "CREATE SCHEMA nozdormu_test; CREATE TABLE nozdormu_test.users (id integer PRIMARY KEY, name text)"
NO_TRANSACTION = "-- caverns:no-transaction"
BASE = Changeset("app", [Step("users", "SELECT 1 /* the baseline's step; never run */")])
LATER = Changeset(
    "app_later",
    [
        Step("email", "ALTER TABLE nozdormu_test.users ADD COLUMN email text"),
        Step("orders", "CREATE TABLE nozdormu_test.orders (id integer PRIMARY KEY, total integer)"),
        Step(
            "orders_idx", f"{NO_TRANSACTION}\nCREATE INDEX CONCURRENTLY orders_by_total ON nozdormu_test.orders (total)"
        ),
    ],
)
INSERT_ROW_SQL = (
    "INSERT INTO caverns.ledger (changeset, label, checksum, outcome, fingerprint, caverns_version)"
    " VALUES (%s, %s, %s, %s, %s, 'test') RETURNING version"
)


def query(conn: Any, sql: str, params: tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
    """Rows of a read, with the transaction it opened ended: Caverns wants a connection with no open work."""
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        rows = [tuple(row) for row in cursor.fetchall()]
    conn.commit()
    return rows


def execute(conn: Any, sql: str, params: tuple[Any, ...] | None = None) -> None:
    """Run a statement and commit."""
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
    conn.commit()


def write_dump(directory: Path, text: str = DUMP) -> Path:
    """A plain-format dump file in *directory*; its path."""
    path = directory / "baseline.sql"
    path.write_text(text, encoding="utf-8")
    return path


def record_row(conn: Any, step: Step, changeset: str = "app_later", outcome: str = "applied") -> int:
    """Write a ledger row by hand, without running or archiving its step: what a row from before the archive is.

    A `baseline` row gets a fingerprint hash (the ledger requires one) but no row in `caverns.fingerprint`.
    """
    fingerprint = "0" * 64 if outcome == "baseline" else None
    ((version,),) = query(conn, INSERT_ROW_SQL, (changeset, step.label, step.checksum, outcome, fingerprint))
    return int(version)


def timeline(conn: Any, directory: Path) -> tuple[int, list[int]]:
    """Install, baseline an existing schema with its dump and apply `LATER`: the baseline's version, the steps'."""
    install(conn)
    execute(conn, SOURCE_SQL)
    entry = baseline(conn, BASE, dump=write_dump(directory))
    apply(conn, LATER)
    return entry.version, [e.version for e in reversed(history(conn, changeset=LATER.name))]
