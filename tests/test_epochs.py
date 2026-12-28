"""Epochs against PostgreSQL 18, on both supported drivers: the epoch tables and the registry of tracked tables.

Also the writable check every write makes (a read-only session is tested for real; the standby branch of
`check_writable` shares its code path and cannot be reached without a replica, so it is not tested here) and the
session lock's failed release.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import psycopg
import psycopg2
import pytest

from caverns_of_time import __version__, _connection, epochs, nozdormu
from caverns_of_time.epochs import (
    Column,
    ColumnChange,
    Epoch,
    EpochDiff,
    EpochTable,
    RowChange,
    TableAt,
    TableDiff,
    TrackedTable,
    as_of,
    catalog,
    delete,
    diff,
    register,
    snapshot,
    tracked,
    unregister,
)
from caverns_of_time.errors import CavernsError, ChangesetError, EpochNotFound, EpochRefused, LedgerNotInstalled
from caverns_of_time.nozdormu import Changeset, install, preflight
from tests.conftest import (
    RUNNER_GRANTS,
    WAIT_SECONDS,
    WatchedCursor,
    change_before,
    throwaway_roles,
    wait_for_a_refused_try,
    watch_refused_lock_tries,
)

DRIVER_ERRORS = (psycopg.Error, psycopg2.Error)
SCHEMA = "nozdormu_test"
EPOCH_TABLES = ["epoch", "epoch_deletion", "epoch_row", "epoch_source", "epoch_table"]
LEDGER_ROWS = "SELECT version, label, outcome FROM caverns.ledger WHERE changeset = 'caverns' ORDER BY version"
OWN_ROWS = [
    (1, "ledger", "applied"),
    (2, "fingerprint", "applied"),
    (3, "epochs", "applied"),
    (4, "privileges", "applied"),
    (5, "fingerprint_server", "applied"),
    (6, "acknowledgement", "applied"),
    (7, "drift", "applied"),
    (8, "archive", "applied"),
    (9, "schema_dump", "applied"),
]
APP = Changeset("app", [nozdormu.Step("one", "SELECT 1")])


def _query(conn: Any, sql: str, params: tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
    """Rows of a read, with the transaction it opened ended: Caverns wants a connection with no open work."""
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        rows = [tuple(row) for row in cursor.fetchall()]
    conn.commit()
    return rows


def _execute(conn: Any, *statements: str) -> None:
    with conn.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
    conn.commit()


def _refused(conn: Any, sql: str, message: str) -> None:
    """The statement fails with *message* and its transaction is rolled back."""
    with pytest.raises(DRIVER_ERRORS, match=message), conn.cursor() as cursor:
        cursor.execute(sql)
    conn.rollback()


def _assert_idle(conn: Any) -> None:
    """The connection has no open transaction: both drivers refuse to switch autocommit inside one."""
    conn.autocommit = True
    conn.autocommit = False


def _installed_with_tables(conn: Any, *statements: str) -> None:
    """Caverns installed and the test schema holding the tables the statements create."""
    install(conn)
    _execute(conn, f"CREATE SCHEMA {SCHEMA}", *statements)


def _tables_exist(conn: Any) -> list[str]:
    rows = _query(
        conn,
        "SELECT c.relname::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'caverns' AND c.relname LIKE 'epoch%' AND c.relkind = 'r' ORDER BY c.relname",
    )
    return [row[0] for row in rows]


# --- the own step `epochs` ------------------------------------------------------------------


def test_install_creates_the_five_epoch_tables_and_records_the_step(ledger_conn: Any) -> None:
    entries = install(ledger_conn)
    assert [(e.version, e.label, e.outcome) for e in entries] == OWN_ROWS
    assert entries[2].checksum == nozdormu._OWN_CHANGESET.steps[2].checksum
    assert _tables_exist(ledger_conn) == EPOCH_TABLES
    assert _query(ledger_conn, _connection.EPOCHS_EXISTS_SQL) == [(True,)]
    assert _query(ledger_conn, LEDGER_ROWS) == OWN_ROWS
    for table in EPOCH_TABLES:  # installing records no epoch and registers no table
        assert _query(ledger_conn, f"SELECT count(*) FROM caverns.{table}") == [(0,)]


def test_installing_twice_writes_nothing(ledger_conn: Any) -> None:
    install(ledger_conn)
    assert install(ledger_conn) == []
    assert _query(ledger_conn, LEDGER_ROWS) == OWN_ROWS


def test_a_database_installed_before_epochs_gets_the_step_with_install(
    ledger_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:  # the previous release's own changeset: `ledger` and `fingerprint`
        patch.setattr(nozdormu, "_OWN_CHANGESET", Changeset("caverns", nozdormu._OWN_CHANGESET.steps[:2]))
        install(ledger_conn)
    assert _query(ledger_conn, LEDGER_ROWS) == OWN_ROWS[:2]
    assert _tables_exist(ledger_conn) == []
    with pytest.raises(LedgerNotInstalled, match="call install"):
        preflight(ledger_conn, APP)
    with pytest.raises(LedgerNotInstalled, match="call install"):
        register(ledger_conn, "public", "anything")
    _assert_idle(ledger_conn)
    assert [e.label for e in nozdormu.history(ledger_conn)] == ["fingerprint", "ledger"]  # the old rows still read
    entries = install(ledger_conn)
    assert [(e.version, e.label, e.outcome) for e in entries] == [
        (3, "epochs", "applied"),
        (4, "privileges", "applied"),
        (5, "fingerprint_server", "applied"),
        (6, "acknowledgement", "applied"),
        (7, "drift", "applied"),
        (8, "archive", "applied"),
        (9, "schema_dump", "applied"),
    ]
    assert _query(ledger_conn, LEDGER_ROWS) == OWN_ROWS
    assert _tables_exist(ledger_conn) == EPOCH_TABLES
    assert len(preflight(ledger_conn, APP)) == len(APP.steps)


# --- the epoch tables' own rules ------------------------------------------------------------

INSERT_EPOCH = "INSERT INTO caverns.epoch (name, ledger_version, caverns_version) VALUES ('e1', 1, 'test')"
EPOCH_ID = "(SELECT epoch FROM caverns.epoch WHERE name = 'e1')"
INSERT_SOURCE = (
    "INSERT INTO caverns.epoch_source (epoch, schema_name, table_name, key, columns, row_count)"
    f" VALUES ({EPOCH_ID}, 's', 't', '{{id}}', '[]', 1)"
)
INSERT_ROW = (
    "INSERT INTO caverns.epoch_row (epoch, schema_name, table_name, key, row)"
    f" VALUES ({EPOCH_ID}, 's', 't', '[1]', '{{\"id\": 1}}')"
)
INSERT_TOMBSTONE = f"INSERT INTO caverns.epoch_deletion (epoch, caverns_version) VALUES ({EPOCH_ID}, 'test')"


def _with_epoch(conn: Any, *statements: str) -> None:
    """Caverns installed with one epoch, one source and one row of it, then *statements*."""
    install(conn)
    _execute(conn, INSERT_EPOCH, INSERT_SOURCE, INSERT_ROW, *statements)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE caverns.epoch SET name = 'other'",
        "DELETE FROM caverns.epoch",
        "TRUNCATE caverns.epoch CASCADE",  # without CASCADE the foreign keys refuse it first
        "UPDATE caverns.epoch_source SET row_count = 2",
        "DELETE FROM caverns.epoch_source",
        "TRUNCATE caverns.epoch_source CASCADE",
        "UPDATE caverns.epoch_deletion SET caverns_version = 'other'",
        "DELETE FROM caverns.epoch_deletion",
        "TRUNCATE caverns.epoch_deletion",
    ],
)
def test_the_catalog_source_and_deletion_tables_are_append_only(ledger_conn: Any, statement: str) -> None:
    _with_epoch(ledger_conn, INSERT_TOMBSTONE)
    _refused(ledger_conn, statement, "append-only")
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch") == [(1,)]
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_source") == [(1,)]
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_deletion") == [(1,)]


@pytest.mark.parametrize(
    "statement",
    ["UPDATE caverns.epoch_row SET row = '{}'", "DELETE FROM caverns.epoch_row"],
)
def test_the_rows_of_an_epoch_without_a_tombstone_are_kept(ledger_conn: Any, statement: str) -> None:
    _with_epoch(ledger_conn)
    _refused(ledger_conn, statement, "keeps an epoch's rows until the epoch is deleted")
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_row") == [(1,)]


def test_the_rows_of_an_epoch_cannot_be_updated_or_truncated_even_with_a_tombstone(ledger_conn: Any) -> None:
    _with_epoch(ledger_conn, INSERT_TOMBSTONE)
    _refused(ledger_conn, "UPDATE caverns.epoch_row SET row = '{}'", "keeps an epoch's rows")
    _refused(ledger_conn, "TRUNCATE caverns.epoch_row", "append-only")
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_row") == [(1,)]


def test_the_rows_of_an_epoch_can_be_deleted_once_it_has_a_tombstone(ledger_conn: Any) -> None:
    _with_epoch(ledger_conn, INSERT_TOMBSTONE)
    _execute(ledger_conn, "DELETE FROM caverns.epoch_row")
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_row") == [(0,)]
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_source") == [(1,)]  # the catalog stays


def test_a_tombstone_frees_only_its_own_epoch(ledger_conn: Any) -> None:
    _with_epoch(ledger_conn, INSERT_TOMBSTONE)
    _execute(
        ledger_conn,
        "INSERT INTO caverns.epoch (name, ledger_version, caverns_version) VALUES ('e2', 1, 'test')",
        "INSERT INTO caverns.epoch_source (epoch, schema_name, table_name, key, columns, row_count)"
        " SELECT epoch, 's', 't', '{id}', '[]', 1 FROM caverns.epoch WHERE name = 'e2'",
        "INSERT INTO caverns.epoch_row (epoch, schema_name, table_name, key, row)"
        " SELECT epoch, 's', 't', '[1]', '{}' FROM caverns.epoch WHERE name = 'e2'",
    )
    _refused(
        ledger_conn,
        "DELETE FROM caverns.epoch_row WHERE epoch = (SELECT epoch FROM caverns.epoch WHERE name = 'e2')",
        "keeps an epoch's rows",
    )


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO caverns.epoch (name, ledger_version, caverns_version) VALUES ('x', 999, 'test')",
        "INSERT INTO caverns.epoch_table (schema_name, table_name, key) VALUES ('s', 't', '{}')",
        "INSERT INTO caverns.epoch_source (epoch, schema_name, table_name, key, columns, row_count)"
        f" VALUES ({EPOCH_ID}, 's', 'u', '{{}}', '[]', 0)",
        "INSERT INTO caverns.epoch_source (epoch, schema_name, table_name, key, columns, row_count)"
        f" VALUES ({EPOCH_ID}, 's', 'u', '{{id}}', '[]', -1)",
    ],
)
def test_the_epoch_tables_refuse_an_inconsistent_row(ledger_conn: Any, statement: str) -> None:
    _with_epoch(ledger_conn)
    _refused(ledger_conn, statement, "violates (check|foreign key) constraint")


def test_the_rows_of_an_epoch_need_their_source_by_the_end_of_the_transaction(ledger_conn: Any) -> None:
    _with_epoch(ledger_conn)
    orphan = (
        "INSERT INTO caverns.epoch_row (epoch, schema_name, table_name, key, row)"
        f" VALUES ({EPOCH_ID}, 's', 'other', '[1]', '{{}}')"
    )
    with pytest.raises(DRIVER_ERRORS, match="foreign key"), ledger_conn.cursor() as cursor:
        cursor.execute(orphan)  # accepted for now: the foreign key is deferred ...
        ledger_conn.commit()  # ... and refused here
    ledger_conn.rollback()
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_row") == [(1,)]


def test_the_registry_has_no_trigger_and_is_mutable(ledger_conn: Any) -> None:
    install(ledger_conn)
    triggers = _query(
        ledger_conn,
        "SELECT c.relname::text, count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'caverns' AND NOT t.tgisinternal"
        " AND c.relname LIKE 'epoch%' GROUP BY c.relname ORDER BY c.relname",
    )
    assert triggers == [("epoch", 2), ("epoch_deletion", 2), ("epoch_row", 2), ("epoch_source", 2)]
    _execute(ledger_conn, "INSERT INTO caverns.epoch_table (schema_name, table_name, key) VALUES ('s', 't', '{id}')")
    _execute(ledger_conn, "UPDATE caverns.epoch_table SET key = '{a,b}'")
    _execute(ledger_conn, "DELETE FROM caverns.epoch_table")


# --- the registry: register -----------------------------------------------------------------

ONE = f"CREATE TABLE {SCHEMA}.one (id int PRIMARY KEY, name text)"


def test_register_takes_the_primary_key_by_default(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    row = register(ledger_conn, SCHEMA, "one")
    assert (row.schema, row.table, row.key) == (SCHEMA, "one", ("id",))
    assert isinstance(row, TrackedTable) and row.registered_at is not None and row.registered_by
    assert tracked(ledger_conn) == [row]
    assert _query(ledger_conn, "SELECT schema_name, table_name, key FROM caverns.epoch_table") == [
        (SCHEMA, "one", ["id"])
    ]
    _assert_idle(ledger_conn)


def test_register_takes_a_composite_primary_key_in_index_order(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, f"CREATE TABLE {SCHEMA}.pair (a int, b int, c int, PRIMARY KEY (c, a))")
    assert register(ledger_conn, SCHEMA, "pair").key == ("c", "a")


def test_register_takes_a_partitioned_table(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn, f"CREATE TABLE {SCHEMA}.parts (id int PRIMARY KEY, n int) PARTITION BY RANGE (id)"
    )
    assert register(ledger_conn, SCHEMA, "parts").key == ("id",)


def test_register_takes_only_the_key_columns_of_a_primary_key_with_include(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, f"CREATE TABLE {SCHEMA}.inc (a int, b int, PRIMARY KEY (a) INCLUDE (b))")
    assert register(ledger_conn, SCHEMA, "inc").key == ("a",)


def test_register_keeps_the_order_of_an_explicit_key(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, f"CREATE TABLE {SCHEMA}.pair (a int, b int, c int)")
    row = register(ledger_conn, SCHEMA, "pair", key=("c", "a", "b"))
    assert row.key == ("c", "a", "b")
    assert tracked(ledger_conn)[0].key == ("c", "a", "b")


def test_an_explicit_key_may_differ_from_the_primary_key(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    assert register(ledger_conn, SCHEMA, "one", key=["name"]).key == ("name",)


def test_register_with_the_same_key_again_writes_nothing(ledger_conn: Any, caplog: pytest.LogCaptureFixture) -> None:
    _installed_with_tables(ledger_conn, ONE)
    first = register(ledger_conn, SCHEMA, "one")
    with caplog.at_level(logging.INFO, logger=epochs.__name__):
        again = register(ledger_conn, SCHEMA, "one", key=["id"])
    assert again == first  # the stored row, registered_at unchanged
    assert caplog.records == []
    assert tracked(ledger_conn) == [first]


def test_register_with_another_key_replaces_it_and_warns(ledger_conn: Any, caplog: pytest.LogCaptureFixture) -> None:
    _installed_with_tables(ledger_conn, ONE)
    first = register(ledger_conn, SCHEMA, "one")
    with caplog.at_level(logging.WARNING, logger=epochs.__name__):
        second = register(ledger_conn, SCHEMA, "one", key=["id", "name"])
    assert second.key == ("id", "name")
    assert second.registered_at >= first.registered_at
    assert [r.getMessage() for r in caplog.records] == [f"the key of {SCHEMA}.one changes from (id) to (id, name)"]
    assert tracked(ledger_conn) == [second]


def test_register_refuses_a_table_without_a_primary_key_and_no_key(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, f"CREATE TABLE {SCHEMA}.bare (id int)")
    with pytest.raises(EpochRefused, match=rf"{SCHEMA}\.bare has no primary key: pass key="):
        register(ledger_conn, SCHEMA, "bare")
    _assert_idle(ledger_conn)
    assert register(ledger_conn, SCHEMA, "bare", key=["id"]).key == ("id",)


def test_register_refuses_a_missing_table_and_a_view(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, f"CREATE VIEW {SCHEMA}.v AS SELECT id FROM {SCHEMA}.one")
    for table in ("missing", "v"):
        with pytest.raises(EpochRefused, match=rf"{SCHEMA}\.{table} does not exist or is not a table"):
            register(ledger_conn, SCHEMA, table, key=["id"])
        _assert_idle(ledger_conn)
    with pytest.raises(EpochRefused, match=r"nowhere\.one does not exist"):
        register(ledger_conn, "nowhere", "one")
    assert tracked(ledger_conn) == []


def test_register_refuses_a_key_column_that_is_not_a_live_column(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, f"ALTER TABLE {SCHEMA}.one ADD COLUMN gone int")
    _execute(ledger_conn, f"ALTER TABLE {SCHEMA}.one DROP COLUMN gone")
    for column in ("nope", "gone", "ID", "tableoid"):
        with pytest.raises(EpochRefused, match=rf"no column '{column}'"):
            register(ledger_conn, SCHEMA, "one", key=["id", column])
        _assert_idle(ledger_conn)
    assert tracked(ledger_conn) == []


def test_register_takes_the_exact_names_of_a_mixed_case_table_with_a_space(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, f'CREATE TABLE {SCHEMA}."Odd Table" ("Odd Id" int PRIMARY KEY, "x y" text)')
    row = register(ledger_conn, SCHEMA, "Odd Table")
    assert (row.table, row.key) == ("Odd Table", ("Odd Id",))
    assert register(ledger_conn, SCHEMA, "Odd Table", key=["x y", "Odd Id"]).key == ("x y", "Odd Id")
    with pytest.raises(EpochRefused, match="odd table does not exist"):  # names are not folded
        register(ledger_conn, SCHEMA, "odd table", key=["x"])
    with pytest.raises(EpochRefused, match="no column 'odd id'"):
        register(ledger_conn, SCHEMA, "Odd Table", key=["odd id"])


def test_a_hostile_name_is_a_name_not_sql(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    with pytest.raises(EpochRefused, match="does not exist"):
        register(ledger_conn, SCHEMA, "one'; DROP SCHEMA caverns CASCADE; --")
    with pytest.raises(EpochRefused, match="no column"):
        register(ledger_conn, SCHEMA, "one", key=['id"; DROP SCHEMA caverns CASCADE; --'])
    assert _tables_exist(ledger_conn) == EPOCH_TABLES


# --- the registry: unregister and tracked ---------------------------------------------------


def test_unregister_removes_the_row(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, f"CREATE TABLE {SCHEMA}.two (id int PRIMARY KEY)")
    register(ledger_conn, SCHEMA, "one")
    kept = register(ledger_conn, SCHEMA, "two")
    assert unregister(ledger_conn, SCHEMA, "one") is None
    assert tracked(ledger_conn) == [kept]
    _assert_idle(ledger_conn)


def test_unregister_works_for_a_table_that_no_longer_exists(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    _execute(ledger_conn, f"DROP TABLE {SCHEMA}.one")
    unregister(ledger_conn, SCHEMA, "one")
    assert tracked(ledger_conn) == []


def test_unregister_refuses_a_table_that_is_not_registered(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    with pytest.raises(EpochRefused, match=rf"{SCHEMA}\.one is not registered"):
        unregister(ledger_conn, SCHEMA, "one")
    _assert_idle(ledger_conn)


def test_tracked_is_empty_before_anything_is_registered(ledger_conn: Any) -> None:
    install(ledger_conn)
    assert tracked(ledger_conn) == []
    _assert_idle(ledger_conn)


def test_tracked_is_ordered_by_schema_and_table(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.b (id int PRIMARY KEY)",
        f"CREATE TABLE {SCHEMA}.a (id int PRIMARY KEY)",
        f"CREATE TABLE {SCHEMA}.c (id int PRIMARY KEY)",
    )
    for table in ("c", "a", "b"):
        register(ledger_conn, SCHEMA, table)
    _execute(
        ledger_conn,
        "INSERT INTO caverns.epoch_table (schema_name, table_name, key) VALUES ('aaa', 'z', '{id}')",
        "INSERT INTO caverns.epoch_table (schema_name, table_name, key) VALUES ('zzz', 'a', '{id}')",
    )
    assert [(t.schema, t.table) for t in tracked(ledger_conn)] == [
        ("aaa", "z"),
        (SCHEMA, "a"),
        (SCHEMA, "b"),
        (SCHEMA, "c"),
        ("zzz", "a"),
    ]
    _assert_idle(ledger_conn)


def test_the_registry_survives_a_second_install(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    row = register(ledger_conn, SCHEMA, "one")
    assert install(ledger_conn) == []
    assert tracked(ledger_conn) == [row]


# --- refusals every function shares ---------------------------------------------------------

CALLS: dict[str, Callable[[Any], object]] = {
    "register": lambda conn: register(conn, SCHEMA, "one"),
    "unregister": lambda conn: unregister(conn, SCHEMA, "one"),
    "tracked": tracked,
    "snapshot": lambda conn: snapshot(conn, "e"),
    "catalog": catalog,
    "as_of": lambda conn: as_of(conn, "e", SCHEMA, "one"),
    "diff": lambda conn: diff(conn, "e", "f"),
    "delete": lambda conn: delete(conn, ["e"]),
    "delete_dry_run": lambda conn: delete(conn, ["e"], dry_run=True),
}


@pytest.mark.parametrize("name", sorted(CALLS))
def test_every_function_refuses_a_database_without_the_epoch_tables(ledger_conn: Any, name: str) -> None:
    with pytest.raises(LedgerNotInstalled, match="epoch tables are not installed.*call install"):
        CALLS[name](ledger_conn)
    _assert_idle(ledger_conn)


@pytest.mark.parametrize("name", sorted(CALLS))
def test_every_function_refuses_a_connection_with_autocommit_on(ledger_conn: Any, name: str) -> None:
    install(ledger_conn)
    ledger_conn.autocommit = True
    try:
        with pytest.raises(CavernsError, match="autocommit"):
            CALLS[name](ledger_conn)
    finally:
        ledger_conn.autocommit = False


@pytest.mark.parametrize("name", sorted(CALLS))
def test_every_function_refuses_a_connection_with_uncommitted_work(ledger_conn: Any, name: str) -> None:
    install(ledger_conn)
    with ledger_conn.cursor() as cursor:
        cursor.execute("CREATE TABLE public.epochs_caller_work (id int)")
    try:
        with pytest.raises(CavernsError, match="uncommitted work"):
            CALLS[name](ledger_conn)
    finally:
        ledger_conn.rollback()


@pytest.mark.parametrize(
    ("schema", "table"),
    [("", "t"), ("s", ""), (None, "t"), ("s", None), (3, "t"), ("s", b"t")],
)
@pytest.mark.parametrize("function", [register, unregister])
def test_a_schema_or_table_that_is_not_a_name_is_refused(
    ledger_conn: Any, function: Callable[..., object], schema: Any, table: Any
) -> None:
    with pytest.raises(ChangesetError, match="schema|table"):  # refused before the database is asked
        function(ledger_conn, schema, table)
    _assert_idle(ledger_conn)


@pytest.mark.parametrize(
    ("key", "message"),
    [
        ("id", "not the string 'id'"),
        ([], "key is empty"),
        ((), "key is empty"),
        (["id", "id"], "repeats the column 'id'"),
        (["id", None], "key column None is not a string"),
        ([1], "key column 1 is not a string"),
        (5, "not 5"),
    ],
)
def test_a_key_that_is_not_a_list_of_distinct_names_is_refused(ledger_conn: Any, key: Any, message: str) -> None:
    with pytest.raises(ChangesetError, match=message):  # refused before the database is asked
        register(ledger_conn, SCHEMA, "one", key=key)
    _assert_idle(ledger_conn)
    _installed_with_tables(ledger_conn, ONE)
    with pytest.raises(ChangesetError, match=message):
        register(ledger_conn, SCHEMA, "one", key=key)
    assert tracked(ledger_conn) == []


# --- snapshot -------------------------------------------------------------------------------

TWO = f"CREATE TABLE {SCHEMA}.two (a int, b text, c numeric(8, 2), PRIMARY KEY (b, a))"
STORED_ROWS = "SELECT key, row FROM caverns.epoch_row WHERE epoch = %s AND schema_name = %s AND table_name = %s"
ADVISORY_LOCKS = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"


def _by_row(rows: list[Any]) -> list[Any]:
    return sorted(rows, key=str)


def _stored(conn: Any, epoch: int, table: str, schema: str = SCHEMA) -> list[tuple[Any, Any]]:
    """The (key, row) pairs stored for the table in the epoch, in a fixed order."""
    return _by_row(_query(conn, STORED_ROWS, (epoch, schema, table)))


def _nothing_written(conn: Any) -> None:
    for table in ("epoch", "epoch_source", "epoch_row", "epoch_deletion"):
        assert _query(conn, f"SELECT count(*) FROM caverns.{table}") == [(0,)], table
    assert _query(conn, ADVISORY_LOCKS) == [(0,)]
    _assert_idle(conn)


def test_snapshot_copies_every_registered_table_under_one_epoch(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        ONE,
        TWO,
        f"CREATE TABLE {SCHEMA}.untracked (id int PRIMARY KEY)",
        f"INSERT INTO {SCHEMA}.one VALUES (1, 'x'), (2, NULL)",
        f"INSERT INTO {SCHEMA}.two VALUES (1, 'p', 1.50), (2, 'p', NULL), (1, 'q', 3)",
        f"INSERT INTO {SCHEMA}.untracked VALUES (9)",
    )
    register(ledger_conn, SCHEMA, "two")
    register(ledger_conn, SCHEMA, "one")
    top = max(e.version for e in nozdormu.history(ledger_conn))
    taken = snapshot(ledger_conn, "first")
    _assert_idle(ledger_conn)
    assert isinstance(taken, Epoch)
    assert (taken.name, taken.ledger_version, taken.caverns_version, taken.deleted_at) == (
        "first",
        top,
        __version__,
        None,
    )
    assert taken.taken_at is not None and taken.taken_by
    assert taken.tables == (
        EpochTable(SCHEMA, "one", ("id",), (Column("id", "integer"), Column("name", "text")), 2),
        EpochTable(
            SCHEMA,
            "two",
            ("b", "a"),
            (Column("a", "integer"), Column("b", "text"), Column("c", "numeric(8,2)")),
            3,
        ),
    )
    assert catalog(ledger_conn) == [taken]
    one = _by_row(_query(ledger_conn, f"SELECT to_jsonb(t) FROM {SCHEMA}.one t"))
    two = _by_row(_query(ledger_conn, f"SELECT to_jsonb(t) FROM {SCHEMA}.two t"))
    assert [row for _, row in _stored(ledger_conn, taken.epoch, "one")] == [r[0] for r in one]
    assert [row for _, row in _stored(ledger_conn, taken.epoch, "two")] == [r[0] for r in two]
    assert [key for key, _ in _stored(ledger_conn, taken.epoch, "one")] == [{"id": 1}, {"id": 2}]
    assert [key for key, _ in _stored(ledger_conn, taken.epoch, "two")] == [
        {"a": 1, "b": "p"},
        {"a": 1, "b": "q"},
        {"a": 2, "b": "p"},
    ]
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_row WHERE table_name = 'untracked'") == [(0,)]
    sources = _query(ledger_conn, "SELECT table_name, key, row_count FROM caverns.epoch_source ORDER BY table_name")
    assert sources == [("one", ["id"], 2), ("two", ["b", "a"], 3)]
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]


def test_snapshot_logs_what_it_took(ledger_conn: Any, caplog: pytest.LogCaptureFixture) -> None:
    _installed_with_tables(ledger_conn, ONE, f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')")
    register(ledger_conn, SCHEMA, "one")
    top = max(e.version for e in nozdormu.history(ledger_conn))
    with caplog.at_level(logging.INFO, logger=epochs.__name__):
        snapshot(ledger_conn, "logged")
    estimate, took = [r.getMessage() for r in caplog.records]
    assert re.fullmatch(r"snapshot logged: about [1-9]\d* bytes in 1 tables", estimate)
    assert took == f"took epoch logged at ledger version {top}: 1 rows in 1 tables"


def test_snapshot_of_an_empty_table_records_it_with_no_rows(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    taken = snapshot(ledger_conn, "empty")
    assert [(t.table, t.row_count) for t in taken.tables] == [("one", 0)]
    assert _stored(ledger_conn, taken.epoch, "one") == []


def test_a_second_snapshot_is_a_second_epoch_of_the_changed_table(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')")
    register(ledger_conn, SCHEMA, "one")
    first = snapshot(ledger_conn, "first")
    _execute(ledger_conn, f"UPDATE {SCHEMA}.one SET name = 'y'", f"INSERT INTO {SCHEMA}.one VALUES (2, 'z')")
    second = snapshot(ledger_conn, "second")
    assert second.epoch > first.epoch
    assert [t.row_count for t in first.tables] == [1] and [t.row_count for t in second.tables] == [2]
    assert [row["name"] for _, row in _stored(ledger_conn, first.epoch, "one")] == ["x"]
    assert [row["name"] for _, row in _stored(ledger_conn, second.epoch, "one")] == ["y", "z"]


def test_snapshot_prints_a_user_type_qualified_whatever_the_search_path(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TYPE {SCHEMA}.mood AS ENUM ('ok', 'sad')",
        f"CREATE TABLE {SCHEMA}.felt (id int PRIMARY KEY, mood {SCHEMA}.mood, moods {SCHEMA}.mood[])",
        f"INSERT INTO {SCHEMA}.felt VALUES (1, 'sad', '{{ok,sad}}')",
        f"SET search_path TO {SCHEMA}, public",
    )
    register(ledger_conn, SCHEMA, "felt")
    taken = snapshot(ledger_conn, "mood")
    assert [(c.name, c.type) for c in taken.tables[0].columns] == [
        ("id", "integer"),
        ("mood", f"{SCHEMA}.mood"),
        ("moods", f"{SCHEMA}.mood[]"),
    ]
    assert _stored(ledger_conn, taken.epoch, "felt")[0][1] == {"id": 1, "mood": "sad", "moods": ["ok", "sad"]}


def test_snapshot_takes_hostile_names_as_names(ledger_conn: Any) -> None:
    table = 'x"; DROP TABLE nozdormu_test.y; --'
    quoted = '"My Schema"."x""; DROP TABLE nozdormu_test.y; --"'
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.y (id int)",
        'CREATE SCHEMA "My Schema"',
        f'CREATE TABLE {quoted} ("50%" int PRIMARY KEY, "a b" text)',
        f"INSERT INTO {quoted} VALUES (1, 'it''s'), (2, 'back\\slash')",
    )
    try:
        register(ledger_conn, "My Schema", table)
        taken = snapshot(ledger_conn, "hostile; DROP SCHEMA caverns CASCADE")
        assert [(t.schema, t.table, t.key, t.row_count) for t in taken.tables] == [("My Schema", table, ("50%",), 2)]
        assert [c.name for c in taken.tables[0].columns] == ["50%", "a b"]
        stored = _stored(ledger_conn, taken.epoch, table, "My Schema")
        assert stored == [({"50%": 1}, {"50%": 1, "a b": "it's"}), ({"50%": 2}, {"50%": 2, "a b": "back\\slash"})]
        assert _tables_exist(ledger_conn) == EPOCH_TABLES
        assert _query(ledger_conn, f"SELECT count(*) FROM {SCHEMA}.y") == [(0,)]
    finally:
        ledger_conn.rollback()
        _execute(ledger_conn, 'DROP SCHEMA IF EXISTS "My Schema" CASCADE')


def test_snapshot_copies_the_whole_row_of_a_table_with_a_column_named_t(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.tee (id int PRIMARY KEY, t text)",
        f"INSERT INTO {SCHEMA}.tee VALUES (1, 'x')",
    )
    register(ledger_conn, SCHEMA, "tee")
    taken = snapshot(ledger_conn, "tee")
    assert _stored(ledger_conn, taken.epoch, "tee") == [({"id": 1}, {"id": 1, "t": "x"})]


def test_snapshot_refuses_without_a_registered_table(ledger_conn: Any) -> None:
    install(ledger_conn)
    with pytest.raises(EpochRefused, match=r"no table is registered: call register\(\) first"):
        snapshot(ledger_conn, "none")
    _nothing_written(ledger_conn)


def test_snapshot_refuses_a_name_that_is_taken(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    taken = snapshot(ledger_conn, "once")
    with pytest.raises(EpochRefused, match=rf"the epoch name 'once' is taken \(epoch {taken.epoch}\)"):
        snapshot(ledger_conn, "once")
    _assert_idle(ledger_conn)
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch") == [(1,)]
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    _execute(ledger_conn, INSERT_TOMBSTONE.replace(EPOCH_ID, str(taken.epoch)))  # a deleted epoch keeps its name
    with pytest.raises(EpochRefused, match="is taken"):
        snapshot(ledger_conn, "once")


@pytest.mark.parametrize("name", ["", " lead", "trail ", "two\nlines", None, 3])
def test_snapshot_refuses_a_bad_name(ledger_conn: Any, name: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    with pytest.raises(ChangesetError, match="epoch name"):
        snapshot(ledger_conn, name)
    _nothing_written(ledger_conn)


def test_snapshot_refuses_before_install_and_releases_the_lock(ledger_conn: Any) -> None:
    with pytest.raises(LedgerNotInstalled, match="call install"):
        snapshot(ledger_conn, "early")
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]


def test_snapshot_refuses_a_registered_table_that_is_gone(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, f"CREATE TABLE {SCHEMA}.zz (id int PRIMARY KEY)")
    register(ledger_conn, SCHEMA, "one")
    register(ledger_conn, SCHEMA, "zz")
    _execute(ledger_conn, f"DROP TABLE {SCHEMA}.zz")
    with pytest.raises(EpochRefused, match=rf"{SCHEMA}\.zz is registered but does not exist"):
        snapshot(ledger_conn, "gone")  # nothing of `one`, which came first, is kept either
    _nothing_written(ledger_conn)


def test_snapshot_refuses_a_key_column_that_is_gone(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one", key=["name"])
    _execute(ledger_conn, f"ALTER TABLE {SCHEMA}.one DROP COLUMN name")
    with pytest.raises(EpochRefused, match=rf"{SCHEMA}\.one has no column 'name' for the key"):
        snapshot(ledger_conn, "nokey")
    _nothing_written(ledger_conn)


def test_snapshot_refuses_a_key_with_duplicates_and_keeps_nothing(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        ONE,
        f"CREATE TABLE {SCHEMA}.dup (a int, b int)",
        f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')",
        f"INSERT INTO {SCHEMA}.dup VALUES (1, 1), (1, 2), (2, 3)",
    )
    register(ledger_conn, SCHEMA, "dup", key=["a"])
    register(ledger_conn, SCHEMA, "one")
    with pytest.raises(EpochRefused, match=rf"the key \(a\) of {SCHEMA}\.dup is not unique"):
        snapshot(ledger_conn, "dup")  # `dup` sorts before `one`: the rows copied before the refusal go too
    _nothing_written(ledger_conn)
    _execute(ledger_conn, f"UPDATE {SCHEMA}.dup SET a = b")
    assert [t.row_count for t in snapshot(ledger_conn, "dup").tables] == [3, 1]


def test_snapshot_refuses_a_key_with_nulls(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.nul (a int, b int)",
        f"INSERT INTO {SCHEMA}.nul VALUES (1, 1), (NULL, 2)",
    )
    register(ledger_conn, SCHEMA, "nul", key=["b", "a"])
    with pytest.raises(EpochRefused, match=rf"the key \(b, a\) of {SCHEMA}\.nul has nulls"):
        snapshot(ledger_conn, "nul")
    _nothing_written(ledger_conn)


def test_snapshot_accepts_an_array_key_holding_a_null_element(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.arr (k int[], v int)",
        f"INSERT INTO {SCHEMA}.arr VALUES ('{{1,NULL}}', 1), ('{{2,3}}', 2)",
    )
    register(ledger_conn, SCHEMA, "arr", key=["k"])
    assert [t.row_count for t in snapshot(ledger_conn, "arr").tables] == [2]


def test_snapshot_reports_two_rows_with_a_null_key_as_nulls_not_duplicates(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.nul (a int, b int)",
        f"INSERT INTO {SCHEMA}.nul VALUES (NULL, 1), (NULL, 2)",
    )
    register(ledger_conn, SCHEMA, "nul", key=["a"])
    with pytest.raises(EpochRefused, match=rf"the key \(a\) of {SCHEMA}\.nul has nulls"):
        snapshot(ledger_conn, "nul")
    _nothing_written(ledger_conn)


def test_snapshot_copies_the_rows_of_a_partitioned_table(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.parts (id int PRIMARY KEY, n int) PARTITION BY RANGE (id)",
        f"CREATE TABLE {SCHEMA}.parts_low PARTITION OF {SCHEMA}.parts FOR VALUES FROM (0) TO (10)",
        f"CREATE TABLE {SCHEMA}.parts_high PARTITION OF {SCHEMA}.parts FOR VALUES FROM (10) TO (20)",
        f"INSERT INTO {SCHEMA}.parts VALUES (1, 10), (12, 20), (3, 30)",
    )
    register(ledger_conn, SCHEMA, "parts")
    taken = snapshot(ledger_conn, "parts")
    assert [t.row_count for t in taken.tables] == [3]
    rows = as_of(ledger_conn, "parts", SCHEMA, "parts").rows
    assert [(row["id"], row["n"]) for row in rows] == [(1, 10), (3, 30), (12, 20)]


# --- row-level security, size and key size --------------------------------------------------

RLS_TABLE = (
    f"CREATE TABLE {SCHEMA}.rls (id int PRIMARY KEY, name text)",
    f"INSERT INTO {SCHEMA}.rls VALUES (1, 'a'), (2, 'b'), (3, 'c')",
    f"ALTER TABLE {SCHEMA}.rls ENABLE ROW LEVEL SECURITY",
    f"CREATE POLICY only_one ON {SCHEMA}.rls USING (id = 1)",
)


@pytest.fixture
def rls_roles(ledger_conn: Any) -> Iterator[tuple[str, str, str]]:
    """Three roles, dropped after: a reader, the table's owner and one with BYPASSRLS."""
    with throwaway_roles(
        ledger_conn, ("rls_reader", "NOLOGIN"), ("rls_owner", "NOLOGIN"), ("rls_bypass", "NOLOGIN BYPASSRLS")
    ) as made:
        reader, owner, bypass = made
        yield reader, owner, bypass


def _rls_setup(conn: Any, roles: tuple[str, str, str], *extra: str) -> None:
    """Caverns installed, the `rls` table (owned by the owner, with a policy) registered, the roles granted."""
    owner = roles[1]
    _installed_with_tables(conn, *RLS_TABLE, f"ALTER TABLE {SCHEMA}.rls OWNER TO {owner}", *extra)
    register(conn, SCHEMA, "rls")
    for role in roles:
        _execute(
            conn,
            f"GRANT USAGE ON SCHEMA {SCHEMA} TO {role}",
            f"GRANT SELECT ON {SCHEMA}.rls TO {role}",
            *(grant.format(role=role) for grant in RUNNER_GRANTS),
        )


@contextmanager
def _as_role(conn: Any, role: str) -> Iterator[None]:
    _execute(conn, f"SET ROLE {role}")
    try:
        yield
    finally:
        conn.rollback()
        _execute(conn, "RESET ROLE")


def test_snapshot_refuses_a_table_with_row_level_security_the_role_does_not_bypass(
    ledger_conn: Any, rls_roles: tuple[str, str, str]
) -> None:
    _rls_setup(ledger_conn, rls_roles)
    reader = rls_roles[0]
    with _as_role(ledger_conn, reader), pytest.raises(EpochRefused) as refused:
        snapshot(ledger_conn, "rls")
    assert str(refused.value) == (
        f"table {SCHEMA}.rls has row-level security and role {reader} does not bypass it: "
        f"a snapshot would copy only the rows {reader} can see"
    )
    _nothing_written(ledger_conn)


def test_snapshot_accepts_the_owner_of_a_row_level_security_table_without_force(
    ledger_conn: Any, rls_roles: tuple[str, str, str]
) -> None:
    _rls_setup(ledger_conn, rls_roles)
    with _as_role(ledger_conn, rls_roles[1]):
        taken = snapshot(ledger_conn, "owner")
    assert [t.row_count for t in taken.tables] == [3]
    assert [key for key, _ in _stored(ledger_conn, taken.epoch, "rls")] == [{"id": 1}, {"id": 2}, {"id": 3}]


def test_snapshot_refuses_the_owner_of_a_row_level_security_table_with_force(
    ledger_conn: Any, rls_roles: tuple[str, str, str]
) -> None:
    _rls_setup(ledger_conn, rls_roles, f"ALTER TABLE {SCHEMA}.rls FORCE ROW LEVEL SECURITY")
    owner = rls_roles[1]
    with _as_role(ledger_conn, owner), pytest.raises(EpochRefused, match=f"has row-level security and role {owner} "):
        snapshot(ledger_conn, "forced")
    _nothing_written(ledger_conn)


def test_snapshot_accepts_a_role_with_bypassrls_and_a_superuser(
    ledger_conn: Any, rls_roles: tuple[str, str, str]
) -> None:
    _rls_setup(ledger_conn, rls_roles, f"ALTER TABLE {SCHEMA}.rls FORCE ROW LEVEL SECURITY")
    with _as_role(ledger_conn, rls_roles[2]):
        assert [t.row_count for t in snapshot(ledger_conn, "bypass").tables] == [3]
    assert [t.row_count for t in snapshot(ledger_conn, "super").tables] == [3]  # the test connection's superuser


def test_snapshot_leaves_row_security_as_the_session_had_it(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    snapshot(ledger_conn, "pinned")
    assert _query(ledger_conn, "SHOW row_security") == [("on",)]


def test_snapshot_refuses_above_max_bytes_and_writes_nothing(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, TWO, f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')")
    register(ledger_conn, SCHEMA, "one")
    register(ledger_conn, SCHEMA, "two")
    with pytest.raises(
        EpochRefused,
        match=r"snapshot 'small' would copy about [1-9]\d* bytes from 2 tables, above max_bytes 1: "
        r"pass a larger max_bytes, or None for no limit",
    ):
        snapshot(ledger_conn, "small", max_bytes=1)
    _nothing_written(ledger_conn)


def test_snapshot_accepts_any_size_with_no_max_bytes(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    assert snapshot(ledger_conn, "unbounded", max_bytes=None).name == "unbounded"


def test_snapshot_estimates_a_partitioned_table_by_its_partitions(
    ledger_conn: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.parts (id int PRIMARY KEY, n int) PARTITION BY RANGE (id)",
        f"CREATE TABLE {SCHEMA}.parts_low PARTITION OF {SCHEMA}.parts FOR VALUES FROM (0) TO (10)",
        f"INSERT INTO {SCHEMA}.parts VALUES (1, 10)",
    )
    register(ledger_conn, SCHEMA, "parts")
    expected = _query(ledger_conn, f"SELECT pg_table_size('{SCHEMA}.parts_low')")[0][0]
    with caplog.at_level(logging.INFO, logger=epochs.__name__):
        snapshot(ledger_conn, "parts")
    assert f"snapshot parts: about {expected} bytes in 1 tables" in [r.getMessage() for r in caplog.records]
    with pytest.raises(EpochRefused, match="above max_bytes"):
        snapshot(ledger_conn, "parts again", max_bytes=expected - 1)


def _sizes(conn: Any, *tables: str) -> int:
    """The summed `pg_table_size` of the tables of the test schema, a table named twice counted twice."""
    sizes = [_query(conn, f"SELECT pg_table_size('{SCHEMA}.{table}')")[0][0] for table in tables]
    return int(sum(sizes))


@pytest.mark.parametrize(
    ("statements", "registered", "counted"),
    [
        pytest.param(
            (
                f"CREATE TABLE {SCHEMA}.tree (id int, n int) PARTITION BY RANGE (id)",
                f"CREATE TABLE {SCHEMA}.low PARTITION OF {SCHEMA}.tree FOR VALUES FROM (0) TO (10)",
                f"CREATE TABLE {SCHEMA}.high PARTITION OF {SCHEMA}.tree FOR VALUES FROM (10) TO (30)"
                " PARTITION BY RANGE (id)",
                f"CREATE TABLE {SCHEMA}.leaf PARTITION OF {SCHEMA}.high FOR VALUES FROM (10) TO (30)",
                f"INSERT INTO {SCHEMA}.tree VALUES (1, 1), (11, 2)",
            ),
            ("tree",),
            ("low", "leaf"),
            id="partition tree",
        ),
        pytest.param(
            (
                f"CREATE TABLE {SCHEMA}.tree (id int, n int)",
                f"CREATE TABLE {SCHEMA}.low () INHERITS ({SCHEMA}.tree)",
                f"CREATE TABLE {SCHEMA}.high () INHERITS ({SCHEMA}.tree)",
                f"CREATE TABLE {SCHEMA}.leaf () INHERITS ({SCHEMA}.low, {SCHEMA}.high)",
                f"CREATE TABLE {SCHEMA}.deeper () INHERITS ({SCHEMA}.leaf)",
                *(
                    f"INSERT INTO {SCHEMA}.{table} VALUES ({id_}, 0)"
                    for id_, table in enumerate(("tree", "low", "high", "leaf", "deeper"))
                ),
            ),
            ("tree",),
            ("tree", "low", "high", "leaf", "deeper"),
            id="inheritance at depth, two paths to one child",
        ),
        pytest.param(
            (
                f"CREATE TABLE {SCHEMA}.tree (id int, n int)",
                f"CREATE TABLE {SCHEMA}.low () INHERITS ({SCHEMA}.tree)",
                f"INSERT INTO {SCHEMA}.tree VALUES (1, 0)",
                f"INSERT INTO {SCHEMA}.low VALUES (2, 0)",
            ),
            ("tree", "low"),
            ("tree", "low", "low"),
            id="child registered with its parent",
        ),
    ],
)
def test_snapshot_estimates_every_table_whose_rows_it_reads(
    ledger_conn: Any,
    caplog: pytest.LogCaptureFixture,
    statements: tuple[str, ...],
    registered: tuple[str, ...],
    counted: tuple[str, ...],
) -> None:
    _installed_with_tables(ledger_conn, *statements)
    for table in registered:
        register(ledger_conn, SCHEMA, table, key=["id"])
    expected = _sizes(ledger_conn, *counted)
    with caplog.at_level(logging.INFO, logger=epochs.__name__):
        snapshot(ledger_conn, "tree")
    message = f"snapshot tree: about {expected} bytes in {len(registered)} tables"
    assert message in [r.getMessage() for r in caplog.records]


def test_snapshot_refuses_above_max_bytes_because_of_an_inheritance_child(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.tree (id int PRIMARY KEY, filler text)",
        f"CREATE TABLE {SCHEMA}.low () INHERITS ({SCHEMA}.tree)",
        f"INSERT INTO {SCHEMA}.low SELECT i, repeat('x', 100) FROM generate_series(1, 500) i",
    )
    register(ledger_conn, SCHEMA, "tree")
    alone, child = _sizes(ledger_conn, "tree"), _sizes(ledger_conn, "low")
    assert child > alone
    with pytest.raises(EpochRefused, match="above max_bytes"):
        snapshot(ledger_conn, "small", max_bytes=alone + child // 2)
    _nothing_written(ledger_conn)


def test_snapshot_leaves_a_partition_pending_detach_out_of_the_estimate(
    ledger_conn: Any, second_conn: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.tree (id int PRIMARY KEY, filler text) PARTITION BY RANGE (id)",
        f"CREATE TABLE {SCHEMA}.kept PARTITION OF {SCHEMA}.tree FOR VALUES FROM (0) TO (10)",
        f"CREATE TABLE {SCHEMA}.leaving PARTITION OF {SCHEMA}.tree FOR VALUES FROM (10) TO (1000)",
        f"INSERT INTO {SCHEMA}.tree VALUES (1, 'x')",
        f"INSERT INTO {SCHEMA}.leaving SELECT i, repeat('x', 100) FROM generate_series(10, 999) i",
    )
    register(ledger_conn, SCHEMA, "tree")
    with second_conn.cursor() as cursor:  # its open transaction is what the detach waits for, and gives up on
        cursor.execute(f"SELECT count(*) FROM {SCHEMA}.tree")
    ledger_conn.autocommit = True
    try:
        with ledger_conn.cursor() as cursor:
            cursor.execute("SET lock_timeout = '100ms'")
            with pytest.raises(DRIVER_ERRORS, match="lock timeout"):
                cursor.execute(f"ALTER TABLE {SCHEMA}.tree DETACH PARTITION {SCHEMA}.leaving CONCURRENTLY")
            cursor.execute("RESET lock_timeout")
    finally:
        ledger_conn.autocommit = False
    second_conn.rollback()
    pending = f"SELECT inhdetachpending FROM pg_inherits WHERE inhrelid = '{SCHEMA}.leaving'::regclass"
    assert _query(ledger_conn, pending) == [(True,)]
    expected = _sizes(ledger_conn, "kept")
    assert _sizes(ledger_conn, "leaving") > expected
    with caplog.at_level(logging.INFO, logger=epochs.__name__):
        taken = snapshot(ledger_conn, "pending", max_bytes=expected + 1)
    assert f"snapshot pending: about {expected} bytes in 1 tables" in [r.getMessage() for r in caplog.records]
    assert _stored(ledger_conn, taken.epoch, "tree") == [({"id": 1}, {"id": 1, "filler": "x"})]


def test_snapshot_leaves_another_sessions_temporary_child_out_of_the_estimate(
    ledger_conn: Any, second_conn: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.tree (id int PRIMARY KEY, filler text)",
        f"INSERT INTO {SCHEMA}.tree VALUES (1, 'x')",
        f"CREATE TEMP TABLE own_kid () INHERITS ({SCHEMA}.tree)",
        "INSERT INTO own_kid VALUES (2, 'y')",
    )
    register(ledger_conn, SCHEMA, "tree")
    _execute(
        second_conn,
        f"CREATE TEMP TABLE other_kid () INHERITS ({SCHEMA}.tree)",
        "INSERT INTO other_kid SELECT i, repeat('x', 100) FROM generate_series(10, 999) i",
    )
    try:
        ((own,),) = _query(ledger_conn, "SELECT pg_table_size('own_kid')")
        ((other,),) = _query(second_conn, "SELECT pg_table_size('other_kid')")
        expected = _sizes(ledger_conn, "tree") + own
        assert other > expected
        with caplog.at_level(logging.INFO, logger=epochs.__name__):
            taken = snapshot(ledger_conn, "temp", max_bytes=expected + 1)
        assert f"snapshot temp: about {expected} bytes in 1 tables" in [r.getMessage() for r in caplog.records]
        assert _by_row(_stored(ledger_conn, taken.epoch, "tree")) == _by_row(
            [({"id": 1}, {"id": 1, "filler": "x"}), ({"id": 2}, {"id": 2, "filler": "y"})]
        )
    finally:
        _execute(second_conn, "DROP TABLE other_kid")  # before the schema is dropped under its session


# --- values jsonb cannot hold -----------------------------------------------------------------

NUL_ESCAPE = r"""'"\u0000"'"""
LONE_SURROGATE = r"""'{"a": "\ud800"}'"""
# A column name that would break a statement composed by hand, as SQL writes it and as it is.
HOSTILE_SQL = '"we""ird %s {0} \'x\'; --"'
HOSTILE = "we\"ird %s {0} 'x'; --"


def _unstorable(schema: str, table: str, column: str, code: str) -> str:
    return (
        f"column {column!r} of {schema}.{table} has a value that cannot be read as jsonb (SQLSTATE {code}): "
        "correct the value, or unregister the table"
    )


@pytest.mark.parametrize(
    ("type_", "good", "bad", "code"),
    [
        pytest.param("json", "'1'", NUL_ESCAPE, "22P05", id="nul escape"),
        pytest.param("json", "'1'", LONE_SURROGATE, "22P02", id="lone surrogate"),
        pytest.param("json", "'1'", "'1e1000000'", "22003", id="huge number"),
        pytest.param("json[]", "'{}'", f"ARRAY[{NUL_ESCAPE}::json]", "22P05", id="array"),
        pytest.param(f"{SCHEMA}.pair", "NULL", f"ROW({NUL_ESCAPE})", "22P05", id="composite"),
    ],
)
def test_snapshot_names_the_table_and_column_of_a_value_jsonb_cannot_store(
    ledger_conn: Any, type_: str, good: str, bad: str, code: str
) -> None:
    _installed_with_tables(
        ledger_conn,
        ONE,
        f"CREATE TYPE {SCHEMA}.pair AS (j json)",
        f"CREATE TABLE {SCHEMA}.two (id int PRIMARY KEY, fine json, {HOSTILE_SQL} {type_})",
        f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')",
        f"INSERT INTO {SCHEMA}.two VALUES (1, '{{}}', {good}), (2, NULL, {bad})",
    )
    register(ledger_conn, SCHEMA, "one")
    register(ledger_conn, SCHEMA, "two")
    with pytest.raises(EpochRefused) as refused:
        snapshot(ledger_conn, "bad")
    assert str(refused.value) == _unstorable(SCHEMA, "two", HOSTILE, code)
    assert isinstance(refused.value.__cause__, DRIVER_ERRORS)
    _nothing_written(ledger_conn)
    _execute(ledger_conn, f"DELETE FROM {SCHEMA}.two WHERE id = 2")
    assert [t.row_count for t in snapshot(ledger_conn, "bad").tables] == [1, 1]


def test_snapshot_names_a_key_column_of_hostile_names_that_jsonb_cannot_store(ledger_conn: Any) -> None:
    table = 'ta"ble %I'
    _installed_with_tables(
        ledger_conn,
        f'CREATE TABLE {SCHEMA}."ta""ble %I" (k json, v int)',
        f'INSERT INTO {SCHEMA}."ta""ble %I" VALUES ({NUL_ESCAPE}, 1)',
    )
    register(ledger_conn, SCHEMA, table, key=["k"])
    with pytest.raises(EpochRefused) as refused:
        snapshot(ledger_conn, "bad")
    assert str(refused.value) == _unstorable(SCHEMA, table, "k", "22P05")
    _nothing_written(ledger_conn)


@pytest.mark.parametrize(
    ("type_", "expression", "bad", "code"),
    [
        pytest.param("int", "100 / v", "0", "22012", id="division by zero"),
        pytest.param("text", "v::int", "'someone@example.com'", "22P02", id="text read as a number"),
    ],
)
def test_snapshot_names_a_virtual_generated_column_that_fails_without_quoting_the_value(
    ledger_conn: Any, type_: str, expression: str, bad: str, code: str
) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.two (id int PRIMARY KEY, v {type_}, g int GENERATED ALWAYS AS ({expression}) VIRTUAL)",
        f"INSERT INTO {SCHEMA}.two (id, v) VALUES (1, {bad})",
    )
    register(ledger_conn, SCHEMA, "two")
    with pytest.raises(EpochRefused) as refused:
        snapshot(ledger_conn, "bad")
    assert str(refused.value) == _unstorable(SCHEMA, "two", "g", code)
    assert "someone@example.com" not in str(refused.value)
    assert isinstance(refused.value.__cause__, DRIVER_ERRORS)
    _nothing_written(ledger_conn)


def test_snapshot_keeps_the_drivers_error_when_no_column_fails_alone(
    ledger_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.two (id int PRIMARY KEY, j json)",
        f"INSERT INTO {SCHEMA}.two VALUES (1, {NUL_ESCAPE})",
    )
    register(ledger_conn, SCHEMA, "two")
    monkeypatch.setattr(epochs, "_COLUMN_READ_TEMPLATE", "SELECT length(%1$L || %2$L || %3$L)")
    with pytest.raises(DRIVER_ERRORS, match="unsupported Unicode escape sequence"):
        snapshot(ledger_conn, "bad")
    _nothing_written(ledger_conn)


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "1"])
def test_snapshot_refuses_a_max_bytes_that_is_not_valid(ledger_conn: Any, value: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    with pytest.raises(ChangesetError, match="max_bytes must be None or a positive integer"):
        snapshot(ledger_conn, "bad", max_bytes=value)
    _nothing_written(ledger_conn)


def test_snapshot_refuses_a_key_too_large_for_an_index_entry_before_writing_a_row(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        ONE,
        f"CREATE TABLE {SCHEMA}.wide (k text, v int)",  # no index of its own: the key is only registered
        f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')",
        f"INSERT INTO {SCHEMA}.wide SELECT string_agg(md5(i::text), ''), 1 FROM generate_series(1, 94) i",
    )
    register(ledger_conn, SCHEMA, "one")
    register(ledger_conn, SCHEMA, "wide", key=["k"])
    with pytest.raises(
        EpochRefused,
        match=rf"table {SCHEMA}\.wide has a key of about 3\d{{3}} bytes, above the 2704-byte limit of an index entry: "
        r"declare a shorter key",
    ):
        snapshot(ledger_conn, "wide")  # `one` sorts first: nothing of it is kept either
    _nothing_written(ledger_conn)
    _execute(ledger_conn, f"UPDATE {SCHEMA}.wide SET k = left(k, 2000)")
    assert [t.row_count for t in snapshot(ledger_conn, "wide").tables] == [1, 1]


def test_the_key_size_read_streams_the_rows_and_the_copy_materializes_its_source(ledger_conn: Any) -> None:
    """The key-size read must not hold every row's jsonb: its plan has no CTE; the copy reads its source thrice."""
    _installed_with_tables(ledger_conn, ONE)

    def plan(template: str, *arguments: Any) -> str:
        placeholders = ", ".join(["%s::text"] * 3 + ["%s::text[]"] + ["%s::bigint"] * len(arguments))
        (composed,) = _query(
            ledger_conn, f"SELECT format({placeholders})", (template, SCHEMA, "one", ["id"], *arguments)
        )[0]
        return "\n".join(row[0] for row in _query(ledger_conn, f"EXPLAIN {composed}"))

    assert "CTE" not in plan(epochs._KEY_SIZE_TEMPLATE)
    assert "CTE source" in plan(epochs._COPY_TEMPLATE, 1)


VALUES = (
    f"CREATE TABLE {SCHEMA}.vals (ts timestamptz PRIMARY KEY, iv interval, f float8, bt bytea, tr tstzrange, m money)",
    f"INSERT INTO {SCHEMA}.vals VALUES ('2026-11-22 17:06:45+01', '1 day 02:03:04', 0.1::float8 + 0.2::float8,"
    " '\\xdeadbeef', tstzrange('2026-11-22 17:06:45+01', '2026-11-23 17:06:45+01'), 1234.5)",
)
SETTINGS = (
    "SELECT current_setting('TimeZone'), current_setting('IntervalStyle'),"
    " current_setting('extra_float_digits'), current_setting('bytea_output'), current_setting('DateStyle'),"
    " current_setting('lc_monetary')"
)


def test_snapshot_stores_the_same_values_whatever_the_sessions_output_settings(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, *VALUES)
    register(ledger_conn, SCHEMA, "vals")
    _execute(
        ledger_conn,
        "SET TimeZone = 'UTC'",
        "SET IntervalStyle = 'iso_8601'",
        "SET extra_float_digits = 0",
        "SET bytea_output = 'escape'",
        "SET DateStyle = 'SQL, DMY'",
        "SET lc_monetary = 'C'",
    )
    a = snapshot(ledger_conn, "a")
    assert _query(ledger_conn, SETTINGS) == [("UTC", "iso_8601", "0", "escape", "SQL, DMY", "C")]
    _execute(
        ledger_conn,
        "SET TimeZone = 'Europe/Paris'",
        "SET IntervalStyle = 'sql_standard'",
        "SET extra_float_digits = 3",
        "SET bytea_output = 'hex'",
        "SET DateStyle = 'German'",
        "SET lc_monetary = 'en_US.utf8'",
    )
    b = snapshot(ledger_conn, "b")
    assert _query(ledger_conn, SETTINGS) == [
        ("Europe/Paris", "sql_standard", "3", "hex", "German, DMY", "en_US.utf8")
    ]  # the caller's, untouched
    _execute(ledger_conn, "SET DateStyle = 'ISO, MDY'")  # a driver reads a timestamptz only in an ISO style
    assert diff(ledger_conn, "a", "b").tables == ()
    assert _stored(ledger_conn, a.epoch, "vals") == _stored(ledger_conn, b.epoch, "vals")
    (row,) = as_of(ledger_conn, "b", SCHEMA, "vals").rows
    assert row["ts"] == "2026-11-22T16:06:45+00:00"
    assert row["bt"] == "\\xdeadbeef"
    assert row["tr"] == '["2026-11-22 16:06:45+00","2026-11-23 16:06:45+00")'
    assert row["m"] == "$1,234.50"
    assert row["f"] == 0.1 + 0.2
    assert as_of(ledger_conn, "a", SCHEMA, "vals").rows == (row,)


def test_snapshot_releases_the_session_lock(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    snapshot(ledger_conn, "ok")
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]


def test_snapshot_waits_for_the_lock_and_sees_what_the_holder_committed(
    ledger_conn: Any, second_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = watch_refused_lock_tries(monkeypatch)
    _installed_with_tables(ledger_conn, ONE, f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')")
    register(ledger_conn, SCHEMA, "one")
    with second_conn.cursor() as cursor:
        _connection.lock(cursor)
    result: dict[str, Any] = {}

    def run() -> None:
        try:
            result["epoch"] = snapshot(ledger_conn, "waited")
        except BaseException as error:  # reported by the assertions below
            result["error"] = error

    runner = threading.Thread(target=run, daemon=True)
    runner.start()
    try:
        wait_for_a_refused_try(refused)
        with second_conn.cursor() as cursor:  # the other runner's work, under the lock it holds
            cursor.execute(f"INSERT INTO {SCHEMA}.one VALUES (2, 'y')")
        second_conn.commit()
    finally:
        second_conn.rollback()  # releases the lock when the test failed before the commit
        runner.join(WAIT_SECONDS)
    assert not runner.is_alive()
    assert "error" not in result, result
    assert [t.row_count for t in result["epoch"].tables] == [2]


def test_snapshot_gives_up_waiting_for_caverns_lock_with_a_caverns_error(ledger_conn: Any, second_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    _query(second_conn, "SELECT pg_advisory_lock(%s::bigint)", (_connection.ADVISORY_LOCK_KEY,))
    try:
        with pytest.raises(CavernsError, match=r"advisory lock: gave up waiting after 0\.2 seconds"):
            snapshot(ledger_conn, "late", lock_timeout=0.2)
    finally:
        second_conn.rollback()
        _query(second_conn, "SELECT pg_advisory_unlock(%s::bigint)", (_connection.ADVISORY_LOCK_KEY,))
    _assert_idle(ledger_conn)
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    assert catalog(ledger_conn) == []  # nothing written, and no lock left behind
    assert snapshot(ledger_conn, "late", lock_timeout=0.2).name == "late"


@pytest.mark.parametrize("option", [0.2, None])
def test_snapshot_gives_up_waiting_for_a_source_table_with_the_drivers_error(
    ledger_conn: Any, second_conn: Any, option: float | None
) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    if option is None:  # the session's own bounds the wait
        _execute(ledger_conn, "SET lock_timeout = '200ms'")
    with second_conn.cursor() as cursor:
        cursor.execute(f"LOCK TABLE {SCHEMA}.one IN ACCESS EXCLUSIVE MODE")
    try:
        with pytest.raises(DRIVER_ERRORS) as refused:
            snapshot(ledger_conn, "blocked", lock_timeout=option)
    finally:
        second_conn.rollback()
    assert _connection.sqlstate(refused.value) == "55P03"
    assert not isinstance(refused.value, CavernsError)
    _assert_idle(ledger_conn)
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    assert catalog(ledger_conn) == []
    assert snapshot(ledger_conn, "blocked").name == "blocked"


@pytest.mark.parametrize(("option", "seen"), [(None, "7s"), (0.2, "200ms"), ("default", "5s")])
def test_snapshot_sets_the_lock_timeout_in_its_transaction_only(
    ledger_conn: Any, monkeypatch: pytest.MonkeyPatch, option: Any, seen: str
) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    _execute(ledger_conn, "SET lock_timeout = '7s'")
    original = epochs._copy_rows
    observed: list[str] = []

    def watch(cursor: Any, epoch: int, tracked_table: Any) -> int:
        cursor.execute("SELECT current_setting('lock_timeout')")
        observed.append(cursor.fetchone()[0])
        return original(cursor, epoch, tracked_table)

    monkeypatch.setattr(epochs, "_copy_rows", watch)
    if option == "default":
        snapshot(ledger_conn, "a")
    else:
        snapshot(ledger_conn, "a", lock_timeout=option)
    assert observed == [seen]
    assert _query(ledger_conn, "SHOW lock_timeout") == [("7s",)]


def test_snapshot_refuses_a_lock_timeout_that_is_not_valid(ledger_conn: Any) -> None:
    install(ledger_conn)
    for value in (0, -1, True, float("nan"), float("inf"), "5", 1e10):
        with pytest.raises(ChangesetError, match="lock_timeout"):
            snapshot(ledger_conn, "a", lock_timeout=value)  # type: ignore[arg-type]
    _assert_idle(ledger_conn)


# --- the source tables' locks ----------------------------------------------------------------

HELD = (
    f"CREATE TABLE {SCHEMA}.held (id int PRIMARY KEY, name text)",
    f"INSERT INTO {SCHEMA}.held VALUES (1, 'x'), (2, 'y')",
)
HELD_ROWS = ({"id": 1, "name": "x"}, {"id": 2, "name": "y"})
RENAME = (
    f"ALTER TABLE {SCHEMA}.held RENAME TO moved",
    f"CREATE TABLE {SCHEMA}.held (id int PRIMARY KEY, name text)",
)
WAITING_FOR = "SELECT count(*) FROM pg_locks WHERE NOT granted AND relation = %s::regclass"


@pytest.mark.parametrize(
    "change",
    [(f"TRUNCATE {SCHEMA}.held",), RENAME, (f"ALTER TABLE {SCHEMA}.held DROP COLUMN name",)],
    ids=["truncate", "rename", "drop_column"],
)
def test_a_change_during_the_snapshot_waits_and_the_epoch_holds_the_table(
    ledger_conn: Any, second_conn: Any, monkeypatch: pytest.MonkeyPatch, change: tuple[str, ...]
) -> None:
    _installed_with_tables(ledger_conn, ONE, *HELD)
    register(ledger_conn, SCHEMA, "held")
    register(ledger_conn, SCHEMA, "one")
    original = epochs._live_columns
    outcomes: list[str | None] = []

    def change_then_read(cursor: Any, schema: str, table: str) -> Any:
        """At the first catalog read of the copying transaction, before any row is read, try the change."""
        if not outcomes:
            try:
                _execute(second_conn, "SET LOCAL lock_timeout = '200ms'", *change)
                outcomes.append(None)
            except DRIVER_ERRORS as error:
                second_conn.rollback()
                outcomes.append(_connection.sqlstate(error))
        return original(cursor, schema, table)

    monkeypatch.setattr(epochs, "_live_columns", change_then_read)
    snapshot(ledger_conn, "during")
    assert as_of(ledger_conn, "during", SCHEMA, "held").rows == HELD_ROWS
    assert outcomes == ["55P03"]  # the change could not take its lock
    _execute(second_conn, *change)  # it can once the snapshot is committed


@pytest.mark.parametrize(
    ("change", "rows"),
    [
        (
            (f"TRUNCATE {SCHEMA}.held", f"INSERT INTO {SCHEMA}.held VALUES (3, 'z')"),
            ({"id": 3, "name": "z"},),
        ),
        ((f"ALTER TABLE {SCHEMA}.held DROP COLUMN name",), ({"id": 1}, {"id": 2})),
        ((*RENAME, f"INSERT INTO {SCHEMA}.held VALUES (4, 'new')"), ({"id": 4, "name": "new"},)),
    ],
    ids=["truncate", "drop_column", "rename"],
)
def test_a_change_committed_before_the_lock_is_granted_is_what_the_epoch_holds(
    ledger_conn: Any, second_conn: Any, change: tuple[str, ...], rows: tuple[dict[str, Any], ...]
) -> None:
    _installed_with_tables(ledger_conn, *HELD)
    register(ledger_conn, SCHEMA, "held")
    result: dict[str, Any] = {}

    def run() -> None:
        try:
            result["epoch"] = snapshot(ledger_conn, "after", lock_timeout=WAIT_SECONDS)
        except BaseException as error:  # reported by the assertions below
            result["error"] = error

    runner = threading.Thread(target=run, daemon=True)
    try:
        with second_conn.cursor() as cursor:
            cursor.execute(f"LOCK TABLE {SCHEMA}.held IN ACCESS EXCLUSIVE MODE")
            runner.start()
            deadline = time.monotonic() + WAIT_SECONDS
            while True:  # pg_locks is read live, also inside this transaction
                cursor.execute(WAITING_FOR, (f"{SCHEMA}.held",))
                if cursor.fetchone()[0]:
                    break
                assert runner.is_alive() and time.monotonic() < deadline, result
                time.sleep(0.01)
            for statement in change:
                cursor.execute(statement)
        second_conn.commit()
    finally:
        second_conn.rollback()
        runner.join(WAIT_SECONDS)
    assert not runner.is_alive()
    assert "error" not in result, result
    assert as_of(ledger_conn, "after", SCHEMA, "held").rows == rows
    (table,) = result["epoch"].tables
    assert [column.name for column in table.columns] == list(rows[0])
    assert table.row_count == len(rows)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


HOSTILE_SCHEMA = 'Ho"st; %s %I'
HOSTILE_TABLES = ['a"; DROP TABLE x; --', "100% %L", "Sp ace", "zz_last"]
GRANTED_LOCKS = (
    "SELECT count(*) FROM pg_locks WHERE pid = %s AND granted AND mode = 'AccessShareLock'"
    " AND relation = format('%%I.%%I', %s::text, %s::text)::regclass"
)


def test_every_registered_table_is_locked_before_the_first_read(
    ledger_conn: Any, second_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [(HOSTILE_SCHEMA, table) for table in HOSTILE_TABLES] + [(SCHEMA, "parts")]
    try:
        _installed_with_tables(
            ledger_conn,
            f"CREATE SCHEMA {_quoted(HOSTILE_SCHEMA)}",
            *(f"CREATE TABLE {_quoted(HOSTILE_SCHEMA)}.{_quoted(t)} (id int PRIMARY KEY)" for t in HOSTILE_TABLES),
            f"CREATE TABLE {SCHEMA}.parts (id int PRIMARY KEY) PARTITION BY RANGE (id)",
            f"CREATE TABLE {SCHEMA}.parts_low PARTITION OF {SCHEMA}.parts FOR VALUES FROM (0) TO (10)",
        )
        for schema, table in names:
            register(ledger_conn, schema, table)
        ((pid,),) = _query(ledger_conn, "SELECT pg_backend_pid()")
        original = epochs.transaction
        before_first_read: list[str] = []
        held: list[tuple[str, int]] = []

        def at_the_first_read(statement: str) -> None:
            if held:
                return
            if statement.startswith(("SET LOCAL ", "LOCK TABLE ")):  # neither takes the snapshot
                before_first_read.append(statement)
                return
            for schema, table in [*names, (SCHEMA, "parts_low")]:
                ((count,),) = _query(second_conn, GRANTED_LOCKS, (pid, schema, table))
                held.append((table, count))

        @contextmanager
        def watched(connection: Any, **options: Any) -> Iterator[Any]:
            with original(connection, **options) as cursor:
                yield WatchedCursor(cursor, at_the_first_read)

        monkeypatch.setattr(epochs, "transaction", watched)
        taken = snapshot(ledger_conn, "locked")
        assert held == [(table, 1) for _, table in [*names, (SCHEMA, "parts_low")]]
        assert [s.split()[0] for s in before_first_read] == ["SET"] + ["LOCK"] * len(names)
        assert len(taken.tables) == len(names)
    finally:
        ledger_conn.rollback()
        _execute(ledger_conn, f"DROP SCHEMA IF EXISTS {_quoted(HOSTILE_SCHEMA)} CASCADE")


@pytest.mark.parametrize(
    ("change", "missing"),
    [
        ((f"DROP TABLE {SCHEMA}.zz",), "zz"),
        ((f"DROP SCHEMA {SCHEMA} CASCADE",), "one"),
        ((f"DROP TABLE {SCHEMA}.zz", f"CREATE VIEW {SCHEMA}.zz AS SELECT 1 AS id"), "zz"),
        ((f"DROP TABLE {SCHEMA}.zz", f"CREATE MATERIALIZED VIEW {SCHEMA}.zz AS SELECT 1 AS id"), "zz"),
        ((f"DROP TABLE {SCHEMA}.zz", f"CREATE SEQUENCE {SCHEMA}.zz"), "zz"),
        ((f"DROP TABLE {SCHEMA}.zz", f"CREATE INDEX zz ON {SCHEMA}.one (id)"), "zz"),
    ],
    ids=["table", "schema", "view", "materialized_view", "sequence", "index"],
)
def test_snapshot_refuses_a_registered_name_that_is_no_longer_a_table(
    ledger_conn: Any, second_conn: Any, change: tuple[str, ...], missing: str
) -> None:
    _installed_with_tables(ledger_conn, ONE, f"CREATE TABLE {SCHEMA}.zz (id int PRIMARY KEY)")
    register(ledger_conn, SCHEMA, "one")
    register(ledger_conn, SCHEMA, "zz")
    _execute(ledger_conn, *change)
    with pytest.raises(EpochRefused, match=rf"^{SCHEMA}\.{missing} is registered but does not exist$"):
        snapshot(ledger_conn, "gone")
    _nothing_written(ledger_conn)
    if missing == "zz":  # the lock taken on `one` before the refusal is gone
        _execute(second_conn, "SET LOCAL lock_timeout = '200ms'", f"TRUNCATE {SCHEMA}.one")


def test_session_lock_is_held_in_the_block_and_released_after_it(ledger_conn: Any) -> None:
    with _connection.session_lock(ledger_conn, committed="the work is done"):
        assert _query(ledger_conn, ADVISORY_LOCKS) == [(1,)]
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]


def test_session_lock_is_released_when_the_block_raises(ledger_conn: Any) -> None:
    with pytest.raises(ZeroDivisionError), _connection.session_lock(ledger_conn, committed="the work is done"):
        raise ZeroDivisionError
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]


def test_session_lock_that_cannot_be_taken_raises_the_drivers_error(second_conn: Any) -> None:
    second_conn.close()  # the lock statement fails; the best-effort release fails too, and is not what is raised
    with pytest.raises(DRIVER_ERRORS), _connection.session_lock(second_conn, committed="the work is done"):
        pytest.fail("the block must not run")


def test_session_lock_that_cannot_be_released_after_the_block_raises_a_caverns_error(
    ledger_conn: Any, second_conn: Any
) -> None:
    with (
        pytest.raises(
            CavernsError, match=r"^epoch 'x' was committed, but releasing Caverns' advisory lock failed \(.+\): "
        ) as failed,
        _connection.session_lock(second_conn, committed="epoch 'x' was committed"),
    ):
        second_conn.close()  # the block's work is done; releasing the lock now fails (the server frees it)
    assert isinstance(failed.value.__cause__, DRIVER_ERRORS)  # chained from the driver's error
    assert str(failed.value).endswith(
        "Caverns needs a direct connection or a session-mode pooler, not a transaction-mode one"
    )
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]


def test_session_lock_that_was_not_held_at_release_raises_a_caverns_error(ledger_conn: Any) -> None:
    """What a transaction-mode pooler does: the unlock reaches a session that never held the lock."""
    with (
        pytest.raises(CavernsError, match="the lock was not held") as failed,
        _connection.session_lock(ledger_conn, committed="epoch 'x' was committed"),
    ):
        assert _query(ledger_conn, "SELECT pg_advisory_unlock(%s::bigint)", (_connection.ADVISORY_LOCK_KEY,)) == [
            (True,)
        ]
    assert str(failed.value) == (
        "epoch 'x' was committed, but releasing Caverns' advisory lock failed (the lock was not held): "
        "Caverns needs a direct connection or a session-mode pooler, not a transaction-mode one"
    )
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]


def test_session_lock_whose_block_raised_stays_quiet_when_the_lock_was_not_held(ledger_conn: Any) -> None:
    with pytest.raises(ZeroDivisionError), _connection.session_lock(ledger_conn, committed="the work is done"):
        _query(ledger_conn, "SELECT pg_advisory_unlock(%s::bigint)", (_connection.ADVISORY_LOCK_KEY,))
        raise ZeroDivisionError


def test_a_successful_snapshot_returns_and_holds_no_lock(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, f"CREATE TABLE {SCHEMA}.one (id int PRIMARY KEY)")
    register(ledger_conn, SCHEMA, "one")
    assert snapshot(ledger_conn, "nightly").name == "nightly"
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]


# --- the writable check ---------------------------------------------------------------------

READ_ONLY_MESSAGE = (
    r"the session is read-only \(default_transaction_read_only is on\): Caverns needs a session that can write"
)
WRITE_COUNTS = (
    "SELECT (SELECT count(*) FROM caverns.ledger), (SELECT count(*) FROM caverns.epoch_table),"
    " (SELECT count(*) FROM caverns.epoch), (SELECT count(*) FROM caverns.epoch_deletion),"
    " (SELECT count(*) FROM caverns.epoch_row), (SELECT count(*) FROM caverns.fingerprint)"
)


@pytest.fixture
def read_only_session(ledger_conn: Any) -> Iterator[Callable[[], None]]:
    """A function that turns `default_transaction_read_only` on for the session; it is reset after the test."""

    def turn_on() -> None:
        _execute(ledger_conn, "SET default_transaction_read_only = on")

    try:
        yield turn_on
    finally:
        ledger_conn.rollback()
        _execute(ledger_conn, "RESET default_transaction_read_only")  # the fixture's teardown drops schemas


def test_check_writable_passes_on_a_primary_with_a_session_that_can_write(ledger_conn: Any) -> None:
    # The standby branch reads the same statement and refuses the same way; a test would need a replica.
    _connection.check_writable(ledger_conn)
    _assert_idle(ledger_conn)


def test_install_refuses_a_read_only_session_and_writes_nothing(
    ledger_conn: Any, read_only_session: Callable[[], None]
) -> None:
    read_only_session()
    with pytest.raises(CavernsError, match=READ_ONLY_MESSAGE):
        install(ledger_conn)
    _assert_idle(ledger_conn)
    assert _query(ledger_conn, "SELECT to_regnamespace('caverns') IS NULL") == [(True,)]


def test_every_other_write_refuses_a_read_only_session_and_writes_nothing(
    ledger_conn: Any, read_only_session: Callable[[], None]
) -> None:
    _installed_with_tables(ledger_conn, f"CREATE TABLE {SCHEMA}.one (id int PRIMARY KEY)")
    register(ledger_conn, SCHEMA, "one")
    snapshot(ledger_conn, "kept")
    before = _query(ledger_conn, WRITE_COUNTS)
    read_only_session()
    writes: list[Callable[[], object]] = [
        lambda: nozdormu.apply(ledger_conn, APP),
        lambda: nozdormu.baseline(ledger_conn, APP),
        lambda: register(ledger_conn, SCHEMA, "one"),
        lambda: unregister(ledger_conn, SCHEMA, "one"),
        lambda: snapshot(ledger_conn, "refused"),
        lambda: delete(ledger_conn, ["kept"]),
    ]
    for write in writes:
        with pytest.raises(CavernsError, match=READ_ONLY_MESSAGE):
            write()
        _assert_idle(ledger_conn)
    assert _query(ledger_conn, WRITE_COUNTS) == before
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    # What only reads still works.
    assert [s.step.label for s in preflight(ledger_conn, APP)] == ["one"]
    assert [e.label for e in nozdormu.history(ledger_conn, changeset="caverns")][-1] == "ledger"
    assert [e.name for e in catalog(ledger_conn)] == ["kept"]
    assert [t.table for t in tracked(ledger_conn)] == ["one"]
    assert [e.name for e in delete(ledger_conn, ["kept"], dry_run=True)] == ["kept"]
    assert _query(ledger_conn, WRITE_COUNTS) == before


# --- catalog --------------------------------------------------------------------------------


def test_catalog_is_empty_before_any_snapshot(ledger_conn: Any) -> None:
    install(ledger_conn)
    assert catalog(ledger_conn) == []
    _assert_idle(ledger_conn)


def test_catalog_lists_the_epochs_newest_first_with_their_tables(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        ONE,
        TWO,
        f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')",
        f"INSERT INTO {SCHEMA}.two VALUES (1, 'p', 2)",
    )
    register(ledger_conn, SCHEMA, "one")
    first = snapshot(ledger_conn, "first")
    register(ledger_conn, SCHEMA, "two")
    second = snapshot(ledger_conn, "second")
    listed = catalog(ledger_conn)
    assert listed == [second, first]
    assert [e.name for e in listed] == ["second", "first"]
    assert [[(t.table, t.row_count) for t in e.tables] for e in listed] == [[("one", 1), ("two", 1)], [("one", 1)]]
    assert [e.deleted_at for e in listed] == [None, None]
    assert [e.name for e in catalog(ledger_conn, limit=1)] == ["second"]
    assert [e.name for e in catalog(ledger_conn, limit=5)] == ["second", "first"]
    assert [e.name for e in catalog(ledger_conn, limit=2**63 - 1)] == ["second", "first"]
    _assert_idle(ledger_conn)


def test_catalog_shows_the_deletion_time_and_keeps_the_tables(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    taken = snapshot(ledger_conn, "gone")
    _execute(ledger_conn, INSERT_TOMBSTONE.replace(EPOCH_ID, str(taken.epoch)))
    (listed,) = catalog(ledger_conn)
    assert listed.deleted_at is not None
    assert listed.tables == taken.tables


@pytest.mark.parametrize("limit", [0, -1, True, False, "x", 1.5, 2**63])
def test_catalog_refuses_an_invalid_limit(ledger_conn: Any, limit: Any) -> None:
    install(ledger_conn)
    with pytest.raises(ChangesetError, match="limit must be a positive integer up to 9223372036854775807"):
        catalog(ledger_conn, limit=limit)
    _assert_idle(ledger_conn)


# --- as_of ----------------------------------------------------------------------------------

ONE_ROWS = f"INSERT INTO {SCHEMA}.one VALUES (10, 'ten'), (2, 'two'), (1, NULL)"


def _taken_one(conn: Any, *statements: str) -> Epoch:
    """Caverns installed, `one` holding the rows of ONE_ROWS (and *statements*) registered and snapshotted."""
    _installed_with_tables(conn, ONE, ONE_ROWS, *statements)
    register(conn, SCHEMA, "one")
    return snapshot(conn, "first")


def test_as_of_returns_the_epoch_the_table_and_the_rows_ordered_by_an_integer_key(ledger_conn: Any) -> None:
    taken = _taken_one(ledger_conn)
    at = as_of(ledger_conn, "first", SCHEMA, "one")
    _assert_idle(ledger_conn)
    assert isinstance(at, TableAt)
    assert at.epoch == taken and at.table == taken.tables[0]
    assert at.rows == (
        {"id": 1, "name": None},
        {"id": 2, "name": "two"},
        {"id": 10, "name": "ten"},
    )  # numeric order: 2 before 10
    assert isinstance(at.rows, tuple) and all(list(row) == ["id", "name"] for row in at.rows)


def test_as_of_orders_a_composite_key_by_its_declared_order(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        TWO,
        f"INSERT INTO {SCHEMA}.two VALUES (1, 'q', 1), (2, 'p', 2), (1, 'p', 3), (10, 'a', 4), (3, 'a', 5)",
    )
    register(ledger_conn, SCHEMA, "two")  # the primary key (b, a): b first, then a
    snapshot(ledger_conn, "first")
    at = as_of(ledger_conn, "first", SCHEMA, "two")
    assert [(r["b"], r["a"]) for r in at.rows] == [("a", 3), ("a", 10), ("p", 1), ("p", 2), ("q", 1)]
    assert list(at.rows[0]) == ["a", "b", "c"]  # the columns' order, not the key's


def test_as_of_limit_keeps_the_first_rows_by_key(ledger_conn: Any) -> None:
    _taken_one(ledger_conn)
    assert [r["id"] for r in as_of(ledger_conn, "first", SCHEMA, "one", limit=2).rows] == [1, 2]
    at = as_of(ledger_conn, "first", SCHEMA, "one", limit=5)
    assert [r["id"] for r in at.rows] == [1, 2, 10]
    assert at.table.row_count == 3
    assert len(as_of(ledger_conn, "first", SCHEMA, "one", limit=2**63 - 1).rows) == 3


def test_as_of_an_empty_table_has_no_rows(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE)
    register(ledger_conn, SCHEMA, "one")
    snapshot(ledger_conn, "empty")
    at = as_of(ledger_conn, "empty", SCHEMA, "one")
    assert at.rows == () and at.table.row_count == 0


def test_as_of_shows_the_epochs_columns_not_the_live_ones(ledger_conn: Any) -> None:
    _taken_one(ledger_conn)
    _execute(
        ledger_conn,
        f"ALTER TABLE {SCHEMA}.one DROP COLUMN name",
        f"ALTER TABLE {SCHEMA}.one ADD COLUMN extra int DEFAULT 7",
        f"INSERT INTO {SCHEMA}.one VALUES (99, 5)",
    )
    at = as_of(ledger_conn, "first", SCHEMA, "one")
    assert [c.name for c in at.table.columns] == ["id", "name"]
    assert at.rows == ({"id": 1, "name": None}, {"id": 2, "name": "two"}, {"id": 10, "name": "ten"})


def test_as_of_decodes_every_kind_of_value(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.kinds (id int PRIMARY KEY, txt text, n text, b boolean, d numeric(8, 2),"
        " ts timestamptz, j jsonb, a int[], o jsonb)",
        f"INSERT INTO {SCHEMA}.kinds VALUES (1, 'it''s', NULL, true, 1.50, '2026-11-22 17:06:45+00',"
        " '{\"a\": [1, {\"b\": null}]}', '{1,2}', 'null')",
    )
    register(ledger_conn, SCHEMA, "kinds")
    snapshot(ledger_conn, "kinds")
    (row,) = as_of(ledger_conn, "kinds", SCHEMA, "kinds").rows
    assert row == {
        "id": 1,
        "txt": "it's",
        "n": None,
        "b": True,
        "d": 1.5,
        "ts": "2026-11-22T17:06:45+00:00",
        "j": {"a": [1, {"b": None}]},
        "a": [1, 2],
        "o": None,
    }
    assert [type(row[name]) for name in ("b", "d", "a")] == [bool, float, list]


def test_as_of_writes_nothing_and_ends_its_transaction(ledger_conn: Any) -> None:
    _taken_one(ledger_conn)
    before = [_query(ledger_conn, f"SELECT count(*) FROM caverns.{t}") for t in EPOCH_TABLES]
    as_of(ledger_conn, "first", SCHEMA, "one")
    assert [_query(ledger_conn, f"SELECT count(*) FROM caverns.{t}") for t in EPOCH_TABLES] == before
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    _assert_idle(ledger_conn)


def test_as_of_refuses_an_unknown_epoch(ledger_conn: Any) -> None:
    _taken_one(ledger_conn)
    with pytest.raises(EpochNotFound, match="no epoch is named 'nope'"):
        as_of(ledger_conn, "nope", SCHEMA, "one")
    _assert_idle(ledger_conn)


def test_as_of_refuses_a_table_the_epoch_lacks(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, TWO)
    register(ledger_conn, SCHEMA, "one")
    snapshot(ledger_conn, "first")
    register(ledger_conn, SCHEMA, "two")  # registered after the epoch was taken
    for schema, table in ((SCHEMA, "two"), (SCHEMA, "missing"), ("other", "one"), (SCHEMA, "ONE")):
        with pytest.raises(EpochNotFound, match=rf"epoch 'first' has no table {schema}\.{table}"):
            as_of(ledger_conn, "first", schema, table)
        _assert_idle(ledger_conn)
    assert as_of(ledger_conn, "first", SCHEMA, "one").rows == ()


def test_as_of_holds_the_rows_of_an_epoch_deleted_during_the_read(
    ledger_conn: Any, second_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _taken_one(ledger_conn)
    expected = as_of(ledger_conn, "first", SCHEMA, "one")
    ran = change_before(monkeypatch, epochs, epochs._SELECT_AT_SQL, lambda: delete(second_conn, ["first"]))
    assert as_of(ledger_conn, "first", SCHEMA, "one") == expected and expected.rows
    assert ran  # the epoch was deleted between finding it and reading its rows
    with pytest.raises(EpochRefused, match="was deleted"):
        as_of(ledger_conn, "first", SCHEMA, "one")


def test_as_of_refuses_a_deleted_epoch(ledger_conn: Any) -> None:
    taken = _taken_one(ledger_conn)
    _execute(ledger_conn, INSERT_TOMBSTONE.replace(EPOCH_ID, str(taken.epoch)))
    (deleted_at,) = _query(
        ledger_conn,
        "SELECT to_char(deleted_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') FROM caverns.epoch_deletion",
    )[0]
    with pytest.raises(EpochRefused, match=rf"epoch 'first' was deleted at {deleted_at} UTC$"):
        as_of(ledger_conn, "first", SCHEMA, "one")
    _assert_idle(ledger_conn)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("", SCHEMA, "one"), "epoch name is empty"),
        ((" x", SCHEMA, "one"), "surrounding whitespace"),
        ((None, SCHEMA, "one"), "epoch name None is not a string"),
        (("first", "", "one"), "schema is empty"),
        (("first", SCHEMA, ""), "table is empty"),
        (("first", None, "one"), "schema None is not a string"),
        (("first", SCHEMA, 3), "table 3 is not a string"),
    ],
)
def test_as_of_refuses_bad_names_before_asking_the_database(
    ledger_conn: Any, arguments: tuple[Any, ...], message: str
) -> None:
    with pytest.raises(ChangesetError, match=message):
        as_of(ledger_conn, *arguments)
    _assert_idle(ledger_conn)


@pytest.mark.parametrize("limit", [0, -1, True, False, "x", 1.5, 2**63])
def test_as_of_refuses_an_invalid_limit(ledger_conn: Any, limit: Any) -> None:
    _taken_one(ledger_conn)
    with pytest.raises(ChangesetError, match="limit must be a positive integer up to 9223372036854775807"):
        as_of(ledger_conn, "first", SCHEMA, "one", limit=limit)
    _assert_idle(ledger_conn)


# --- diff -----------------------------------------------------------------------------------

WIDE = f"CREATE TABLE {SCHEMA}.wide (id int PRIMARY KEY, a text, b text, c text)"
TYPED = f"CREATE TABLE {SCHEMA}.typed (id int PRIMARY KEY, v int, w text)"
TWO_ROWS = f"INSERT INTO {SCHEMA}.two VALUES (1, 'q', 1), (2, 'p', 2), (1, 'p', 3), (10, 'a', 4), (3, 'a', 5)"


def _two_epochs(conn: Any, setup: list[str], tables: list[str], *between: str) -> None:
    """Caverns installed, *setup* run, *tables* registered and snapshotted as "a"; then *between* and epoch "b"."""
    _installed_with_tables(conn, *setup)
    for table in tables:
        register(conn, SCHEMA, table)
    snapshot(conn, "a")
    _execute(conn, *between)
    snapshot(conn, "b")


def _one_changed(conn: Any) -> None:
    _two_epochs(
        conn,
        [ONE, f"INSERT INTO {SCHEMA}.one VALUES (10, 'ten'), (2, 'two'), (1, NULL), (5, 'five')"],
        ["one"],
        f"DELETE FROM {SCHEMA}.one WHERE id = 5",
        f"INSERT INTO {SCHEMA}.one VALUES (11, 'eleven'), (3, 'three')",
        f"UPDATE {SCHEMA}.one SET name = 'TEN' WHERE id = 10",
        f"UPDATE {SCHEMA}.one SET name = 'uno' WHERE id = 1",
        f"UPDATE {SCHEMA}.one SET name = 'two' WHERE id = 2",
    )


def test_diff_of_identical_epochs_has_no_tables(ledger_conn: Any) -> None:
    _two_epochs(ledger_conn, [ONE, ONE_ROWS], ["one"])
    result = diff(ledger_conn, "a", "b")
    _assert_idle(ledger_conn)
    assert isinstance(result, EpochDiff)
    assert (result.old.name, result.new.name) == ("a", "b")
    assert result.old.ledger_version <= result.new.ledger_version and result.tables == ()


def test_diff_reports_rows_added_removed_and_changed_ordered_by_key(ledger_conn: Any) -> None:
    _one_changed(ledger_conn)
    result = diff(ledger_conn, "a", "b")
    _assert_idle(ledger_conn)
    assert result.tables == (
        TableDiff(
            SCHEMA,
            "one",
            "changed",
            ("id",),
            (),
            ({"id": 3}, {"id": 11}),
            ({"id": 5},),
            (
                RowChange({"id": 1}, {"name": None}, {"name": "uno"}),
                RowChange({"id": 10}, {"name": "ten"}, {"name": "TEN"}),
            ),
        ),
    )
    assert isinstance(result.tables[0].added, tuple) and isinstance(result.tables[0].changed, tuple)


def test_diff_the_other_way_swaps_added_and_removed_and_the_values(ledger_conn: Any) -> None:
    _one_changed(ledger_conn)
    (table,) = diff(ledger_conn, "b", "a").tables
    assert table.added == ({"id": 5},) and table.removed == ({"id": 3}, {"id": 11})
    assert table.changed[1] == RowChange({"id": 10}, {"name": "TEN"}, {"name": "ten"})


def test_diff_orders_a_composite_key_by_its_declared_order(ledger_conn: Any) -> None:
    _two_epochs(
        ledger_conn,
        [TWO, TWO_ROWS],
        ["two"],
        f"UPDATE {SCHEMA}.two SET c = c + 1",
        f"DELETE FROM {SCHEMA}.two WHERE a = 2",
    )
    (table,) = diff(ledger_conn, "a", "b").tables
    assert table.key == ("b", "a")  # the primary key (b, a)
    assert table.removed == ({"b": "p", "a": 2},) and list(table.removed[0]) == ["b", "a"]
    assert [list(row.key.values()) for row in table.changed] == [["a", 3], ["a", 10], ["p", 1], ["q", 1]]
    assert table.changed[0] == RowChange({"b": "a", "a": 3}, {"c": 5.0}, {"c": 6.0})


def test_diff_lists_only_the_columns_whose_values_differ_in_column_order(ledger_conn: Any) -> None:
    _two_epochs(
        ledger_conn,
        [WIDE, f"INSERT INTO {SCHEMA}.wide VALUES (1, 'x', 'y', 'z'), (2, 'x', 'y', 'z')"],
        ["wide"],
        f"UPDATE {SCHEMA}.wide SET c = 'Z', a = 'X' WHERE id = 1",
    )
    (table,) = diff(ledger_conn, "a", "b").tables
    (row,) = table.changed
    assert row == RowChange({"id": 1}, {"a": "x", "c": "z"}, {"a": "X", "c": "Z"})
    assert list(row.old) == ["a", "c"] and list(row.new) == ["a", "c"]


def test_diff_reports_a_column_added_without_calling_its_rows_changed(ledger_conn: Any) -> None:
    _two_epochs(
        ledger_conn,
        [ONE, ONE_ROWS],
        ["one"],
        f"ALTER TABLE {SCHEMA}.one ADD COLUMN extra int DEFAULT 7",
        f"UPDATE {SCHEMA}.one SET name = 'zwei' WHERE id = 2",
    )
    (table,) = diff(ledger_conn, "a", "b").tables
    assert table.columns == (ColumnChange("extra", "added", None, "integer"),)
    assert table.changed == (RowChange({"id": 2}, {"name": "two"}, {"name": "zwei"}),)
    assert table.added == () and table.removed == ()


def test_diff_reports_a_column_added_alone(ledger_conn: Any) -> None:
    _two_epochs(ledger_conn, [ONE, ONE_ROWS], ["one"], f"ALTER TABLE {SCHEMA}.one ADD COLUMN extra int DEFAULT 7")
    (table,) = diff(ledger_conn, "a", "b").tables
    assert (table.change, table.columns, table.changed) == (
        "changed",
        (ColumnChange("extra", "added", None, "integer"),),
        (),
    )


def test_diff_reports_a_column_removed_without_calling_its_rows_changed(ledger_conn: Any) -> None:
    _two_epochs(ledger_conn, [ONE, ONE_ROWS], ["one"], f"ALTER TABLE {SCHEMA}.one DROP COLUMN name")
    (table,) = diff(ledger_conn, "a", "b").tables
    assert table.columns == (ColumnChange("name", "removed", "text", None),)
    assert (table.added, table.removed, table.changed) == ((), (), ())


def test_diff_lists_columns_removed_or_changed_in_old_order_then_added_in_new_order(ledger_conn: Any) -> None:
    _two_epochs(
        ledger_conn,
        [WIDE, f"INSERT INTO {SCHEMA}.wide VALUES (1, 'x', '2', 'z')"],
        ["wide"],
        f"ALTER TABLE {SCHEMA}.wide DROP COLUMN c",
        f"ALTER TABLE {SCHEMA}.wide ALTER COLUMN b TYPE int USING b::int",
        f"ALTER TABLE {SCHEMA}.wide DROP COLUMN a",
        f"ALTER TABLE {SCHEMA}.wide ADD COLUMN z int, ADD COLUMN y text",
    )
    (table,) = diff(ledger_conn, "a", "b").tables
    assert table.columns == (
        ColumnChange("a", "removed", "text", None),
        ColumnChange("b", "changed", "text", "integer"),
        ColumnChange("c", "removed", "text", None),
        ColumnChange("z", "added", None, "integer"),
        ColumnChange("y", "added", None, "text"),
    )
    assert table.changed == (RowChange({"id": 1}, {"b": "2"}, {"b": 2}),)


def test_diff_compares_values_as_json_when_a_type_changes(ledger_conn: Any) -> None:
    _two_epochs(
        ledger_conn,
        [TYPED, f"INSERT INTO {SCHEMA}.typed VALUES (1, 5, '7'), (2, 6, '8')"],
        ["typed"],
        f"ALTER TABLE {SCHEMA}.typed ALTER COLUMN v TYPE bigint",
        f"ALTER TABLE {SCHEMA}.typed ALTER COLUMN w TYPE int USING w::int",
    )
    (table,) = diff(ledger_conn, "a", "b").tables
    assert table.columns == (
        ColumnChange("v", "changed", "integer", "bigint"),
        ColumnChange("w", "changed", "text", "integer"),
    )
    assert table.changed == (
        RowChange({"id": 1}, {"w": "7"}, {"w": 7}),
        RowChange({"id": 2}, {"w": "8"}, {"w": 8}),
    )  # the equal v values (the same JSON) are not changes


def test_diff_reports_a_table_only_in_the_new_epoch_without_its_rows(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, ONE_ROWS, TWO, TWO_ROWS)
    register(ledger_conn, SCHEMA, "one")
    snapshot(ledger_conn, "a")
    register(ledger_conn, SCHEMA, "two")
    snapshot(ledger_conn, "b")
    expected = TableDiff(SCHEMA, "two", "added", ("b", "a"), (), (), (), ())
    assert diff(ledger_conn, "a", "b").tables == (expected,)
    removed = TableDiff(SCHEMA, "two", "removed", ("b", "a"), (), (), (), ())
    assert diff(ledger_conn, "b", "a").tables == (removed,)


def test_diff_orders_the_tables_by_schema_and_table(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, TYPED, ONE, TWO, "CREATE SCHEMA aa", "CREATE TABLE aa.z (id int PRIMARY KEY)")
    try:  # the fixture drops the `caverns` and test schemas only
        for schema, table in ((SCHEMA, "typed"), (SCHEMA, "one"), ("aa", "z")):
            register(ledger_conn, schema, table)
        snapshot(ledger_conn, "a")
        _execute(
            ledger_conn,
            f"INSERT INTO {SCHEMA}.typed (id) VALUES (1)",
            f"INSERT INTO {SCHEMA}.one (id) VALUES (1)",
            "INSERT INTO aa.z VALUES (1)",
        )
        register(ledger_conn, SCHEMA, "two")
        snapshot(ledger_conn, "b")
        result = diff(ledger_conn, "a", "b")
        assert [(t.schema, t.table, t.change) for t in result.tables] == [
            ("aa", "z", "changed"),
            (SCHEMA, "one", "changed"),
            (SCHEMA, "two", "added"),
            (SCHEMA, "typed", "changed"),
        ]
    finally:
        ledger_conn.rollback()
        _execute(ledger_conn, "DROP SCHEMA aa CASCADE")


def _key_changed(conn: Any) -> None:
    """Tables one (key id, then name) and two in epochs a and b; the key of `one` differs between them."""
    _installed_with_tables(conn, ONE, "INSERT INTO nozdormu_test.one VALUES (1, 'x')", TWO, TWO_ROWS)
    register(conn, SCHEMA, "one")
    register(conn, SCHEMA, "two")
    snapshot(conn, "a")
    register(conn, SCHEMA, "one", key=["name"])
    _execute(conn, f"INSERT INTO {SCHEMA}.two VALUES (4, 'z', 9)")
    snapshot(conn, "b")


def test_diff_refuses_a_table_whose_key_differs_and_names_it(ledger_conn: Any) -> None:
    _key_changed(ledger_conn)
    message = rf"the key of {SCHEMA}\.one differs between epochs 'a' \(id integer\) and 'b' \(name text\)"
    with pytest.raises(EpochRefused, match=rf"^{message}: leave the table out with tables=$"):
        diff(ledger_conn, "a", "b")
    _assert_idle(ledger_conn)
    with pytest.raises(EpochRefused, match="differs"):
        diff(ledger_conn, "a", "b", tables=[(SCHEMA, "one"), (SCHEMA, "two")])


def test_diff_refuses_a_table_whose_key_column_changed_type_and_names_it(ledger_conn: Any) -> None:
    _installed_with_tables(
        ledger_conn,
        f"CREATE TABLE {SCHEMA}.kt (id int PRIMARY KEY, v text)",
        f"INSERT INTO {SCHEMA}.kt VALUES (1, 'x')",
    )
    register(ledger_conn, SCHEMA, "kt")
    snapshot(ledger_conn, "a")
    _execute(ledger_conn, f"ALTER TABLE {SCHEMA}.kt ALTER id TYPE text")
    snapshot(ledger_conn, "b")
    message = rf"the key of {SCHEMA}\.kt differs between epochs 'a' \(id integer\) and 'b' \(id text\)"
    with pytest.raises(EpochRefused, match=rf"^{message}: leave the table out with tables=$"):
        diff(ledger_conn, "a", "b")
    _assert_idle(ledger_conn)
    assert diff(ledger_conn, "a", "a").tables == ()


def test_diff_with_tables_leaves_out_the_table_whose_key_differs(ledger_conn: Any) -> None:
    _key_changed(ledger_conn)
    (table,) = diff(ledger_conn, "a", "b", tables=[(SCHEMA, "two")]).tables
    assert (table.table, table.added) == ("two", ({"b": "z", "a": 4},))


def test_diff_tables_narrows_collapses_duplicates_and_takes_any_collection(ledger_conn: Any) -> None:
    _installed_with_tables(ledger_conn, ONE, TWO, TWO_ROWS)
    register(ledger_conn, SCHEMA, "one")
    register(ledger_conn, SCHEMA, "two")
    snapshot(ledger_conn, "a")
    _execute(ledger_conn, f"INSERT INTO {SCHEMA}.one VALUES (1, 'x')", f"UPDATE {SCHEMA}.two SET c = 0 WHERE a = 2")
    snapshot(ledger_conn, "b")
    assert [t.table for t in diff(ledger_conn, "a", "b").tables] == ["one", "two"]
    for tables in ([(SCHEMA, "one")], ((SCHEMA, "one"), (SCHEMA, "one")), {(SCHEMA, "one")}):
        assert [t.table for t in diff(ledger_conn, "a", "b", tables=tables).tables] == ["one"]
    assert [t.table for t in diff(ledger_conn, "a", "b", tables=[(SCHEMA, "two"), (SCHEMA, "one")]).tables] == [
        "one",
        "two",
    ]
    assert diff(ledger_conn, "a", "a", tables=[(SCHEMA, "one")]).tables == ()


def test_diff_of_a_table_that_is_unchanged_is_left_out_even_when_named(ledger_conn: Any) -> None:
    _two_epochs(ledger_conn, [ONE, ONE_ROWS], ["one"])
    assert diff(ledger_conn, "a", "b", tables=[(SCHEMA, "one")]).tables == ()


def test_diff_refuses_a_named_table_that_neither_epoch_has(ledger_conn: Any) -> None:
    _two_epochs(ledger_conn, [ONE, ONE_ROWS], ["one"])
    for schema, table in ((SCHEMA, "missing"), ("other", "one"), (SCHEMA, "ONE")):
        with pytest.raises(EpochNotFound, match=rf"^neither epoch 'a' nor 'b' has table {schema}\.{table}$"):
            diff(ledger_conn, "a", "b", tables=[(SCHEMA, "one"), (schema, table)])
        _assert_idle(ledger_conn)


def test_diff_with_an_epoch_against_itself_has_no_differences(ledger_conn: Any) -> None:
    _one_changed(ledger_conn)
    result = diff(ledger_conn, "b", "b")
    assert result.tables == () and result.old == result.new


def test_diff_refuses_an_unknown_epoch(ledger_conn: Any) -> None:
    _two_epochs(ledger_conn, [ONE, ONE_ROWS], ["one"])
    for old, new, name in (("nope", "b", "nope"), ("a", "nope", "nope")):
        with pytest.raises(EpochNotFound, match=f"no epoch is named '{name}'"):
            diff(ledger_conn, old, new)
        _assert_idle(ledger_conn)


@pytest.mark.parametrize("deleted", ["a", "b"])
def test_diff_compares_the_rows_of_an_epoch_deleted_during_the_read(
    ledger_conn: Any, second_conn: Any, monkeypatch: pytest.MonkeyPatch, deleted: str
) -> None:
    _one_changed(ledger_conn)
    expected = diff(ledger_conn, "a", "b")
    ran = change_before(monkeypatch, epochs, epochs._SELECT_DIFF_SQL, lambda: delete(second_conn, [deleted]))
    assert diff(ledger_conn, "a", "b") == expected and expected.tables
    assert ran  # the epoch was deleted between finding both and comparing their rows


def test_diff_refuses_a_deleted_epoch(ledger_conn: Any) -> None:
    _two_epochs(ledger_conn, [ONE, ONE_ROWS], ["one"])
    (epoch_a,) = _query(ledger_conn, "SELECT epoch FROM caverns.epoch WHERE name = 'a'")[0]
    _execute(ledger_conn, INSERT_TOMBSTONE.replace(EPOCH_ID, str(epoch_a)))
    for old, new in (("a", "b"), ("b", "a")):
        with pytest.raises(EpochRefused, match=r"epoch 'a' was deleted at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC$"):
            diff(ledger_conn, old, new)
        _assert_idle(ledger_conn)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("", "b"), "epoch name is empty"),
        (("a", " b"), "surrounding whitespace"),
        ((None, "b"), "epoch name None is not a string"),
        (("a", 3), "epoch name 3 is not a string"),
    ],
)
def test_diff_refuses_bad_epoch_names_before_asking_the_database(
    ledger_conn: Any, arguments: tuple[Any, ...], message: str
) -> None:
    with pytest.raises(ChangesetError, match=message):
        diff(ledger_conn, *arguments)
    _assert_idle(ledger_conn)


@pytest.mark.parametrize(
    ("tables", "message"),
    [
        ("nozdormu_test.one", "collection of .schema, table. pairs, not 'nozdormu_test.one'"),
        (5, "collection of .schema, table. pairs, not 5"),
        ([], "tables is empty"),
        ((), "tables is empty"),
        ([None], r"table None is not a \(schema, table\) pair"),
        (["ab"], r"table 'ab' is not a \(schema, table\) pair"),
        ([("s",)], r"is not a \(schema, table\) pair"),
        ([("s", "t", "u")], r"is not a \(schema, table\) pair"),
        ([["s", "t"]], r"is not a \(schema, table\) pair"),
        ([(None, "t")], "schema None is not a string"),
        ([("s", 3)], "table 3 is not a string"),
        ([("s", "")], "table is empty"),
        ([("", "t")], "schema is empty"),
    ],
)
def test_diff_refuses_bad_tables_before_asking_the_database(ledger_conn: Any, tables: Any, message: str) -> None:
    with pytest.raises(ChangesetError, match=message):
        diff(ledger_conn, "a", "b", tables=tables)
    _assert_idle(ledger_conn)


def test_diff_writes_nothing_and_ends_its_transaction(ledger_conn: Any) -> None:
    _one_changed(ledger_conn)
    before = [_query(ledger_conn, f"SELECT count(*) FROM caverns.{t}") for t in EPOCH_TABLES]
    diff(ledger_conn, "a", "b")
    assert [_query(ledger_conn, f"SELECT count(*) FROM caverns.{t}") for t in EPOCH_TABLES] == before
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    _assert_idle(ledger_conn)


# --- delete ---------------------------------------------------------------------------------

ROW_COUNTS = "SELECT epoch, count(*) FROM caverns.epoch_row GROUP BY epoch ORDER BY epoch"


def _three_epochs(conn: Any) -> list[Epoch]:
    """`one` holding three rows, snapshotted as a, b and c (each with its own rows)."""
    _installed_with_tables(conn, ONE, ONE_ROWS)
    register(conn, SCHEMA, "one")
    return [snapshot(conn, name) for name in ("a", "b", "c")]


def test_delete_writes_the_tombstone_removes_only_its_rows_and_keeps_the_catalog(ledger_conn: Any) -> None:
    a, b, c = _three_epochs(ledger_conn)
    (deleted,) = delete(ledger_conn, ["b"])
    assert deleted.name == "b"
    assert deleted.deleted_at is not None
    assert deleted.tables == b.tables
    assert replace(deleted, deleted_at=None) == b
    assert _query(ledger_conn, "SELECT epoch, caverns_version FROM caverns.epoch_deletion") == [(b.epoch, __version__)]
    assert _query(ledger_conn, ROW_COUNTS) == [(a.epoch, 3), (c.epoch, 3)]
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch") == [(3,)]
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_source") == [(3,)]
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    _assert_idle(ledger_conn)
    assert [(e.name, e.deleted_at is not None) for e in catalog(ledger_conn)] == [
        ("c", False),
        ("b", True),
        ("a", False),
    ]


def test_a_deleted_epoch_is_refused_by_as_of_and_diff_and_its_name_stays_taken(ledger_conn: Any) -> None:
    _three_epochs(ledger_conn)
    delete(ledger_conn, ["b"])
    with pytest.raises(EpochRefused, match="epoch 'b' was deleted at"):
        as_of(ledger_conn, "b", SCHEMA, "one")
    with pytest.raises(EpochRefused, match="epoch 'b' was deleted at"):
        diff(ledger_conn, "a", "b")
    with pytest.raises(EpochRefused, match="is taken"):
        snapshot(ledger_conn, "b")
    assert as_of(ledger_conn, "a", SCHEMA, "one").rows != ()


def test_delete_takes_several_names_and_returns_them_newest_first(
    ledger_conn: Any, caplog: pytest.LogCaptureFixture
) -> None:
    a, b, c = _three_epochs(ledger_conn)
    with caplog.at_level(logging.INFO, logger=epochs.__name__):
        deleted = delete(ledger_conn, ("a", "c", "a"))
    assert [e.name for e in deleted] == ["c", "a"]
    assert all(e.deleted_at is not None for e in deleted)
    assert [r.getMessage() for r in caplog.records] == [
        "deleted epoch c: 3 rows in 1 tables",
        "deleted epoch a: 3 rows in 1 tables",
    ]
    assert _query(ledger_conn, ROW_COUNTS) == [(b.epoch, 3)]
    assert a.epoch < b.epoch < c.epoch


@pytest.mark.parametrize("bad", ["nope", "c"])
def test_delete_with_a_bad_name_among_good_ones_deletes_nothing(ledger_conn: Any, bad: str) -> None:
    _three_epochs(ledger_conn)
    delete(ledger_conn, ["c"])
    kept = _query(ledger_conn, ROW_COUNTS)
    error = EpochNotFound if bad == "nope" else EpochRefused
    with pytest.raises(error, match=bad):
        delete(ledger_conn, ["a", bad])
    assert _query(ledger_conn, ROW_COUNTS) == kept
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_deletion") == [(1,)]
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    _assert_idle(ledger_conn)


@pytest.mark.parametrize(
    ("names", "message"),
    [
        ("a", "not the string 'a'"),
        (None, "not None"),
        ([], "names is empty"),
        (["a", ""], "epoch name is empty"),
        (["a", " b"], "surrounding whitespace"),
        (["a", 3], "epoch name 3 is not a string"),
    ],
)
def test_delete_refuses_bad_names_and_deletes_nothing(ledger_conn: Any, names: Any, message: str) -> None:
    with pytest.raises(ChangesetError, match=message):  # refused before the database is asked
        delete(ledger_conn, names)
    _assert_idle(ledger_conn)
    _three_epochs(ledger_conn)
    kept = _query(ledger_conn, ROW_COUNTS)
    with pytest.raises(ChangesetError, match=message):
        delete(ledger_conn, names)
    assert _query(ledger_conn, ROW_COUNTS) == kept
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_deletion") == [(0,)]


def test_delete_refuses_a_direct_delete_of_another_epochs_rows_afterwards(ledger_conn: Any) -> None:
    a, _, _ = _three_epochs(ledger_conn)
    delete(ledger_conn, ["b"])
    _refused(ledger_conn, f"DELETE FROM caverns.epoch_row WHERE epoch = {a.epoch}", "keeps an epoch's rows")
    assert _query(ledger_conn, f"SELECT count(*) FROM caverns.epoch_row WHERE epoch = {a.epoch}") == [(3,)]


def test_delete_dry_run_returns_the_epochs_newest_first_and_writes_nothing(ledger_conn: Any) -> None:
    a, b, c = _three_epochs(ledger_conn)
    before = _query(ledger_conn, ROW_COUNTS)
    assert delete(ledger_conn, ("a", "c", "a"), dry_run=True) == [c, a]
    assert _query(ledger_conn, ROW_COUNTS) == before == [(a.epoch, 3), (b.epoch, 3), (c.epoch, 3)]
    assert _query(ledger_conn, "SELECT count(*) FROM caverns.epoch_deletion") == [(0,)]
    assert _query(ledger_conn, ADVISORY_LOCKS) == [(0,)]
    _assert_idle(ledger_conn)
    assert [e.deleted_at for e in catalog(ledger_conn)] == [None, None, None]


def test_delete_dry_run_logs_nothing(ledger_conn: Any, caplog: pytest.LogCaptureFixture) -> None:
    _three_epochs(ledger_conn)
    with caplog.at_level(logging.INFO, logger=epochs.__name__):
        delete(ledger_conn, ["a"], dry_run=True)
    assert caplog.records == []


def test_delete_dry_run_refuses_what_delete_refuses(ledger_conn: Any) -> None:
    _three_epochs(ledger_conn)
    delete(ledger_conn, ["c"])
    cases: list[tuple[Any, type[Exception], str]] = [
        (["a", "nope"], EpochNotFound, "no epoch is named 'nope'"),
        (["a", "c"], EpochRefused, "epoch 'c' was deleted at"),
        ("a", ChangesetError, "not the string 'a'"),
        (None, ChangesetError, "not None"),
        ([], ChangesetError, "names is empty"),
        (["a", " b"], ChangesetError, "surrounding whitespace"),
    ]
    for names, error, message in cases:
        with pytest.raises(error, match=message):
            delete(ledger_conn, names, dry_run=True)
        _assert_idle(ledger_conn)
    assert [e.deleted_at is not None for e in catalog(ledger_conn)] == [True, False, False]


def test_delete_dry_run_does_not_wait_for_the_lock(ledger_conn: Any, second_conn: Any) -> None:
    _three_epochs(ledger_conn)
    with second_conn.cursor() as cursor:
        _connection.lock(cursor)
    result: dict[str, Any] = {}

    def run() -> None:
        try:
            result["plan"] = delete(ledger_conn, ["a"], dry_run=True)
        except BaseException as error:  # reported by the assertions below
            result["error"] = error

    runner = threading.Thread(target=run, daemon=True)
    runner.start()
    try:
        runner.join(WAIT_SECONDS)
    finally:
        second_conn.rollback()
    assert not runner.is_alive()
    assert "error" not in result, result
    assert [e.name for e in result["plan"]] == ["a"]


def test_delete_waits_for_the_lock_and_deletes_after_the_holder_commits(
    ledger_conn: Any, second_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = watch_refused_lock_tries(monkeypatch)
    _three_epochs(ledger_conn)
    with second_conn.cursor() as cursor:
        _connection.lock(cursor)
    result: dict[str, Any] = {}

    def run() -> None:
        try:
            result["deleted"] = delete(ledger_conn, ["a"])
        except BaseException as error:  # reported by the assertions below
            result["error"] = error

    runner = threading.Thread(target=run, daemon=True)
    runner.start()
    try:
        wait_for_a_refused_try(refused)
        with second_conn.cursor() as cursor:  # nothing is deleted while the other runner holds the lock
            cursor.execute("SELECT count(*) FROM caverns.epoch_deletion")
            assert cursor.fetchone() == (0,)
    finally:
        second_conn.rollback()  # releases the lock
        runner.join(WAIT_SECONDS)
    assert not runner.is_alive()
    assert "error" not in result, result
    assert [e.name for e in result["deleted"]] == ["a"]
