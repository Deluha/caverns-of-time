"""Shared connection plumbing for the components: the connection contract, its guards and transactions.

Not public: the components import it, a consumer imports `Connection` from `nozdormu`. Input: a DB-API 2.0
connection (autocommit off). Output: cursors in transactions Caverns commits or rolls back itself (or, for a step
that cannot run in one, in autocommit), the advisory lock every Caverns write takes (per transaction, or per session
for a whole run or ahead of a REPEATABLE READ transaction; polled for, never waited for in the server), and the
validation and catalog helpers the components share (names, limits, the pinned search path and settings), and the
ledger's vocabulary they share (the own changeset's name, the outcomes, the checks that an own table exists).
"""

from __future__ import annotations

import math
import reprlib
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Protocol

from caverns_of_time.errors import CavernsError, ChangesetError

__all__ = [
    "ADVISORY_LOCK_KEY",
    "DEFAULT_LOCK_TIMEOUT",
    "EPOCHS_EXISTS_SQL",
    "LEDGER_EXISTS_SQL",
    "MILLISECONDS",
    "OUTCOME_ACCEPTED",
    "OUTCOME_APPLIED",
    "OUTCOME_BASELINE",
    "OUTCOME_FAILED",
    "OWN_CHANGESET_NAME",
    "Connection",
    "Cursor",
    "autocommit",
    "check_connection",
    "check_writable",
    "exists",
    "lock",
    "names",
    "pin_definition_settings",
    "pin_output_settings",
    "pin_search_path",
    "quietly",
    "read_only",
    "recorded_error",
    "run_check",
    "session_lock",
    "set_lock_timeout",
    "sqlstate",
    "transaction",
    "validate_limit",
    "validate_lock_timeout",
    "validate_name",
]


class Cursor(Protocol):
    """The part of a DB-API 2.0 cursor Caverns uses; psycopg 3 and psycopg2 both fit."""

    def execute(self, query: str, params: Sequence[Any] | None = ..., /) -> object: ...

    def fetchone(self) -> Sequence[Any] | None: ...

    def fetchall(self) -> Sequence[Sequence[Any]]: ...

    def close(self) -> object: ...


class Connection(Protocol):
    """The part of a DB-API 2.0 connection Caverns uses; psycopg 3 and psycopg2 both fit.

    Parameters are `%s` placeholders. Autocommit must be off: Caverns commits and rolls back itself,
    and a connection with uncommitted work is refused. Caverns switches it on itself, on an idle connection
    and for one statement only, to run a step outside a transaction (`autocommit`), so it must be settable.
    """

    autocommit: bool

    def cursor(self) -> Cursor: ...

    def commit(self) -> object: ...

    def rollback(self) -> object: ...


# What a write needs of the session: a primary (not in recovery) whose transactions may write.
_WRITABLE_SQL = "SELECT pg_is_in_recovery(), current_setting('transaction_read_only')"
# False when the connection's open transaction has written something (it holds a transaction id).
_CLEAN_TRANSACTION_SQL = "SELECT pg_current_xact_id_if_assigned() IS NULL"
# Under REPEATABLE READ or SERIALIZABLE the lock statement would take the snapshot before the lock is held.
_READ_COMMITTED_SQL = "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
_REPEATABLE_READ_SQL = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
_READ_ONLY_SQL = "SET TRANSACTION READ ONLY"
# One key for every Caverns write, whatever the component: Caverns' writers take turns.
ADVISORY_LOCK_KEY = 0x43617665726E73  # "Caverns"
# Tried, never waited for in the server: a blocked statement holds a snapshot, which a CREATE INDEX CONCURRENTLY of
# the lock's holder waits for (a deadlock).
_TRY_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(%s::bigint)"
_TRY_SESSION_LOCK_SQL = "SELECT pg_try_advisory_lock(%s::bigint)"
# Restarts the transaction, at the same isolation level, after a refused try: between READ COMMITTED statements a
# session holds no snapshot, but psycopg 3 keeps the last one's (its unnamed portal) until the transaction ends.
_RESTART_SQL = "ROLLBACK AND CHAIN"
_LOCK_POLL_SECONDS = 0.1
_SESSION_UNLOCK_SQL = "SELECT pg_advisory_unlock(%s::bigint)"
# Seconds a Caverns write waits for any lock (its own advisory lock, and for a step the locks its SQL takes).
DEFAULT_LOCK_TIMEOUT = 5.0
# Transaction-local: it ends with the transaction, so the session's own setting is never changed.
_LOCK_TIMEOUT_SQL = "SELECT set_config('lock_timeout', %s, true)"
# Session-wide, for a statement run in autocommit (a transaction-local setting would end with the statement).
_SESSION_LOCK_TIMEOUT_SQL = "SELECT set_config('lock_timeout', %s, false)"
_BEGIN_SQL = "BEGIN"
_ROLLBACK_SQL = "ROLLBACK"
_CURRENT_LOCK_TIMEOUT_SQL = "SELECT current_setting('lock_timeout')"
# The same setting as a number of milliseconds; 0: no timeout.
_LOCK_TIMEOUT_MS_SQL = "SELECT setting::bigint FROM pg_settings WHERE name = 'lock_timeout'"
_LOCK_TIMEOUT_MAX_MS = 2**31 - 1  # an integer of milliseconds, what `lock_timeout` takes
MILLISECONDS = 1000
# Lets a catalog read name an object by its schema-qualified type regardless of the caller's search_path.
_PIN_SEARCH_PATH_SQL = "SELECT set_config('search_path', 'pg_catalog', true)"
# The settings that change how a value prints (`to_jsonb` of a timestamptz, a range of them, interval, float8,
# bytea or money).
_PIN_OUTPUT_SETTINGS_SQL = (
    "SELECT set_config('TimeZone', 'UTC', true), set_config('IntervalStyle', 'postgres', true),"
    " set_config('extra_float_digits', '1', true), set_config('bytea_output', 'hex', true),"
    " set_config('DateStyle', 'ISO, MDY', true), set_config('lc_monetary', 'C', true)"
)
# On top of the output settings, the ones that change how a definition prints: `pg_get_viewdef`, `pg_get_expr` and
# `pg_get_functiondef` quote every identifier under `quote_all_identifiers`, and read a string literal by
# `standard_conforming_strings`.
_PIN_DEFINITION_SETTINGS_SQL = (
    "SELECT set_config('quote_all_identifiers', 'off', true), set_config('standard_conforming_strings', 'on', true)"
)
_LIMIT_MAX = 2**63 - 1  # a bigint, what `LIMIT` takes
# Caverns' own changeset; its name is also the schema that holds the ledger.
OWN_CHANGESET_NAME = "caverns"
OUTCOME_APPLIED = "applied"
OUTCOME_FAILED = "failed"
OUTCOME_ACCEPTED = "accepted"
OUTCOME_BASELINE = "baseline"
# True only when the own table exists. Used by the own step that creates it (nozdormu) and by the components that
# read it, which refuse with it before that step ran.
LEDGER_EXISTS_SQL = "SELECT to_regclass('caverns.ledger') IS NOT NULL"
# True only when all five epoch tables exist. Used by the `epochs` own step's check (nozdormu) and by the epoch
# functions (`epochs`), which refuse with it before that step ran.
EPOCHS_EXISTS_SQL = (
    "SELECT to_regclass('caverns.epoch_table') IS NOT NULL AND to_regclass('caverns.epoch') IS NOT NULL"
    " AND to_regclass('caverns.epoch_source') IS NOT NULL AND to_regclass('caverns.epoch_row') IS NOT NULL"
    " AND to_regclass('caverns.epoch_deletion') IS NOT NULL"
)


def check_connection(connection: Connection) -> None:
    """Refuse a connection with autocommit on or with uncommitted writes; leave a clean one with no open transaction."""
    if connection.autocommit:
        raise CavernsError(
            "the connection has autocommit on; Caverns commits and rolls back itself, "
            "so pass a connection with autocommit off"
        )
    try:
        with cursor(connection) as cur:
            cur.execute(_CLEAN_TRANSACTION_SQL)
            row = cur.fetchone()
    except Exception as error:
        # No rollback here either: the caller decides what becomes of its failed transaction.
        raise CavernsError(
            "the connection cannot run a statement: its transaction has failed or the connection is lost; "
            "roll it back or reconnect before calling Caverns"
        ) from error
    if row is None or not row[0]:
        # No rollback: the caller's work must survive the refusal.
        raise CavernsError("the connection has uncommitted work; commit or roll it back before calling Caverns")
    connection.rollback()  # only reads so far: nothing is lost


def check_writable(connection: Connection) -> None:
    """Refuse a connection to a standby or to a session that cannot write; leave no open transaction.

    Read in a plain transaction, never `read_only`, which would make the read itself read-only. Called by every
    write after `check_connection`, so nothing is read or written first.
    """
    with cursor(connection) as cur:
        cur.execute(_WRITABLE_SQL)
        row = cur.fetchone()
    connection.rollback()
    if row is None:
        raise CavernsError("the connection cannot tell whether the database is writable")
    in_recovery, read_only_setting = row
    if in_recovery:
        raise CavernsError("the database is a standby (in recovery): Caverns writes only to a primary")
    if read_only_setting == "on":
        raise CavernsError(
            "the session is read-only (default_transaction_read_only is on): Caverns needs a session that can write"
        )


@contextmanager
def cursor(connection: Connection) -> Iterator[Cursor]:
    cur = connection.cursor()
    try:
        yield cur
    finally:
        cur.close()


def quietly(clean_up: Callable[..., object], *args: object) -> bool:
    """Run a clean-up step on the way out of a failure, whose error matters more; False when the step raised."""
    try:
        clean_up(*args)
    except Exception:
        return False
    return True


@contextmanager
def transaction(connection: Connection, *, repeatable_read: bool = False) -> Iterator[Cursor]:
    """One transaction: committed when the block ends, rolled back when it raises.

    A rollback that fails too (a lost connection) does not replace the block's error.
    READ COMMITTED unless *repeatable_read*: the caller then holds the lock already (`session_lock`).
    """
    try:
        with cursor(connection) as cur:
            # The ledger is re-read after the lock: that read needs a snapshot taken after the wait.
            cur.execute(_REPEATABLE_READ_SQL if repeatable_read else _READ_COMMITTED_SQL)
            yield cur
    except BaseException:
        quietly(connection.rollback)
        raise
    connection.commit()


@contextmanager
def read_only(connection: Connection, *, repeatable_read: bool = False) -> Iterator[Cursor]:
    """A read-only transaction that is always rolled back; with *repeatable_read* every read sees one snapshot.

    A rollback that fails after the block raised does not replace the block's error.
    """
    try:
        with cursor(connection) as cur:
            cur.execute(_READ_ONLY_SQL)
            if repeatable_read:
                cur.execute(_REPEATABLE_READ_SQL)
            yield cur
    except BaseException:
        quietly(connection.rollback)
        raise
    connection.rollback()


def sqlstate(error: BaseException) -> str | None:
    """The SQLSTATE of a driver's error (psycopg 3 `sqlstate`, psycopg2 `pgcode`), read without importing a driver."""
    code = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
    return code if isinstance(code, str) and code else None


def recorded_error(error: Exception) -> str:
    """What a `failed` row keeps of *error*: `<SQLSTATE>: <primary message>`, never DETAIL, HINT or CONTEXT.

    Read by duck typing (psycopg 3 `sqlstate`, psycopg2 `pgcode`, both `diag.message_primary`) so that no driver is
    imported; an error without them keeps the first line of its text, else its class name.
    """
    code = sqlstate(error)
    primary = getattr(getattr(error, "diag", None), "message_primary", None)
    if code and primary and isinstance(primary, str):
        return f"{code}: {primary}"
    lines = str(error).strip().splitlines()
    return lines[0].strip() if lines and lines[0].strip() else type(error).__name__


def _milliseconds(seconds: float) -> int:
    return round(seconds * MILLISECONDS)


def set_lock_timeout(cursor: Cursor, seconds: float | None) -> None:
    """Bound every lock wait of the transaction to *seconds*; None leaves the session's own setting."""
    if seconds is not None:
        cursor.execute(_LOCK_TIMEOUT_SQL, (f"{_milliseconds(seconds)}ms",))


def _poll_advisory_lock(cursor: Cursor, attempt: Callable[[], bool], lock_timeout: float | None) -> None:
    """Call *attempt*, at once and then about every `_LOCK_POLL_SECONDS`, until it takes Caverns' advisory lock.

    Raises `CavernsError` when *lock_timeout* seconds have passed (None: the session's own `lock_timeout`, which
    bounds nothing when 0) and the last attempt was refused; at least one attempt is made.
    """
    if lock_timeout is None:
        cursor.execute(_LOCK_TIMEOUT_MS_SQL)
        row = cursor.fetchone()
        seconds = row[0] / MILLISECONDS if row and row[0] else math.inf
    else:
        seconds = lock_timeout
    deadline = time.monotonic() + seconds
    while not attempt():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            waited = "" if lock_timeout is None else f" after {_seconds_text(lock_timeout)}"
            raise CavernsError(
                f"another Caverns run holds Caverns' advisory lock: gave up waiting{waited} (lock_timeout)"
            )
        time.sleep(min(_LOCK_POLL_SECONDS, remaining))


def _seconds_text(seconds: float) -> str:
    text = str(int(seconds)) if seconds == int(seconds) else str(seconds)
    return f"{text} second" if text == "1" else f"{text} seconds"


def lock(cursor: Cursor, *, lock_timeout: float | None = DEFAULT_LOCK_TIMEOUT) -> None:
    """Take Caverns' advisory lock until the transaction ends.

    Call it before the transaction, which must be READ COMMITTED, has done anything: a refused try rolls it back
    and starts it again (`_RESTART_SQL`). *lock_timeout* seconds (None: the session's own setting) bound the
    wait, and every later lock wait of the transaction; a wait that times out raises `CavernsError`.
    """

    def attempt() -> bool:
        if exists(cursor, _TRY_LOCK_SQL, (ADVISORY_LOCK_KEY,)):
            return True
        cursor.execute(_RESTART_SQL)
        return False

    _poll_advisory_lock(cursor, attempt, lock_timeout)
    set_lock_timeout(cursor, lock_timeout)


@contextmanager
def session_lock(
    connection: Connection, *, committed: str, lock_timeout: float | None = DEFAULT_LOCK_TIMEOUT
) -> Iterator[None]:
    """Hold Caverns' advisory lock for the session, taken and committed before the block begins.

    For a block that runs a REPEATABLE READ `transaction`: a `lock` inside it would take that transaction's
    snapshot before the lock is held (see `_READ_COMMITTED_SQL`), while this one commits first, so the snapshot
    comes after the lock is held. Also for a run of several transactions and statements outside one (`autocommit`),
    which no other Caverns writer may come between. *lock_timeout* bounds the wait as for `lock`, and nothing inside
    the block; every try is committed, so no snapshot is held between tries whatever the session's isolation level.
    The lock is released when the block ends. A session
    lock survives a rollback, so a failure while taking it (the server may have granted it) and a block that raised
    release it best-effort and let the error propagate (a lost connection frees the lock). A wait that times out
    releases nothing: every try was refused. A release that fails after the block succeeded (an error, or `false`
    from `pg_advisory_unlock`: the lock was not held, as behind a transaction-mode pooler) raises `CavernsError`
    that names *committed*, the block's work, which stands, and the cause.
    """
    try:
        with cursor(connection) as cur:

            def attempt() -> bool:
                granted = exists(cur, _TRY_SESSION_LOCK_SQL, (ADVISORY_LOCK_KEY,))
                connection.commit()
                return granted

            _poll_advisory_lock(cur, attempt, lock_timeout)
    except CavernsError:
        raise  # timed out: there is nothing to release
    except BaseException:
        quietly(_release_session_lock, connection)
        raise
    try:
        yield
    except BaseException:
        quietly(_release_session_lock, connection)
        raise
    try:
        held = _release_session_lock(connection)
    except Exception as error:
        raise CavernsError(_release_failure(committed, str(error).strip())) from error
    if not held:
        raise CavernsError(_release_failure(committed, "the lock was not held"))


@contextmanager
def autocommit(connection: Connection, *, lock_timeout: float | None) -> Iterator[Cursor]:
    """A cursor on the connection with autocommit on, for a statement that cannot run in a transaction.

    The connection is rolled back first (autocommit can only change while it is idle; the caller has committed
    its own work). *lock_timeout* seconds (None: the session's own setting) bound the statement's lock waits as
    the session setting, put back when the block ends; autocommit is switched off again whatever happens, after a
    transaction the statement itself left open (`BEGIN`) is rolled back. A statement run in autocommit cannot be
    rolled back: a failure leaves its partial effect. After a failure, neither that rollback, putting the setting
    back nor switching autocommit off replaces the block's error when it fails too.
    """
    connection.rollback()
    connection.autocommit = True
    try:
        with cursor(connection) as cur:
            saved = None
            if lock_timeout is not None:
                cur.execute(_CURRENT_LOCK_TIMEOUT_SQL)
                row = cur.fetchone()
                saved = row[0] if row else None
                cur.execute(_SESSION_LOCK_TIMEOUT_SQL, (f"{_milliseconds(lock_timeout)}ms",))
            try:
                yield cur
            except BaseException:
                quietly(_roll_back_in_autocommit, cur)  # first: a rollback would undo the setting put back
                if saved is not None:
                    quietly(cur.execute, _SESSION_LOCK_TIMEOUT_SQL, (saved,))
                raise
            _roll_back_in_autocommit(cur)
            if saved is not None:
                cur.execute(_SESSION_LOCK_TIMEOUT_SQL, (saved,))
    except BaseException:
        quietly(setattr, connection, "autocommit", False)
        raise
    connection.autocommit = False


def _roll_back_in_autocommit(cursor: Cursor) -> None:
    """End a transaction a statement opened under autocommit, where psycopg2's `rollback()` does nothing.

    `BEGIN` comes first so that the server logs no warning when none is open, the usual case.
    """
    cursor.execute(_BEGIN_SQL)
    cursor.execute(_ROLLBACK_SQL)


def _release_failure(committed: str, reason: str) -> str:
    return (
        f"{committed}, but releasing Caverns' advisory lock failed ({reason}): "
        "Caverns needs a direct connection or a session-mode pooler, not a transaction-mode one"
    )


def _release_session_lock(connection: Connection) -> bool:
    """Release the session lock; whether it was held (`pg_advisory_unlock` returns false when it was not)."""
    connection.rollback()
    with cursor(connection) as cur:
        cur.execute(_SESSION_UNLOCK_SQL, (ADVISORY_LOCK_KEY,))
        row = cur.fetchone()
    connection.commit()
    return bool(row and row[0])


def pin_search_path(cursor: Cursor) -> None:
    """Pin the search path to `pg_catalog` until the transaction ends, so `format_type` qualifies every name."""
    cursor.execute(_PIN_SEARCH_PATH_SQL)


def pin_output_settings(cursor: Cursor) -> None:
    """Pin the settings that shape how values print (time zone, interval and date style, float digits, bytea, money).

    Until the transaction ends, so what a snapshot stores does not depend on the session that took it.
    """
    cursor.execute(_PIN_OUTPUT_SETTINGS_SQL)


def pin_definition_settings(cursor: Cursor) -> None:
    """Pin the settings that shape how a catalog prints a definition: the output settings, identifier quoting and
    string literals.

    Until the transaction ends; the caller's session is untouched. The fingerprint reads under them, so its hash
    does not depend on the session that took it.
    """
    pin_output_settings(cursor)
    cursor.execute(_PIN_DEFINITION_SETTINGS_SQL)


def validate_limit(limit: object) -> None:
    """A row limit: None (all) or a positive integer up to the bigint maximum, never a bool."""
    if limit is None:
        return
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= _LIMIT_MAX:
        raise ChangesetError(f"limit must be a positive integer up to {_LIMIT_MAX}, not {limit!r}")


def validate_lock_timeout(value: object) -> None:
    """A lock timeout: None (the session's own) or a number of seconds from 1 ms to the integer limit.

    Checked on milliseconds computed without a float conversion of an int, so an int too large for a float is
    refused, not an `OverflowError`; NaN and infinity fail the comparison. A bool is not a number here.
    """
    if value is None:
        return
    if (
        not isinstance(value, int | float)
        or isinstance(value, bool)
        or not 1 <= value * MILLISECONDS <= _LOCK_TIMEOUT_MAX_MS
    ):
        raise ChangesetError(
            f"lock_timeout must be None or a number of seconds from {1 / MILLISECONDS} (1 ms) up to "
            f"{_LOCK_TIMEOUT_MAX_MS / MILLISECONDS}, not {reprlib.repr(value)}"
        )


def validate_name(kind: str, value: object) -> None:
    """A label or changeset name: a non-empty single line without surrounding whitespace."""
    if not isinstance(value, str):
        raise ChangesetError(f"{kind} {value!r} is not a string")
    if not value:
        raise ChangesetError(f"{kind} is empty")
    if value != value.strip():
        raise ChangesetError(f"{kind} {value!r} has surrounding whitespace")
    if len(value.splitlines()) != 1:
        raise ChangesetError(f"{kind} {value!r} spans more than one line")


def names(argument: str, values: Collection[str]) -> frozenset[str]:
    """*values* as a set; a bare string is refused because it would be read as its characters."""
    if values is None:
        raise ChangesetError(f"{argument} must be a collection of names, not None")
    if isinstance(values, str):
        raise ChangesetError(f"{argument} must be a collection of names, not the string {values!r}")
    return frozenset(values)


def exists(cursor: Cursor, sql: str, params: Sequence[Any] | None = None) -> bool:
    """Run a query that returns one boolean and say whether it is true; no row counts as false."""
    cursor.execute(sql, params)
    row = cursor.fetchone()
    return row is not None and bool(row[0])


def has_more_results(cursor: Cursor) -> bool:
    """Whether the statement the cursor ran produced a further result set (a second statement)."""
    nextset = getattr(cursor, "nextset", None)
    if not callable(nextset):
        return False
    try:
        return bool(nextset())
    except Exception:
        # NOTE: psycopg2 raises NotSupportedError here: such a driver cannot report further result sets,
        # so the one-statement rule is documented rather than detected there.
        return False


def run_check(cursor: Cursor, label: str, check: str) -> bool:
    """Run a step's check; it must be one statement returning one row with one boolean column."""
    try:
        cursor.execute(check)
        rows = cursor.fetchall()
        more = has_more_results(cursor)
    except Exception as error:
        raise ChangesetError(f"the check of step {label!r} failed: {error}") from error
    if more:
        raise ChangesetError(f"the check of step {label!r} must be one statement")
    if len(rows) == 1 and len(rows[0]) == 1 and isinstance(rows[0][0], bool):
        return rows[0][0]
    raise ChangesetError(f"the check of step {label!r} must return one row with one boolean column")
