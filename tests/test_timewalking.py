"""Timewalking against PostgreSQL, once per driver: the replay from the baseline's dump into a scratch database, its
refusals before the scratch database is touched, its failures, and `record_dump`."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from caverns_of_time import _connection, _dump, _fingerprint, infinite, nozdormu, timewalking
from caverns_of_time.errors import (
    BaselineRefused,
    CavernsError,
    ChangesetError,
    LedgerNotInstalled,
    StepFailed,
    TimewalkFailed,
    TimewalkRefused,
    VersionNotFound,
)
from caverns_of_time.infinite import Difference
from caverns_of_time.nozdormu import Changeset, Step, apply, baseline, history, install, own_changeset
from caverns_of_time.timewalking import ArchivedStep, Replayed, Skipped, Timewalk, record_dump, show, timewalk
from tests.conftest import (
    BASE,
    DUMP,
    LATER,
    NO_TRANSACTION,
    RUNNER_GRANTS,
    SOURCE_SQL,
    change_before,
    execute,
    query,
    record_row,
    throwaway_roles,
    timeline,
    write_dump,
)

COLUMNS_SQL = (
    "SELECT column_name::text FROM information_schema.columns"
    " WHERE table_schema = 'nozdormu_test' AND table_name = %s ORDER BY ordinal_position"
)
RELATIONS_SQL = (
    "SELECT relname::text FROM pg_class WHERE relnamespace = to_regnamespace('nozdormu_test')"
    " AND relkind IN ('r', 'i') ORDER BY 1"
)
VALID_INDEX_SQL = "SELECT indisvalid FROM pg_index WHERE indexrelid = %s::regclass"
SCHEMA_EXISTS_SQL = "SELECT to_regnamespace('nozdormu_test') IS NOT NULL"
STORED_DUMPS_SQL = "SELECT version, dump, checksum FROM caverns.schema_dump ORDER BY version"
LEDGER_COUNT_SQL = "SELECT count(*) FROM caverns.ledger"
ARCHIVE_COUNT_SQL = "SELECT count(*) FROM caverns.step_archive"


def _setting(conn: Any, name: str) -> str:
    return str(query(conn, "SELECT current_setting(%s)", (name,))[0][0])


# --- the comparison with the recorded fingerprint ----------------------------------------------


def test_a_clean_timewalk_matches_the_fingerprint_recorded_at_the_version(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    base, versions = timeline(ledger_conn, tmp_path)

    result = timewalk(ledger_conn, scratch_conn, versions[-1])

    assert (result.fingerprint_version, result.differences) == (versions[-1], ())


def test_a_timewalk_to_the_baseline_matches_its_fingerprint(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    base, _ = timeline(ledger_conn, tmp_path)

    result = timewalk(ledger_conn, scratch_conn, base)

    assert (result.fingerprint_version, result.differences) == (base, ())


def test_a_version_without_a_fingerprint_compares_nothing(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    _, versions = timeline(ledger_conn, tmp_path)  # only the last row of a run records a fingerprint

    result = timewalk(ledger_conn, scratch_conn, versions[0])

    assert (result.fingerprint_version, result.differences) == (None, ())


def test_a_change_made_outside_the_timeline_shows_as_a_difference(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    timeline(ledger_conn, tmp_path)
    execute(ledger_conn, "ALTER TABLE nozdormu_test.users ADD COLUMN nickname text")
    more = Changeset("app_more", [Step("more", "CREATE TABLE nozdormu_test.more (id integer)")])
    (entry,) = apply(ledger_conn, more, on_drift="warn")  # the fingerprint it records absorbs the drift

    result = timewalk(ledger_conn, scratch_conn, entry.version)

    assert result.fingerprint_version == entry.version
    assert result.differences == (Difference("column", "nozdormu_test.users.nickname", "removed"),)


def test_a_recorded_schema_the_rebuild_lacks_shows_its_objects_as_removed(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    install(ledger_conn)
    execute(ledger_conn, SOURCE_SQL)
    schemaless = "SELECT pg_catalog.set_config('search_path', '', false);\n"  # a dump that lacks nozdormu_test
    entry = baseline(ledger_conn, BASE, dump=write_dump(tmp_path, schemaless))

    result = timewalk(ledger_conn, scratch_conn, entry.version)

    assert result.fingerprint_version == entry.version
    assert [(d.kind, d.name, d.change) for d in result.differences] == [
        ("table", "nozdormu_test.users", "removed"),
        ("column", "nozdormu_test.users.id", "removed"),
        ("column", "nozdormu_test.users.name", "removed"),
        ("index", "nozdormu_test.users_pkey", "removed"),
        ("constraint", "nozdormu_test.users.users_pkey", "removed"),
    ]


# --- the replay ----------------------------------------------------------------------------


def test_a_timewalk_to_the_latest_version_rebuilds_every_table(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    base, versions = timeline(ledger_conn, tmp_path)
    ledgers = query(ledger_conn, LEDGER_COUNT_SQL)
    stored = query(ledger_conn, STORED_DUMPS_SQL)

    result = timewalk(ledger_conn, scratch_conn, versions[-1])

    assert isinstance(result, Timewalk)
    assert (result.version, result.dump_version) == (versions[-1], base)
    assert [(r.entry.version, r.entry.label, r.source) for r in result.replayed] == [
        (versions[0], "email", "archive"),
        (versions[1], "orders", "archive"),
        (versions[2], "orders_idx", "archive"),
    ]
    assert result.skipped == ()
    assert query(scratch_conn, COLUMNS_SQL, ("users",)) == [("id",), ("name",), ("email",)]
    assert query(scratch_conn, RELATIONS_SQL) == [
        ("orders",), ("orders_by_total",), ("orders_pkey",), ("users",), ("users_pkey",)
    ]  # fmt: skip
    assert query(scratch_conn, VALID_INDEX_SQL, ("nozdormu_test.orders_by_total",)) == [(True,)]
    assert query(ledger_conn, LEDGER_COUNT_SQL) == ledgers  # the source is never written
    assert query(ledger_conn, STORED_DUMPS_SQL) == stored


def test_a_timewalk_to_an_intermediate_version_stops_there(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    base, versions = timeline(ledger_conn, tmp_path)

    result = timewalk(ledger_conn, scratch_conn, versions[0])

    assert [r.entry.label for r in result.replayed] == ["email"]
    assert query(scratch_conn, COLUMNS_SQL, ("users",)) == [("id",), ("name",), ("email",)]
    assert query(scratch_conn, COLUMNS_SQL, ("orders",)) == []


def test_a_timewalk_to_the_baseline_restores_the_dump_alone(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    base, _ = timeline(ledger_conn, tmp_path)

    result = timewalk(ledger_conn, scratch_conn, base)

    assert (result.dump_version, result.replayed, result.skipped) == (base, (), ())
    assert query(scratch_conn, COLUMNS_SQL, ("users",)) == [("id",), ("name",)]


def test_failed_accepted_and_own_rows_are_skipped_and_listed(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    base, versions = timeline(ledger_conn, tmp_path)
    with pytest.raises(StepFailed):
        apply(
            ledger_conn,
            Changeset(
                "app_failed",
                [
                    Step(
                        "boom",
                        "CREATE TABLE nozdormu_test.boom (id integer); CREATE TABLE nozdormu_test.boom (id integer)",
                    )
                ],
            ),
        )
    apply(ledger_conn, Changeset("app_legacy", [Step("legacy", "SELECT 1", check="SELECT true")]), accept=["legacy"])
    own = record_row(ledger_conn, Step("later_own", "SELECT 'a later release'"), changeset="caverns")
    last = record_row(ledger_conn, Step("last", "SELECT 'last'"))
    supplied = Changeset("app_later", [Step("last", "SELECT 'last'")])

    result = timewalk(ledger_conn, scratch_conn, last, changesets=[supplied])

    assert [(s.entry.label, s.reason) for s in result.skipped] == [
        ("boom", "failed"),
        ("legacy", "accepted"),
        ("later_own", "caverns"),
    ]
    assert all(isinstance(s, Skipped) for s in result.skipped)
    assert own in [s.entry.version for s in result.skipped]
    assert [(r.entry.label, r.source) for r in result.replayed] == [
        ("email", "archive"),
        ("orders", "archive"),
        ("orders_idx", "archive"),
        ("last", "changeset"),
    ]
    assert all(isinstance(r, Replayed) for r in result.replayed)
    assert versions[0] in [r.entry.version for r in result.replayed]


def test_the_constants_are_the_documented_strings() -> None:
    assert (timewalking.SOURCE_ARCHIVE, timewalking.SOURCE_CHANGESET) == ("archive", "changeset")
    assert (timewalking.SKIPPED_FAILED, timewalking.SKIPPED_ACCEPTED, timewalking.SKIPPED_CAVERNS) == (
        "failed",
        "accepted",
        "caverns",
    )


def test_a_step_missing_from_the_archive_replays_from_a_supplied_changeset(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    timeline(ledger_conn, tmp_path)
    old = Step("manual", "CREATE TABLE nozdormu_test.manual (id integer)")
    version = record_row(ledger_conn, old)

    result = timewalk(ledger_conn, scratch_conn, version, changesets=(Changeset("app_later", [old]),))

    assert [(r.entry.label, r.source) for r in result.replayed][-1] == ("manual", "changeset")
    assert query(scratch_conn, COLUMNS_SQL, ("manual",)) == [("id",)]


def test_a_step_missing_from_the_archive_is_refused_without_its_changeset(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    timeline(ledger_conn, tmp_path)
    old = Step("manual", "CREATE TABLE nozdormu_test.manual (id integer)")
    version = record_row(ledger_conn, old)

    with pytest.raises(TimewalkRefused) as refused:
        timewalk(ledger_conn, scratch_conn, version)

    assert refused.value.reasons == (
        f"version {version} (changeset 'app_later', step 'manual') has no archived SQL: supply its changeset",
    )
    assert "supply its changeset" in str(refused.value)
    assert query(scratch_conn, SCHEMA_EXISTS_SQL) == [(False,)]  # the scratch database was not touched


def test_a_changeset_supplied_by_another_checksum_does_not_replay_the_row(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    timeline(ledger_conn, tmp_path)
    version = record_row(ledger_conn, Step("manual", "SELECT 1"))
    edited = Changeset("app_later", [Step("manual", "SELECT 2")])

    with pytest.raises(TimewalkRefused, match="no archived SQL"):
        timewalk(ledger_conn, scratch_conn, version, changesets=[edited])


def test_the_archive_wins_over_a_supplied_changeset(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    _, versions = timeline(ledger_conn, tmp_path)

    result = timewalk(ledger_conn, scratch_conn, versions[0], changesets=[LATER])

    assert [r.source for r in result.replayed] == ["archive"]


def test_the_dump_changes_to_the_session_are_put_back(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    plain = Step("plain", "CREATE TABLE tw_plain (id integer)")  # unqualified: lands where the scratch search_path says
    version = record_row(ledger_conn, plain)
    before = {name: _setting(scratch_conn, name) for name in ("search_path", "check_function_bodies")}

    timewalk(ledger_conn, scratch_conn, version, changesets=[Changeset("app_later", [plain])])

    assert {name: _setting(scratch_conn, name) for name in before} == before
    assert before["check_function_bodies"] == "on"  # the dump sets it off
    assert query(scratch_conn, "SELECT to_regclass('public.tw_plain') IS NOT NULL") == [(True,)]


def test_each_replayed_step_is_logged(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    with caplog.at_level(logging.INFO, logger="caverns_of_time.timewalking"):
        timewalk(ledger_conn, scratch_conn, versions[1])
    assert f"replayed step email of changeset app_later: ledger version {versions[0]} (from the archive)" in caplog.text
    assert "replayed step orders" in caplog.text


def test_a_temporary_table_in_the_scratch_session_is_not_an_object(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    execute(scratch_conn, "CREATE TEMP TABLE tw_temp (id integer)")

    assert timewalk(ledger_conn, scratch_conn, versions[0]).version == versions[0]


def test_the_source_is_read_in_one_read_only_repeatable_read_transaction(ledger_conn: Any) -> None:
    with _connection.read_only(ledger_conn, repeatable_read=True) as cursor:
        cursor.execute("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")
        assert cursor.fetchone() == ("repeatable read", "on")
    with _connection.read_only(ledger_conn) as cursor:
        cursor.execute("SELECT current_setting('transaction_isolation')")
        assert cursor.fetchone() == ("read committed",)


def test_timewalk_reads_the_source_and_compares_the_rebuild_under_repeatable_read(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    calls: list[tuple[Any, dict[str, Any]]] = []
    real = timewalking.read_only

    @contextmanager
    def spy(connection: Any, **kwargs: Any) -> Iterator[Any]:
        calls.append((connection, kwargs))
        with real(connection, **kwargs) as cursor:
            yield cursor

    monkeypatch.setattr(timewalking, "read_only", spy)

    timewalk(ledger_conn, scratch_conn, versions[-1])

    assert [kwargs for connection, kwargs in calls if connection is ledger_conn] == [{"repeatable_read": True}]
    assert [kwargs for connection, kwargs in calls if connection is scratch_conn] == [
        {},  # the refusals
        {"repeatable_read": True},  # the comparison
    ]


# --- the refusals --------------------------------------------------------------------------


def test_a_baseline_without_a_dump_is_refused(ledger_conn: Any, scratch_conn: Any) -> None:
    install(ledger_conn)
    entry = baseline(ledger_conn, BASE)

    with pytest.raises(TimewalkRefused) as refused:
        timewalk(ledger_conn, scratch_conn, entry.version)

    assert refused.value.reasons == (
        f"no schema dump at or before version {entry.version} (baseline with dump=, or record_dump)",
    )


def test_a_row_inside_a_baseline_run_is_refused_naming_the_last_row(ledger_conn: Any, scratch_conn: Any) -> None:
    install(ledger_conn)
    run = Changeset("app_run", [Step("a", "SELECT 1"), Step("b", "SELECT 2"), Step("c", "SELECT 3")])
    baseline(ledger_conn, run)
    first, middle, last = (entry.version for entry in reversed(history(ledger_conn, changeset=run.name)))

    for inside in (first, middle):
        with pytest.raises(TimewalkRefused) as refused:
            timewalk(ledger_conn, scratch_conn, inside)
        assert refused.value.reasons == (
            f"version {inside} is inside a baseline run: only its last row ({last}) can be rebuilt",
        )
    with pytest.raises(TimewalkRefused) as refused:
        timewalk(ledger_conn, scratch_conn, last)
    assert refused.value.reasons == (
        f"no schema dump at or before version {last} (baseline with dump=, or record_dump)",
    )


def test_a_row_inside_a_dumpless_baseline_run_is_refused_even_after_another_changesets_dump(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    timeline(ledger_conn, tmp_path)
    run = Changeset("other_run", [Step("a", "SELECT 1"), Step("b", "SELECT 2"), Step("c", "SELECT 3")])
    baseline(ledger_conn, run)
    _, middle, last = (entry.version for entry in reversed(history(ledger_conn, changeset=run.name)))

    with pytest.raises(TimewalkRefused) as refused:
        timewalk(ledger_conn, scratch_conn, middle)

    assert refused.value.reasons == (
        f"version {middle} is inside a baseline run: only its last row ({last}) can be rebuilt",
    )


def test_a_version_before_the_dump_is_refused(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    timeline(ledger_conn, tmp_path)
    with pytest.raises(TimewalkRefused, match="no schema dump at or before version 1 "):
        timewalk(ledger_conn, scratch_conn, 1)


def test_a_baseline_row_after_the_dump_without_a_dump_of_its_own_is_refused_then_attached(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    base, _ = timeline(ledger_conn, tmp_path)
    second = baseline(ledger_conn, Changeset("other", [Step("o", "SELECT 1")]))

    with pytest.raises(TimewalkRefused) as refused:
        timewalk(ledger_conn, scratch_conn, second.version)
    assert refused.value.reasons == (
        f"version {second.version} is a baseline row after the dump at version {base} without a dump of its own",
    )

    record_dump(ledger_conn, second.version, write_dump(tmp_path))
    assert timewalk(ledger_conn, scratch_conn, second.version).dump_version == second.version


def test_a_scratch_database_that_is_the_source_is_refused(ledger_conn: Any, second_conn: Any, tmp_path: Path) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    ledgers = query(ledger_conn, LEDGER_COUNT_SQL)

    with pytest.raises(TimewalkRefused, match="the scratch database is the source database"):
        timewalk(ledger_conn, second_conn, versions[0])

    assert query(ledger_conn, LEDGER_COUNT_SQL) == ledgers
    assert query(ledger_conn, COLUMNS_SQL, ("users",)) == [("id",), ("name",), ("email",)]  # the source is as it was


@pytest.mark.parametrize(
    ("setup", "found"),
    [
        ("CREATE SCHEMA tw_stranger", "the schemas tw_stranger"),
        ("CREATE TABLE public.tw_t (id integer PRIMARY KEY)", "2 relations in public"),
        ("CREATE FUNCTION public.tw_f() RETURNS integer LANGUAGE sql AS 'SELECT 1'", "1 routine in public"),
        ("CREATE TYPE public.tw_mood AS ENUM ('ok')", "1 type in public"),
        ("CREATE SEQUENCE public.tw_seq", "1 relation in public"),
        ("CREATE EXTENSION pgcrypto", "the extensions pgcrypto"),
        (
            "CREATE OPERATOR public.=== (LEFTARG = integer, RIGHTARG = integer, FUNCTION = int4eq)",
            "1 operator in public",
        ),
        ("CREATE COLLATION public.tw_coll (PROVIDER = libc, LOCALE = 'C')", "1 collation in public"),
        (
            "CREATE COLLATION public.tw_c1 (PROVIDER = libc, LOCALE = 'C');"
            " CREATE COLLATION public.tw_c2 (PROVIDER = libc, LOCALE = 'C')",
            "2 collations in public",
        ),
        ("CREATE OPERATOR FAMILY public.tw_fam USING btree", "1 operator family in public"),
        ("CREATE CAST (money AS bigint) WITHOUT FUNCTION", "the casts money to bigint"),
        ("CREATE ACCESS METHOD tw_am TYPE TABLE HANDLER heap_tableam_handler", "the access methods tw_am"),
        ("CREATE LANGUAGE tw_lang HANDLER plpgsql_call_handler", "the procedural languages tw_lang"),
        ("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO PUBLIC", "the default privileges for "),
        ("CREATE TEXT SEARCH CONFIGURATION public.tw_cfg (COPY = pg_catalog.simple)", "1 text search configuration"),
        ("CREATE PUBLICATION tw_pub", "the publications tw_pub"),
        ("CREATE FOREIGN DATA WRAPPER tw_fdw", "the foreign data wrappers tw_fdw"),
    ],
)
def test_a_scratch_database_that_is_not_empty_is_refused_and_untouched(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path, setup: str, found: str
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    execute(scratch_conn, setup)

    with pytest.raises(TimewalkRefused) as refused:
        timewalk(ledger_conn, scratch_conn, versions[-1])

    assert len(refused.value.reasons) == 1
    assert refused.value.reasons[0].startswith("the scratch database is not empty: it holds ")
    assert found in refused.value.reasons[0]
    assert query(scratch_conn, SCHEMA_EXISTS_SQL) == [(False,)]


def test_every_refusal_is_collected_into_one(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    base, _ = timeline(ledger_conn, tmp_path)
    second = baseline(ledger_conn, Changeset("other", [Step("o", "SELECT 1")]))
    gone = record_row(ledger_conn, Step("gone", "SELECT 2"))
    execute(scratch_conn, "CREATE SCHEMA tw_stranger")

    with pytest.raises(TimewalkRefused) as refused:
        timewalk(ledger_conn, scratch_conn, gone)

    reasons = refused.value.reasons
    assert len(reasons) == 3
    assert f"version {second.version} is a baseline row after the dump at version {base}" in reasons[0]
    assert f"version {gone} (changeset 'app_later', step 'gone')" in reasons[1]
    assert reasons[2].startswith("the scratch database is not empty")
    assert all(reason in str(refused.value) for reason in reasons)


def test_an_unknown_version_is_not_found(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    timeline(ledger_conn, tmp_path)
    with pytest.raises(VersionNotFound) as missing:
        timewalk(ledger_conn, scratch_conn, 1_000_000)
    assert missing.value.version == 1_000_000
    assert "1000000" in str(missing.value)


def test_a_timewalk_before_install_is_refused(ledger_conn: Any, scratch_conn: Any) -> None:
    with pytest.raises(LedgerNotInstalled, match="call install"):
        timewalk(ledger_conn, scratch_conn, 1)


@pytest.mark.parametrize("operation", ["timewalk", "show", "record_dump"])
def test_an_install_of_the_previous_release_is_not_installed_for_every_function(
    ledger_conn: Any,
    scratch_conn: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    with monkeypatch.context() as earlier:  # the previous release: seven own steps, no archive and no schema dump
        earlier.setattr(nozdormu, "_OWN_CHANGESET", Changeset("caverns", nozdormu._OWN_CHANGESET.steps[:7]))
        install(ledger_conn)
    calls: dict[str, Callable[[], object]] = {
        "timewalk": lambda: timewalk(ledger_conn, scratch_conn, 1),
        "show": lambda: show(ledger_conn, 1),
        "record_dump": lambda: record_dump(ledger_conn, 1, write_dump(tmp_path)),
    }

    with pytest.raises(LedgerNotInstalled, match="call install"):
        calls[operation]()


# --- the failures --------------------------------------------------------------------------


def test_a_failing_step_names_its_version_and_label_and_keeps_the_earlier_steps(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    bad = Step("bad", "SELECT 1 / 0")
    version = record_row(ledger_conn, bad)

    with pytest.raises(TimewalkFailed) as failed:
        timewalk(ledger_conn, scratch_conn, version, changesets=[Changeset("app_later", [bad])])

    assert (failed.value.version, failed.value.label) == (version, "bad")
    assert "22012: division by zero" in str(failed.value)
    assert "left as it is" in str(failed.value)
    assert failed.value.__cause__ is not None
    assert query(scratch_conn, COLUMNS_SQL, ("orders",)) == [("id",), ("total",)]  # the steps before it stand


def test_a_failing_step_outside_a_transaction_restores_autocommit(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    timeline(ledger_conn, tmp_path)
    bad = Step("bad_index", f"{NO_TRANSACTION}\nCREATE INDEX CONCURRENTLY tw_idx ON nozdormu_test.nowhere (id)")
    version = record_row(ledger_conn, bad)

    with pytest.raises(TimewalkFailed) as failed:
        timewalk(ledger_conn, scratch_conn, version, changesets=[Changeset("app_later", [bad])])

    assert failed.value.label == "bad_index"
    assert scratch_conn.autocommit is False
    assert query(scratch_conn, "SELECT 1") == [(1,)]


def test_a_failing_dump_is_rolled_back_and_named(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    install(ledger_conn)
    entry = baseline(ledger_conn, BASE, dump=write_dump(tmp_path, "CREATE SCHEMA nozdormu_test;\nSELECT 1 / 0;\n"))

    with pytest.raises(TimewalkFailed) as failed:
        timewalk(ledger_conn, scratch_conn, entry.version)

    assert (failed.value.version, failed.value.label) == (entry.version, "schema dump")
    assert query(scratch_conn, SCHEMA_EXISTS_SQL) == [(False,)]
    assert query(scratch_conn, "SELECT 1") == [(1,)]


@pytest.mark.parametrize("creator", ["schema dump", "public"], ids=["dump", "step"])
def test_creating_public_needs_it_dropped_from_the_scratch_database(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path, creator: str
) -> None:
    install(ledger_conn)
    execute(ledger_conn, SOURCE_SQL)
    create = "CREATE SCHEMA public"  # in a dump, what `pg_dump --schema=public` writes
    text = f"{DUMP}{create};\n" if creator == "schema dump" else DUMP
    version = baseline(ledger_conn, BASE, dump=write_dump(tmp_path, text)).version
    supplied = []
    if creator == "public":  # a row written by hand: the source that ran it had no `public`, this one keeps its own
        version = record_row(ledger_conn, Step(creator, create))
        supplied = [Changeset("app_later", [Step(creator, create)])]

    with pytest.raises(TimewalkFailed) as failed:
        timewalk(ledger_conn, scratch_conn, version, changesets=supplied)

    assert (failed.value.version, failed.value.label) == (version, creator)
    assert failed.value.reason.startswith("42P06")

    execute(scratch_conn, "DROP SCHEMA IF EXISTS nozdormu_test CASCADE; DROP SCHEMA public")  # empty, without `public`
    result = timewalk(ledger_conn, scratch_conn, version, changesets=supplied)

    assert result.differences == ()
    assert query(scratch_conn, "SELECT to_regnamespace('public') IS NOT NULL") == [(True,)]


class _LostConnection(Exception):
    """A driver error of the connection exception class: it carries a SQLSTATE, but not of a statement."""

    sqlstate = "08006"


class _ServerShutdown(Exception):
    """A driver error of operator intervention (class 57P): the backend was terminated or the server restarted."""

    pgcode = "57P01"


class _ClosedConnection:
    """The scratch connection as a driver reports it once the error has closed it: `closed` true, all else delegated."""

    closed = True

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


class _CursorThatFails:
    """A cursor whose `execute` raises *error* for a statement that holds *marker*; the rest runs on the real one."""

    def __init__(self, cursor: Any, marker: str, error: Exception) -> None:
        self._cursor, self._marker, self._error = cursor, marker, error

    def execute(self, query: str, params: Any = None) -> object:
        if self._marker in query:
            raise self._error
        return self._cursor.execute(query, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class _SyntaxErrorOnAClosedConnection(Exception):
    """An error with a statement's SQLSTATE, raised on a connection that is closed by then."""

    sqlstate = "42601"


@pytest.mark.parametrize(
    ("error", "closed"),
    [
        (OSError("the socket is gone"), False),
        (_LostConnection("the server closed the connection"), False),
        (_ServerShutdown("terminating connection due to administrator command"), False),
        (_SyntaxErrorOnAClosedConnection("the connection is closed"), True),
    ],
)
@pytest.mark.parametrize(("marker", "label"), [("ADD COLUMN email", "step"), ("CREATE SCHEMA nozdormu_test", "dump")])
def test_an_error_that_is_not_a_statements_propagates_and_is_not_a_timewalk_failure(
    ledger_conn: Any,
    scratch_conn: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    closed: bool,
    marker: str,
    label: str,
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    real = timewalking.transaction
    scratch = _ClosedConnection(scratch_conn) if closed else scratch_conn

    @contextmanager
    def failing(connection: Any, **kwargs: Any) -> Iterator[Any]:
        with real(connection, **kwargs) as cursor:
            yield _CursorThatFails(cursor, marker, error)

    monkeypatch.setattr(timewalking, "transaction", failing)

    with pytest.raises(type(error)) as raised:
        timewalk(ledger_conn, scratch, versions[-1])

    assert raised.value is error, label
    assert not isinstance(raised.value, TimewalkFailed)


def test_a_backend_terminated_mid_run_propagates_and_is_not_a_timewalk_failure(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    kill = Step("kill", "SELECT pg_terminate_backend(pg_backend_pid())")
    version = record_row(ledger_conn, kill)

    with pytest.raises(Exception) as raised:  # noqa: PT011 - the class is the driver's: only what it is not matters
        timewalk(ledger_conn, scratch_conn, version, changesets=[Changeset("app_later", [kill])])

    assert not isinstance(raised.value, CavernsError)
    assert versions[-1] < version
    assert scratch_conn.closed  # a bool for psycopg 3, an int for psycopg2


# --- the arguments -------------------------------------------------------------------------


@pytest.mark.parametrize("version", [0, -1, True, False, "1", 1.0, None])
def test_a_version_that_is_not_a_positive_integer_is_refused(ledger_conn: Any, scratch_conn: Any, version: Any) -> None:
    with pytest.raises(ChangesetError, match="version must be a positive integer"):
        timewalk(ledger_conn, scratch_conn, version)
    with pytest.raises(ChangesetError, match="version must be a positive integer"):
        record_dump(ledger_conn, version, Path("x.sql"))


@pytest.mark.parametrize(
    "changesets",
    [None, "app", Changeset("app", [Step("a", "SELECT 1")]), [object()], ["app"], 5],
)
def test_changesets_that_are_not_a_collection_of_changesets_are_refused(
    ledger_conn: Any, scratch_conn: Any, changesets: Any
) -> None:
    with pytest.raises(ChangesetError, match="changesets"):
        timewalk(ledger_conn, scratch_conn, 1, changesets=changesets)


def test_a_connection_with_autocommit_on_is_refused(ledger_conn: Any, scratch_conn: Any) -> None:
    scratch_conn.autocommit = True
    with pytest.raises(CavernsError, match="autocommit"):
        timewalk(ledger_conn, scratch_conn, 1)


# --- record_dump ---------------------------------------------------------------------------


def test_a_dump_attaches_to_a_baseline_row_once(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    install(ledger_conn)
    execute(ledger_conn, SOURCE_SQL)
    entry = baseline(ledger_conn, BASE)
    path = write_dump(tmp_path)

    assert record_dump(ledger_conn, entry.version, path) is None

    digest = hashlib.sha256(DUMP.encode("utf-8")).hexdigest()
    assert query(ledger_conn, STORED_DUMPS_SQL) == [(entry.version, DUMP, digest)]
    with pytest.raises(TimewalkRefused, match="has a dump already"):
        record_dump(ledger_conn, entry.version, path)
    assert query(ledger_conn, STORED_DUMPS_SQL) == [(entry.version, DUMP, digest)]
    assert timewalk(ledger_conn, scratch_conn, entry.version).dump_version == entry.version


def test_a_dump_is_refused_for_a_row_that_is_not_a_baseline_row(ledger_conn: Any, tmp_path: Path) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    stored = query(ledger_conn, STORED_DUMPS_SQL)

    with pytest.raises(TimewalkRefused, match=f"version {versions[0]} is not a baseline row"):
        record_dump(ledger_conn, versions[0], write_dump(tmp_path))

    assert query(ledger_conn, STORED_DUMPS_SQL) == stored


def test_a_dump_attaches_to_the_last_row_of_a_baseline_run_only(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    install(ledger_conn)
    execute(ledger_conn, SOURCE_SQL)
    run = Changeset("app_run", [Step("a", "SELECT 1"), Step("b", "SELECT 2"), Step("c", "SELECT 3")])
    baseline(ledger_conn, run)
    first, middle, last = (entry.version for entry in reversed(history(ledger_conn, changeset=run.name)))
    path = write_dump(tmp_path)

    for early in (first, middle):
        hint = f"version {early} is not the last row of its baseline run: attach the dump to version {last}"
        with pytest.raises(TimewalkRefused) as refused:
            record_dump(ledger_conn, early, path)
        assert refused.value.reasons == (hint,)
    assert query(ledger_conn, STORED_DUMPS_SQL) == []

    record_dump(ledger_conn, last, path)

    assert [row[0] for row in query(ledger_conn, STORED_DUMPS_SQL)] == [last]
    assert timewalk(ledger_conn, scratch_conn, last).dump_version == last


def test_a_baseline_row_without_a_fingerprint_is_the_last_of_its_run_and_accepts_a_dump(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    install(ledger_conn)
    execute(ledger_conn, SOURCE_SQL)
    only = record_row(ledger_conn, Step("only", "SELECT 1"), changeset="app_old", outcome="baseline")  # no fingerprint

    record_dump(ledger_conn, only, write_dump(tmp_path))

    assert [row[0] for row in query(ledger_conn, STORED_DUMPS_SQL)] == [only]
    assert timewalk(ledger_conn, scratch_conn, only).dump_version == only


def test_a_dump_is_refused_for_an_unknown_version(ledger_conn: Any, tmp_path: Path) -> None:
    install(ledger_conn)
    with pytest.raises(VersionNotFound):
        record_dump(ledger_conn, 1_000_000, write_dump(tmp_path))


@pytest.mark.parametrize(
    "text",
    ["INSERT INTO t VALUES (1);\n", "CREATE SCHEMA caverns;\n", "\\connect other\n", "SELECT 'open;\n"],
)
def test_an_unusable_dump_is_refused_and_nothing_is_written(ledger_conn: Any, tmp_path: Path, text: str) -> None:
    install(ledger_conn)
    entry = baseline(ledger_conn, BASE)
    ledgers = query(ledger_conn, LEDGER_COUNT_SQL)

    with pytest.raises(BaselineRefused, match="baseline.sql"):
        record_dump(ledger_conn, entry.version, write_dump(tmp_path, text))

    assert query(ledger_conn, STORED_DUMPS_SQL) == []
    assert query(ledger_conn, LEDGER_COUNT_SQL) == ledgers


def test_a_missing_dump_file_is_refused(ledger_conn: Any, tmp_path: Path) -> None:
    install(ledger_conn)
    entry = baseline(ledger_conn, BASE)
    with pytest.raises(BaselineRefused, match="cannot read dump 'absent.sql'"):
        record_dump(ledger_conn, entry.version, tmp_path / "absent.sql")


@pytest.mark.parametrize("dump", ["baseline.sql", None, b"x"])
def test_a_dump_that_is_not_a_path_is_refused(ledger_conn: Any, dump: Any) -> None:
    install(ledger_conn)
    with pytest.raises(ChangesetError, match="dump must be a pathlib.Path"):
        record_dump(ledger_conn, 1, dump)


def test_a_dump_before_install_is_refused(ledger_conn: Any, tmp_path: Path) -> None:
    with pytest.raises(LedgerNotInstalled, match="call install"):
        record_dump(ledger_conn, 1, write_dump(tmp_path))


def test_a_dump_is_refused_on_a_read_only_session(ledger_conn: Any, tmp_path: Path) -> None:
    install(ledger_conn)
    entry = baseline(ledger_conn, BASE)
    execute(ledger_conn, "SET default_transaction_read_only = on")
    try:
        with pytest.raises(CavernsError, match="read-only"):
            record_dump(ledger_conn, entry.version, write_dump(tmp_path))
    finally:
        execute(ledger_conn, "SET default_transaction_read_only = off")


def test_a_read_only_scratch_session_is_refused_before_anything_runs(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    execute(scratch_conn, "SET default_transaction_read_only = on")
    try:
        with pytest.raises(CavernsError, match="read-only"):
            timewalk(ledger_conn, scratch_conn, versions[-1])
    finally:
        execute(scratch_conn, "SET default_transaction_read_only = off")
    assert query(scratch_conn, COLUMNS_SQL, ("users",)) == []


# --- show ----------------------------------------------------------------------------------


def _counts(conn: Any) -> tuple[Any, Any]:
    return query(conn, LEDGER_COUNT_SQL)[0][0], query(conn, ARCHIVE_COUNT_SQL)[0][0]


def test_show_returns_an_applied_row_and_its_sql_from_the_archive(ledger_conn: Any, tmp_path: Path) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    before = _counts(ledger_conn)

    shown = show(ledger_conn, versions[1])

    assert isinstance(shown, ArchivedStep)
    assert (shown.entry.label, shown.entry.changeset, shown.entry.outcome) == ("orders", "app_later", "applied")
    assert shown.entry == next(e for e in history(ledger_conn) if e.version == versions[1])
    assert (shown.sql, shown.source) == (LATER.steps[1].sql, "archive")
    assert _counts(ledger_conn) == before  # nothing is written


def test_show_returns_the_sql_of_a_non_transactional_step_with_its_marker(ledger_conn: Any, tmp_path: Path) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    assert show(ledger_conn, versions[2]).sql == LATER.steps[2].sql


def test_show_returns_an_early_own_step_from_caverns_own_changeset(ledger_conn: Any, tmp_path: Path) -> None:
    timeline(ledger_conn, tmp_path)
    first = own_changeset().steps[0]

    shown = show(ledger_conn, 1)

    assert (shown.entry.changeset, shown.entry.label) == ("caverns", "ledger")
    assert (shown.sql, shown.source) == (first.sql, "changeset")


def test_show_returns_a_pre_archive_row_without_sql_unless_its_changeset_is_supplied(
    ledger_conn: Any, tmp_path: Path
) -> None:
    timeline(ledger_conn, tmp_path)
    old = Step("manual", "CREATE TABLE nozdormu_test.manual (id integer)")
    version = record_row(ledger_conn, old)
    before = _counts(ledger_conn)

    bare = show(ledger_conn, version)
    supplied = show(ledger_conn, version, changesets=(Changeset("app_later", [old]),))
    other = show(ledger_conn, version, changesets=[Changeset("app_later", [Step("manual", "SELECT 2")])])

    assert (bare.sql, bare.source, bare.entry.version) == (None, None, version)
    assert (supplied.sql, supplied.source) == (old.sql, "changeset")
    assert (other.sql, other.source) == (None, None)  # another checksum does not match
    assert _counts(ledger_conn) == before


def test_show_prefers_the_archive_over_a_supplied_changeset(ledger_conn: Any, tmp_path: Path) -> None:
    _, versions = timeline(ledger_conn, tmp_path)
    assert show(ledger_conn, versions[0], changesets=[LATER]).source == "archive"


def test_show_returns_failed_accepted_and_baseline_rows_from_the_archive(ledger_conn: Any, tmp_path: Path) -> None:
    base, _ = timeline(ledger_conn, tmp_path)
    boom = Step("boom", "CREATE TABLE nozdormu_test.boom (id integer); CREATE TABLE nozdormu_test.boom (id integer)")
    with pytest.raises(StepFailed):
        apply(ledger_conn, Changeset("app_failed", [boom]))
    legacy = Step("legacy", "SELECT 1", check="SELECT true")
    apply(ledger_conn, Changeset("app_legacy", [legacy]), accept=["legacy"])
    entries = {e.label: e for e in history(ledger_conn)}

    for step, outcome in ((boom, "failed"), (legacy, "accepted"), (BASE.steps[0], "baseline")):
        shown = show(ledger_conn, entries[step.label].version)
        assert (shown.entry.outcome, shown.sql, shown.source) == (outcome, step.sql, "archive"), step.label
    assert entries["users"].version == base


def test_show_of_an_unknown_version_is_not_found(ledger_conn: Any, tmp_path: Path) -> None:
    timeline(ledger_conn, tmp_path)
    with pytest.raises(VersionNotFound) as missing:
        show(ledger_conn, 1_000_000)
    assert missing.value.version == 1_000_000


def test_show_before_install_is_refused(ledger_conn: Any) -> None:
    with pytest.raises(LedgerNotInstalled, match="call install"):
        show(ledger_conn, 1)


@pytest.mark.parametrize("version", [0, -1, True, False, "1", 1.0, None])
def test_show_refuses_a_version_that_is_not_a_positive_integer(ledger_conn: Any, version: Any) -> None:
    with pytest.raises(ChangesetError, match="version must be a positive integer"):
        show(ledger_conn, version)


@pytest.mark.parametrize(
    "changesets",
    [None, "app", Changeset("app", [Step("a", "SELECT 1")]), [object()], ["app"], 5],
)
def test_show_refuses_changesets_that_are_not_a_collection_of_changesets(ledger_conn: Any, changesets: Any) -> None:
    with pytest.raises(ChangesetError, match="changesets"):
        show(ledger_conn, 1, changesets=changesets)


def test_show_refuses_a_connection_with_autocommit_on(ledger_conn: Any) -> None:
    ledger_conn.autocommit = True
    with pytest.raises(CavernsError, match="autocommit"):
        show(ledger_conn, 1)


# --- the byte-order mark -------------------------------------------------------------------


def test_steps_with_a_byte_order_mark_replay_from_the_archive(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    timeline(ledger_conn, tmp_path)
    marked = Changeset(
        "app_bom",
        [
            Step("note", "\ufeffALTER TABLE nozdormu_test.users ADD COLUMN note text"),
            Step(
                "note_idx", f"\ufeff{NO_TRANSACTION}\nCREATE INDEX CONCURRENTLY by_note ON nozdormu_test.users (note)"
            ),
        ],
    )
    last = apply(ledger_conn, marked)[-1]

    walked = timewalk(ledger_conn, scratch_conn, last.version)

    assert [r.source for r in walked.replayed][-2:] == ["archive", "archive"]
    assert (walked.fingerprint_version, walked.differences) == (last.version, ())


def test_a_dump_with_a_byte_order_mark_is_stored_with_it_and_restores(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    install(ledger_conn)
    execute(ledger_conn, SOURCE_SQL)
    entry = baseline(ledger_conn, BASE, dump=write_dump(tmp_path, f"\ufeff{DUMP}"))
    assert query(ledger_conn, "SELECT dump FROM caverns.schema_dump") == [(f"\ufeff{DUMP}",)]

    assert timewalk(ledger_conn, scratch_conn, entry.version).differences == ()


def test_the_comparison_sees_no_change_committed_while_it_reads(
    ledger_conn: Any, second_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute(ledger_conn, SOURCE_SQL)
    recorded = infinite.fingerprint(ledger_conn, schemas=["nozdormu_test"])
    late = "ALTER TABLE nozdormu_test.users ADD COLUMN late integer"
    ran = change_before(monkeypatch, timewalking, _fingerprint._COLUMNS_SQL, lambda: execute(second_conn, late))
    assert timewalking._compare(ledger_conn, recorded) == ()
    assert ran and timewalking._compare(ledger_conn, recorded)


# --- session settings between runs -----------------------------------------------------------

# What a step sees of its session, kept as a row, so the rebuilt row can be compared with the source's.
SEEN_SQL = (
    "CREATE TABLE nozdormu_test.{table} AS SELECT current_setting('search_path') AS path, session_user::text AS login,"
    " current_user::text AS who, current_setting('session_replication_role') AS replication,"
    " current_setting('transaction_timeout') AS timeout, current_setting('default_transaction_read_only') AS read_only"
)
SET_PATH = Step("path", "SET search_path TO nozdormu_test")


def _adopt(conn: Any, directory: Path) -> None:
    install(conn)
    execute(conn, SOURCE_SQL)
    baseline(conn, BASE, dump=write_dump(directory))


def _run(conn: Any, name: str, *steps: Step, **options: Any) -> int:
    """One run with the session of a new connection after it, as in a live history; the last row's version."""
    try:
        return apply(conn, Changeset(name, list(steps)), **options)[-1].version
    finally:
        execute(conn, "RESET SESSION AUTHORIZATION; RESET ALL")


def _seen(table: str) -> Step:
    return Step(table, SEEN_SQL.format(table=table))


def _row(conn: Any, table: str) -> tuple[Any, ...]:
    (row,) = query(conn, f"SELECT * FROM nozdormu_test.{table}")
    return row


def _session(conn: Any) -> tuple[Any, ...]:
    names = ("search_path", "role", "session_authorization", "transaction_timeout", "check_function_bodies")
    return tuple(_setting(conn, name) for name in names)


@pytest.mark.parametrize(
    "ending",
    ["applied", "accepted", "failed", "outside a transaction"],
)
def test_a_setting_of_one_run_does_not_reach_the_next(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path, ending: str
) -> None:
    _adopt(ledger_conn, tmp_path)
    before = _session(scratch_conn)
    if ending == "applied":
        _run(ledger_conn, "one", SET_PATH)
    elif ending == "accepted":
        _run(ledger_conn, "one", SET_PATH, Step("legacy", "SELECT 1", check="SELECT true"), accept=["legacy"])
    elif ending == "failed":
        with pytest.raises(StepFailed):
            _run(ledger_conn, "one", SET_PATH, Step("boom", "SELECT 1 / 0"), acknowledge=["boom"])
    else:
        _run(ledger_conn, "one", Step("path", f"{NO_TRANSACTION}\nSET search_path TO nozdormu_test"))
    version = _run(ledger_conn, "two", _seen("seen"))

    result = timewalk(ledger_conn, scratch_conn, version)

    assert result.differences == ()
    assert _row(scratch_conn, "seen") == _row(ledger_conn, "seen")
    assert _session(scratch_conn) == before


@pytest.mark.parametrize("preset", [False, True], ids=["plain scratch session", "path set on the scratch session"])
def test_runs_on_one_connection_start_from_the_scratch_sessions_settings(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path, preset: bool
) -> None:
    _adopt(ledger_conn, tmp_path)
    apply(ledger_conn, Changeset("one", [SET_PATH]))  # no new session between the runs
    version = apply(ledger_conn, Changeset("two", [Step("unqualified", "CREATE TABLE unqualified (i integer)")]))[
        -1
    ].version
    if preset:
        execute(scratch_conn, "SET search_path TO nozdormu_test")

    result = timewalk(ledger_conn, scratch_conn, version)

    found = {(difference.name, difference.change) for difference in result.differences}
    moved = {("nozdormu_test.unqualified", "removed"), ("public.unqualified", "added")}
    assert found == set() if preset else moved <= found


def test_settings_carry_over_within_a_run(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    _adopt(ledger_conn, tmp_path)
    version = _run(ledger_conn, "one", SET_PATH, _seen("seen"))

    timewalk(ledger_conn, scratch_conn, version)

    assert _row(scratch_conn, "seen")[0] == "nozdormu_test"
    assert _row(scratch_conn, "seen") == _row(ledger_conn, "seen")


def test_a_local_setting_ends_with_its_step(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    _adopt(ledger_conn, tmp_path)
    local = Step("local", "SET LOCAL search_path TO nozdormu_test")
    version = _run(ledger_conn, "one", local, _seen("seen"))

    timewalk(ledger_conn, scratch_conn, version)

    assert _row(scratch_conn, "seen")[0] != "nozdormu_test"
    assert _row(scratch_conn, "seen") == _row(ledger_conn, "seen")


@pytest.mark.parametrize(
    "setting",
    ["default_transaction_read_only = on", "default_transaction_deferrable = on", "transaction_timeout = '1h'"],
)
def test_a_setting_that_shapes_transactions_does_not_reach_the_next_run(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path, setting: str
) -> None:
    _adopt(ledger_conn, tmp_path)
    before = _session(scratch_conn)
    _run(ledger_conn, "one", Step("set", f"SET {setting}"))
    version = _run(ledger_conn, "two", _seen("seen"))

    assert timewalk(ledger_conn, scratch_conn, version).differences == ()

    assert _row(scratch_conn, "seen") == _row(ledger_conn, "seen")
    assert _session(scratch_conn) == before
    name = setting.split()[0]
    assert _setting(scratch_conn, name) == _setting(ledger_conn, name)


@pytest.mark.parametrize("switch", ["SET ROLE", "SET SESSION AUTHORIZATION"])
def test_a_role_switch_does_not_reach_the_next_run(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path, switch: str
) -> None:
    _adopt(ledger_conn, tmp_path)
    before = _session(scratch_conn)
    with throwaway_roles(ledger_conn, ("runner", "NOLOGIN")) as (runner,):
        for grant in RUNNER_GRANTS:
            execute(ledger_conn, grant.format(role=runner))
        # A superuser's setting too: it can be put back only after the role is
        _run(ledger_conn, "one", Step("switch", f"SET session_replication_role = replica; {switch} {runner}"))
        version = _run(ledger_conn, "two", _seen("seen"))

        assert timewalk(ledger_conn, scratch_conn, version).differences == ()

        assert _row(scratch_conn, "seen") == _row(ledger_conn, "seen")
        assert _session(scratch_conn) == before
        assert _setting(scratch_conn, "session_replication_role") == "origin"


def test_temp_buffers_of_a_run_is_not_put_back(ledger_conn: Any, scratch_conn: Any, tmp_path: Path) -> None:
    _adopt(ledger_conn, tmp_path)
    # PostgreSQL refuses to change `temp_buffers` once the session used a temporary table
    temp = "SET temp_buffers = '16MB'; CREATE TEMP TABLE tw_temp (i integer); INSERT INTO tw_temp VALUES (1)"
    _run(ledger_conn, "one", Step("temp", temp))
    version = _run(ledger_conn, "two", Step("later", "CREATE TABLE nozdormu_test.later (i integer)"))

    result = timewalk(ledger_conn, scratch_conn, version)

    assert (result.fingerprint_version, result.differences) == (version, ())


def test_a_setting_that_cannot_be_put_back_names_the_runs_last_row(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    _adopt(ledger_conn, tmp_path)
    with throwaway_roles(ledger_conn, ("scratch", "NOLOGIN SUPERUSER")) as (role,):
        # the run renames the role the scratch session runs as, so that role cannot be set back
        rename = f"SET ROLE NONE; ALTER ROLE {role} RENAME TO {role}_gone"
        back = f"ALTER ROLE {role}_gone RENAME TO {role}"
        version = _run(ledger_conn, "one", Step("rename", rename))
        execute(ledger_conn, back)
        execute(scratch_conn, f"SET ROLE {role}")
        try:
            with pytest.raises(TimewalkFailed) as failed:
                timewalk(ledger_conn, scratch_conn, version)
        finally:
            execute(scratch_conn, "RESET ROLE")
            if query(ledger_conn, f"SELECT 1 FROM pg_roles WHERE rolname = '{role}_gone'"):
                execute(ledger_conn, back)
            execute(scratch_conn, f"DROP OWNED BY {role}")  # the restore ran as it, and owns what it made

    assert (failed.value.version, failed.value.label) == (version, "rename")
    assert f'role "{role}"' in str(failed.value)


# --- a dump that ends its own transaction ------------------------------------------------------

ENDS_ITSELF = "CREATE TABLE public.tw_left (id integer);\nCOMMIT;\nSELECT 1 / 0;\n"
LEFT_SQL = "SELECT to_regclass('public.tw_left') IS NOT NULL"


def test_a_dump_that_ends_its_own_transaction_is_refused_and_nothing_is_written(
    ledger_conn: Any, tmp_path: Path
) -> None:
    install(ledger_conn)
    rows = query(ledger_conn, LEDGER_COUNT_SQL)
    path = write_dump(tmp_path, ENDS_ITSELF)

    with pytest.raises(BaselineRefused, match="statement 2: COMMIT"):
        baseline(ledger_conn, BASE, dump=path)
    assert query(ledger_conn, LEDGER_COUNT_SQL) == rows

    entry = baseline(ledger_conn, BASE)
    with pytest.raises(BaselineRefused, match="statement 2: COMMIT"):
        record_dump(ledger_conn, entry.version, path)
    assert query(ledger_conn, STORED_DUMPS_SQL) == []


def test_a_dump_stored_before_the_refusal_restores_as_it_did(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    install(ledger_conn)
    entry = baseline(ledger_conn, BASE)
    with _connection.transaction(ledger_conn) as cursor:
        _dump.record(cursor, entry.version, ENDS_ITSELF)  # as v0.1.0 stored it: a dump is never replaced

    with pytest.raises(TimewalkFailed):
        timewalk(ledger_conn, scratch_conn, entry.version)

    assert query(scratch_conn, LEFT_SQL) == [(True,)]


def test_a_restrict_line_inside_a_function_body_is_restored(
    ledger_conn: Any, scratch_conn: Any, tmp_path: Path
) -> None:
    body = "\nSELECT '\n\\restrict key\n'::text\n"
    function = f"CREATE FUNCTION nozdormu_test.f() RETURNS text LANGUAGE sql AS $${body}$$"
    install(ledger_conn)
    execute(ledger_conn, f"{SOURCE_SQL}; {function}")
    entry = baseline(ledger_conn, BASE, dump=write_dump(tmp_path, f"{DUMP}{function};\n"))

    assert timewalk(ledger_conn, scratch_conn, entry.version).differences == ()

    assert query(scratch_conn, "SELECT prosrc FROM pg_proc WHERE oid = 'nozdormu_test.f'::regproc") == [(body,)]
