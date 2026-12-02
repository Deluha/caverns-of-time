"""Timewalking, the rebuild of a past schema: replay from the baseline's dump through the archived steps.

Input: a source connection (the database with the ledger, never written by a timewalk) and a scratch connection (an
empty database the consumer created), both DB-API 2.0 connections (autocommit off), and a ledger version. Output:
the baseline's schema dump restored in the scratch database and every step recorded after it, up to the version,
replayed there from the SQL the step archive holds (else from a supplied changeset), then compared with the
fingerprint recorded at the version (when there is one), as a `Timewalk`. `record_dump`
attaches a dump to a baseline taken before the dump existed: its row in `caverns.schema_dump`, written through the
shared writer in `_dump`. `show` reads one ledger row and the SQL of its step, as an `ArchivedStep`. The module
imports no database driver. Contract and behaviour: `caverns_of_time/README.md`.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from caverns_of_time import _dump
from caverns_of_time._connection import (
    OUTCOME_ACCEPTED,
    OUTCOME_APPLIED,
    OUTCOME_BASELINE,
    OUTCOME_FAILED,
    OWN_CHANGESET_NAME,
    Connection,
    Cursor,
    autocommit,
    check_connection,
    check_writable,
    exists,
    lock,
    read_only,
    recorded_error,
    sqlstate,
    transaction,
)
from caverns_of_time._fingerprint import Difference, Fingerprint, differences_from, fingerprint_at
from caverns_of_time.errors import (
    ChangesetError,
    TimewalkFailed,
    TimewalkRefused,
    VersionNotFound,
)
from caverns_of_time.nozdormu import Changeset, LedgerEntry, Step, own_changeset, require_installed

__all__ = [
    "DUMP_LABEL",
    "SKIPPED_ACCEPTED",
    "SKIPPED_CAVERNS",
    "SKIPPED_FAILED",
    "SOURCE_ARCHIVE",
    "SOURCE_CHANGESET",
    "ArchivedStep",
    "Replayed",
    "Skipped",
    "Timewalk",
    "record_dump",
    "show",
    "timewalk",
]

_log = logging.getLogger(__name__)

# Where a replayed step's SQL came from.
SOURCE_ARCHIVE = "archive"
SOURCE_CHANGESET = "changeset"
# Why a ledger row after the dump is not replayed.
SKIPPED_FAILED = "failed"
SKIPPED_ACCEPTED = "accepted"
SKIPPED_CAVERNS = "caverns"
# The label of the failure of the dump's restore.
DUMP_LABEL = "schema dump"

# NOTE: hard rule 3 forbids composing a statement, so the ledger's column list is spelled literally here, as in
# `nozdormu`; a test pins it to the fields of `LedgerEntry`.
_SELECT_THROUGH_SQL = (
    "SELECT version, changeset, label, checksum, outcome, fingerprint, error, duration_ms,"
    " recorded_at, recorded_by, caverns_version FROM caverns.ledger WHERE version <= %s ORDER BY version"
)
_SELECT_ENTRY_SQL = (
    "SELECT version, changeset, label, checksum, outcome, fingerprint, error, duration_ms,"
    " recorded_at, recorded_by, caverns_version FROM caverns.ledger WHERE version = %s"
)
_LEDGER_OUTCOME_SQL = "SELECT outcome, changeset FROM caverns.ledger WHERE version = %s"
# The last row of a baseline run, where its fingerprint (and so its dump) is recorded: the next one with a fingerprint
_BASELINE_RUN_LAST_SQL = (
    "SELECT f.version FROM caverns.fingerprint f JOIN caverns.ledger l ON l.version = f.version"
    " WHERE f.version > %s AND l.changeset = %s AND l.outcome = %s ORDER BY f.version LIMIT 1"
)
_LATEST_DUMP_SQL = "SELECT version, dump FROM caverns.schema_dump WHERE version <= %s ORDER BY version DESC LIMIT 1"
_DUMP_STORED_SQL = "SELECT EXISTS (SELECT 1 FROM caverns.schema_dump WHERE version = %s)"
_SELECT_ARCHIVE_SQL = "SELECT checksum, sql FROM caverns.step_archive WHERE checksum = ANY(%s::text[])"
# What makes two connections the same database: its name and the start time of the server that holds it.
_IDENTITY_SQL = "SELECT current_database()::text, pg_postmaster_start_time()"
# Every schema a fresh database lacks: all but `public` and the system ones, a session's temporary ones included.
_SCRATCH_SCHEMAS_SQL = (
    "SELECT nspname::text FROM pg_namespace WHERE nspname NOT IN ('public', 'pg_catalog', 'information_schema',"
    " 'pg_toast') AND nspname !~ '^pg_(toast_)?temp_' ORDER BY 1"
)
# What `public` holds, as (what, how many) for each kind with at least one object: relations (indexes and sequences
# included), routines, standalone types (a table's row type and every array type come with their owner), collations,
# operators, operator classes and families, text search objects and conversions.
_SCRATCH_PUBLIC_SQL = (
    "SELECT what, n FROM ("
    " SELECT 1 AS ord, 'relations' AS what, count(*) AS n FROM pg_class"
    " WHERE relnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 2, 'routines', count(*) FROM pg_proc WHERE pronamespace = to_regnamespace('public')"
    " UNION ALL SELECT 3, 'types', count(*) FROM pg_type"
    " WHERE typnamespace = to_regnamespace('public') AND typrelid = 0 AND typcategory <> 'A'"
    " UNION ALL SELECT 4, 'collations', count(*) FROM pg_collation WHERE collnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 5, 'operators', count(*) FROM pg_operator WHERE oprnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 6, 'operator classes', count(*) FROM pg_opclass"
    " WHERE opcnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 7, 'operator families', count(*) FROM pg_opfamily"
    " WHERE opfnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 8, 'text search configurations', count(*) FROM pg_ts_config"
    " WHERE cfgnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 9, 'text search dictionaries', count(*) FROM pg_ts_dict"
    " WHERE dictnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 10, 'text search parsers', count(*) FROM pg_ts_parser"
    " WHERE prsnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 11, 'text search templates', count(*) FROM pg_ts_template"
    " WHERE tmplnamespace = to_regnamespace('public')"
    " UNION ALL SELECT 12, 'conversions', count(*) FROM pg_conversion"
    " WHERE connamespace = to_regnamespace('public')"
    ") AS found WHERE n > 0 ORDER BY ord"
)
# What the database holds outside any schema, as (what, names) for each kind with at least one: extensions other than
# `plpgsql`, foreign data wrappers, foreign servers, publications and event triggers.
_SCRATCH_DATABASE_SQL = (
    "SELECT what, names FROM ("
    " SELECT 1 AS ord, 'extensions' AS what, array_agg(extname::text ORDER BY extname) AS names FROM pg_extension"
    " WHERE extname <> 'plpgsql'"
    " UNION ALL SELECT 2, 'foreign data wrappers', array_agg(fdwname::text ORDER BY fdwname)"
    " FROM pg_foreign_data_wrapper"
    " UNION ALL SELECT 3, 'foreign servers', array_agg(srvname::text ORDER BY srvname) FROM pg_foreign_server"
    " UNION ALL SELECT 4, 'publications', array_agg(pubname::text ORDER BY pubname) FROM pg_publication"
    " UNION ALL SELECT 5, 'event triggers', array_agg(evtname::text ORDER BY evtname) FROM pg_event_trigger"
    ") AS found WHERE names IS NOT NULL ORDER BY ord"
)
# The settings a session may change; a dump changes some (`search_path`, `statement_timeout`, ...) for the session.
_SETTINGS_SQL = "SELECT name, setting FROM pg_settings WHERE context IN ('user', 'superuser')"
_SET_SETTING_SQL = "SELECT set_config(%s, %s, false)"


@dataclass(frozen=True)
class Replayed:
    """A ledger row whose step was replayed, and where its SQL came from (`SOURCE_ARCHIVE` or `SOURCE_CHANGESET`)."""

    entry: LedgerEntry
    source: str


@dataclass(frozen=True)
class Skipped:
    """A ledger row after the dump that was not replayed, and why: `SKIPPED_FAILED` (it did not take effect),
    `SKIPPED_ACCEPTED` (its effect was there without Caverns running it) or `SKIPPED_CAVERNS` (Caverns' own row)."""

    entry: LedgerEntry
    reason: str


@dataclass(frozen=True)
class Timewalk:
    """A rebuilt schema: the ledger *version*, the version of the *dump* restored first, the rows replayed after it and
    the rows skipped, each in version order.

    `fingerprint_version` is *version* when a fingerprint is recorded at exactly that version, and then `schemas`
    holds the schemas it covers (the ones compared) and `differences` what differs between it and the rebuilt schema;
    None and empty when none is recorded there (nothing was compared).
    """

    version: int
    dump_version: int
    replayed: tuple[Replayed, ...]
    skipped: tuple[Skipped, ...]
    fingerprint_version: int | None = None
    differences: tuple[Difference, ...] = ()
    schemas: tuple[str, ...] = ()


@dataclass(frozen=True)
class ArchivedStep:
    """A ledger row and the SQL of its step: `sql` and its `source` (`SOURCE_ARCHIVE` or `SOURCE_CHANGESET`), both None
    when the archive holds none and no supplied step has the row's checksum."""

    entry: LedgerEntry
    sql: str | None
    source: str | None


@dataclass(frozen=True)
class _Source:
    """What a timewalk reads of the source: its ledger through the version, the latest dump at or before it as
    (version, text), the archived SQL by checksum, the (database name, server start time) of the connection and the
    fingerprint recorded at exactly the version (None when there is none)."""

    entries: tuple[LedgerEntry, ...]
    dump: tuple[int, str] | None
    archive: Mapping[str, str]
    identity: tuple[object, ...]
    fingerprint: Fingerprint | None


def _validate_version(version: object) -> None:
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ChangesetError(f"version must be a positive integer, not {version!r}")


def _supplied_steps(changesets: object) -> dict[str, Step]:
    """The steps of the supplied changesets by checksum; a bare changeset, a string or `None` is refused."""
    if isinstance(changesets, str | Changeset) or not isinstance(changesets, Iterable):
        raise ChangesetError(f"changesets must be a collection of Changeset values, not {changesets!r}")
    supplied = tuple(changesets)
    for changeset in supplied:
        if not isinstance(changeset, Changeset):
            raise ChangesetError(f"changesets holds {changeset!r}, which is not a Changeset")
    return {step.checksum: step for changeset in supplied for step in changeset.steps}


def _needs_sql(entry: LedgerEntry) -> bool:
    """Whether a timewalk runs the row's step: a consumer's `applied` row."""
    return entry.changeset != OWN_CHANGESET_NAME and entry.outcome == OUTCOME_APPLIED


def _read_source(source: Connection, version: int) -> _Source:
    """Read the ledger through *version*, its latest dump, the archived SQL and the fingerprint recorded at *version*,
    in one read-only REPEATABLE READ transaction; `VersionNotFound` when no row has the version."""
    with read_only(source, repeatable_read=True) as cursor:
        require_installed(cursor)
        cursor.execute(_SELECT_THROUGH_SQL, (version,))
        entries = tuple(LedgerEntry(*row) for row in cursor.fetchall())
        if not entries or entries[-1].version != version:
            raise VersionNotFound(version)
        cursor.execute(_LATEST_DUMP_SQL, (version,))
        found = cursor.fetchone()
        dump = None if found is None else (int(found[0]), str(found[1]))
        checksums = sorted({e.checksum for e in entries if dump and e.version > dump[0] and _needs_sql(e)})
        archive: dict[str, str] = {}
        if checksums:
            cursor.execute(_SELECT_ARCHIVE_SQL, (checksums,))
            archive = {str(row[0]): str(row[1]) for row in cursor.fetchall()}
        cursor.execute(_IDENTITY_SQL)
        identity = tuple(cursor.fetchone() or ())
        recorded = fingerprint_at(cursor, version)
    return _Source(entries, dump, archive, identity, recorded)


def _plan(
    source: _Source, supplied: Mapping[str, Step]
) -> tuple[list[tuple[Replayed, Step]], list[Skipped], list[str]]:
    """What a timewalk does, decided before the scratch database is touched: the rows to replay with their step, the
    rows skipped and every reason the run is refused (none when it may go on).

    Rows at or before the dump are neither replayed nor skipped.
    """
    version = source.entries[-1].version
    if source.dump is None:
        return [], [], [f"no schema dump at or before version {version} (baseline with dump=, or record_dump)"]
    dump_version = source.dump[0]
    replay: list[tuple[Replayed, Step]] = []
    skipped: list[Skipped] = []
    reasons: list[str] = []
    for entry in (e for e in source.entries if e.version > dump_version):
        if entry.changeset == OWN_CHANGESET_NAME:
            skipped.append(Skipped(entry, SKIPPED_CAVERNS))
        elif entry.outcome == OUTCOME_FAILED:
            skipped.append(Skipped(entry, SKIPPED_FAILED))
        elif entry.outcome == OUTCOME_ACCEPTED:
            skipped.append(Skipped(entry, SKIPPED_ACCEPTED))
        elif entry.outcome == OUTCOME_BASELINE:
            reasons.append(
                f"version {entry.version} is a baseline row after the dump at version {dump_version} "
                "without a dump of its own"
            )
        elif entry.checksum in source.archive:
            replay.append((Replayed(entry, SOURCE_ARCHIVE), Step(entry.label, source.archive[entry.checksum])))
        elif entry.checksum in supplied:
            replay.append((Replayed(entry, SOURCE_CHANGESET), supplied[entry.checksum]))
        else:
            reasons.append(
                f"version {entry.version} (changeset {entry.changeset!r}, step {entry.label!r}) has no archived SQL: "
                "supply its changeset"
            )
    return replay, skipped, reasons


def _scratch_refusals(scratch: Connection, source_identity: tuple[object, ...]) -> list[str]:
    """Why the scratch database may not be used: it is the source, or it is not empty. Read-only."""
    reasons = []
    with read_only(scratch) as cursor:
        cursor.execute(_IDENTITY_SQL)
        if tuple(cursor.fetchone() or ()) == source_identity:
            reasons.append(f"the scratch database is the source database ({source_identity[0]})")
        cursor.execute(_SCRATCH_SCHEMAS_SQL)
        schemas = [str(row[0]) for row in cursor.fetchall()]
        cursor.execute(_SCRATCH_PUBLIC_SQL)
        public = [f"{row[1]} {row[0]}" for row in cursor.fetchall()]
        cursor.execute(_SCRATCH_DATABASE_SQL)
        database = [f"the {row[0]} {', '.join(row[1])}" for row in cursor.fetchall()]
    found = []
    if schemas:
        found.append(f"the schemas {', '.join(schemas)}")
    if public:
        found.append(f"{', '.join(public)} in public")
    found += database
    if found:
        reasons.append(f"the scratch database is not empty: it holds {' and '.join(found)}")
    return reasons


def _settings(cursor: Cursor) -> dict[str, str]:
    cursor.execute(_SETTINGS_SQL)
    return {str(row[0]): str(row[1]) for row in cursor.fetchall()}


@contextmanager
def _failing(version: int, label: str) -> Iterator[None]:
    """`TimewalkFailed` from an error the database raised (it carries a SQLSTATE) other than a connection exception
    (class 08); anything else, a lost connection included, propagates as it is."""
    try:
        yield
    except Exception as error:
        code = sqlstate(error)
        if code is None or code.startswith("08"):
            raise
        raise TimewalkFailed(version, label, recorded_error(error)) from error


def _restore(scratch: Connection, version: int, dump: str) -> None:
    """Run the dump on the scratch database in one transaction, then put back the session settings it changed.

    A dump sets session settings (`search_path` empty, `statement_timeout`, ...); the steps replay under the scratch
    session's own, so each setting that differs afterwards is set back before the commit. `TimewalkFailed` from the
    database's error, the transaction rolled back, when a statement fails.
    """
    with _failing(version, DUMP_LABEL), transaction(scratch) as cursor:
        before = _settings(cursor)
        cursor.execute(_dump.restorable(dump))
        for name, value in _settings(cursor).items():
            if name in before and before[name] != value:
                cursor.execute(_SET_SETTING_SQL, (name, before[name]))
    _log.info("restored the schema dump of ledger version %d", version)


def _replay(scratch: Connection, planned: list[tuple[Replayed, Step]]) -> None:
    """Run each planned step on the scratch database in order, one transaction each (a step outside a transaction in
    autocommit); `TimewalkFailed` from the database's error at the first failure, the earlier steps stay committed."""
    for replayed, step in planned:
        entry = replayed.entry
        with _failing(entry.version, entry.label):
            if step.transactional:
                with transaction(scratch) as cursor:
                    cursor.execute(step.sql)
            else:
                with autocommit(scratch, lock_timeout=None) as cursor:
                    cursor.execute(step.sql)
        _log.info(
            "replayed step %s of changeset %s: ledger version %d (from the %s)",
            entry.label,
            entry.changeset,
            entry.version,
            replayed.source,
        )


def _compare(scratch: Connection, recorded: Fingerprint) -> tuple[Difference, ...]:
    """What differs between the rebuilt schema and *recorded*, over the schemas *recorded* covers, as `infinite.drift`
    compares a live database (a schema the rebuild lacks reads as empty: its objects are `removed`)."""
    with read_only(scratch) as cursor:
        return tuple(differences_from(cursor, recorded, recorded.schemas))


def timewalk(
    source: Connection, scratch: Connection, version: int, *, changesets: Collection[Changeset] = ()
) -> Timewalk:
    """Rebuild the schema as it was at ledger *version* in the *scratch* database; the *source* is never written.

    The source is read in one read-only REPEATABLE READ transaction: the ledger rows through *version*, the latest
    schema dump at or before it (version D), the SQL of the steps the archive holds and the fingerprint recorded at
    exactly *version*. The dump is restored on
    the scratch database, then each consumer row after D through *version* is replayed in version order: an
    `applied` row from the archive, else from the step of a supplied changeset (*changesets*) with the same checksum
    (`Replayed.source`), one transaction per step (autocommit for a step outside a transaction). Skipped, and listed:
    `failed` rows, `accepted` rows (their effect was there without Caverns running it) and Caverns' own rows.

    Then, when a fingerprint is recorded at exactly *version* (a row of a multi-step run may have none), the scratch
    database is read over the schemas that fingerprint covers, in a read-only transaction under the settings
    `infinite.fingerprint` pins, and compared as `infinite.drift` compares: `Timewalk.fingerprint_version` is
    *version*, `Timewalk.schemas` the schemas compared and `Timewalk.differences` what differs (`removed`: recorded,
    not rebuilt; `added`: rebuilt, not recorded; a recorded schema the rebuild lacks shows its objects as
    `removed`). Without one, `fingerprint_version` is None and nothing is compared.

    Everything is decided before the scratch database is touched, and every reason is collected into one
    `TimewalkRefused`: no dump at or before *version*, a `baseline` row after the dump without a dump of its own, an
    `applied` row with no archived SQL and no supplied step of its checksum, a scratch database that is the source
    (same name and server start time) or not empty (a schema other than `public` and the system ones; in `public` a
    relation, routine, standalone type, collation, operator, operator class or family, text search object or
    conversion; an extension other than `plpgsql`, a foreign data wrapper, a foreign server, a publication or an
    event trigger). `LedgerNotInstalled` unless every own step is applied (before `install()`, or on an install of an
    earlier release), `VersionNotFound` for a version no row has, `ChangesetError` for a *version* that is not a
    positive integer or *changesets* that is not a collection of `Changeset` values, `CavernsError` for a scratch
    database on a standby or in a read-only session.

    The dump's session settings are put back after its restore, so steps run under the scratch session's own. A
    failure (`TimewalkFailed`, `version` and `label`; the dump is `"schema dump"`) is an error the database raised
    for a statement (one with a SQLSTATE that is not a connection exception, class 08); it leaves the scratch
    database as it is: a failed dump is rolled back, the steps before a failed step stay committed. Any other error,
    a lost connection included, propagates as it is. The consumer creates the scratch database and drops it;
    Caverns never does.
    """
    _validate_version(version)
    supplied = _supplied_steps(changesets)
    check_connection(source)
    check_connection(scratch)
    check_writable(scratch)
    read = _read_source(source, version)
    replay, skipped, reasons = _plan(read, supplied)
    reasons += _scratch_refusals(scratch, read.identity)
    if reasons or read.dump is None:
        raise TimewalkRefused(reasons)
    dump_version, dump = read.dump
    _restore(scratch, dump_version, dump)
    _replay(scratch, replay)
    _log.info("timewalked to ledger version %d from the dump of version %d", version, dump_version)
    differences = () if read.fingerprint is None else _compare(scratch, read.fingerprint)
    return Timewalk(
        version,
        dump_version,
        tuple(r for r, _ in replay),
        tuple(skipped),
        None if read.fingerprint is None else version,
        differences,
        () if read.fingerprint is None else tuple(read.fingerprint.schemas),
    )


def show(connection: Connection, version: int, *, changesets: Collection[Changeset] = ()) -> ArchivedStep:
    """The ledger row at *version* and the SQL of its step; nothing is written.

    The SQL comes from the step archive by the row's checksum (`source` is `SOURCE_ARCHIVE`), else from the step with
    the same checksum of a supplied changeset (*changesets*) or of Caverns' own changeset, which is always supplied so
    the rows of its early steps, taken before the archive existed, are shown (`SOURCE_CHANGESET`). A row with neither
    has `sql` and `source` None (a row from before the archive). A `failed`, `accepted` or `baseline` row shows its
    step's SQL the same way. The SQL is stored and shown verbatim, as the step held it.

    The row and the archive are read in one read-only transaction. `LedgerNotInstalled` unless every own step is
    applied (as for `timewalk`), `VersionNotFound` for a version no row has, `ChangesetError` for a *version* that
    is not a positive integer or *changesets* that is not a collection of `Changeset` values, `CavernsError` for a
    connection with autocommit on.
    """
    _validate_version(version)
    supplied = {step.checksum: step for step in own_changeset().steps} | _supplied_steps(changesets)
    check_connection(connection)
    with read_only(connection) as cursor:
        require_installed(cursor)
        cursor.execute(_SELECT_ENTRY_SQL, (version,))
        row = cursor.fetchone()
        if row is None:
            raise VersionNotFound(version)
        entry = LedgerEntry(*row)
        cursor.execute(_SELECT_ARCHIVE_SQL, ([entry.checksum],))
        archived = cursor.fetchone()
    if archived is not None:
        return ArchivedStep(entry, str(archived[1]), SOURCE_ARCHIVE)
    if entry.checksum in supplied:
        return ArchivedStep(entry, supplied[entry.checksum].sql, SOURCE_CHANGESET)
    return ArchivedStep(entry, None, None)


def record_dump(connection: Connection, version: int, dump: Path) -> None:
    """Attach a plain-format, schema-only `pg_dump` file (*dump*, a `pathlib.Path`) to the `baseline` row at *version*.

    For a baseline taken without a dump; stored once, verbatim, in `caverns.schema_dump` (as `baseline(dump=)` does)
    after the same scan. `ChangesetError` for a *version* that is not a positive integer or a *dump* that is not a
    `Path`; `BaselineRefused` for a dump that is unusable (see `nozdormu.baseline`); `LedgerNotInstalled` unless
    every own step is applied; `VersionNotFound` for a version no row has; `TimewalkRefused`, in this order, for a
    row that is not a `baseline` row, a `baseline` row that is not the last of its run (no fingerprint is recorded
    at it; the reason names the last row to attach the dump to) and a version that has a dump already (a dump is
    never replaced). Nothing is written when it refuses; `CavernsError` on a standby or a read-only session.
    """
    _validate_version(version)
    check_connection(connection)
    check_writable(connection)
    text = _dump.load(dump)
    with transaction(connection) as cursor:
        lock(cursor)
        require_installed(cursor)
        cursor.execute(_LEDGER_OUTCOME_SQL, (version,))
        row = cursor.fetchone()
        if row is None:
            raise VersionNotFound(version)
        if row[0] != OUTCOME_BASELINE:
            raise TimewalkRefused(
                [f"version {version} is not a baseline row ({row[0]}): a dump attaches to a baseline row only"]
            )
        if fingerprint_at(cursor, version) is None:
            cursor.execute(_BASELINE_RUN_LAST_SQL, (version, row[1], OUTCOME_BASELINE))
            last = cursor.fetchone()
            hint = "" if last is None else f": attach the dump to version {last[0]}"
            raise TimewalkRefused([f"version {version} is not the last row of its baseline run{hint}"])
        if exists(cursor, _DUMP_STORED_SQL, (version,)):
            raise TimewalkRefused([f"version {version} has a dump already: a dump is never replaced"])
        _dump.record(cursor, version, text)
    _log.info("recorded a schema dump at ledger version %d", version)
