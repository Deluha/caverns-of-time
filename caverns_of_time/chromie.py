"""Chromie, the command line: argument parsing, connection configuration and command dispatch.

Input: the command line and the `CAVERNS_DSN` environment variable (`timewalk` also reads `CAVERNS_SCRATCH_DSN`).
Output: console lines (`show`: the SQL alone) and an exit code (0 success, 1 a finding, 2 a usage or environment
error). This module holds command flow only; the work lives in the component modules. Contract:
`caverns_of_time/README.md`.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn, Protocol, TypeVar

from caverns_of_time import __version__, _dump, console, epochs, infinite, murozond, nozdormu, timewalking
from caverns_of_time._connection import DEFAULT_LOCK_TIMEOUT, recorded_error
from caverns_of_time.errors import (
    CavernsError,
    DriftRefused,
    GuardRefused,
    LedgerNotInstalled,
    PreflightRefused,
    StepFailed,
    TimewalkFailed,
)
from caverns_of_time.nozdormu import Connection

__all__ = ["main"]

ENV_DSN = "CAVERNS_DSN"
ENV_SCRATCH_DSN = "CAVERNS_SCRATCH_DSN"
EXIT_OK = 0
EXIT_FINDING = 1
EXIT_USAGE = 2
DEFAULT_LIMIT = 20
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_DEFAULT_SCHEMAS = "every schema but pg_*, information_schema and caverns"
_URI_SCHEMES = ("postgresql://", "postgres://")
# In an option but `password` and `options`, a sign that libpq read something else into it, a password perhaps. A
# user name may be an email address, so there an `@` is no sign, while a `:`, `/`, `,`, `|` or space (a password that
# was not split off) is one.
_MISREAD_MARKS = ("=", "@", ";", "&", "://")
_USER_MISREAD_MARKS = ("=", ":", ";", "&", "://", "/", ",", "|", " ")
# Said in place of the driver's message when that may quote part of the connection string, a password included.
_MALFORMED_DSN = (
    "the connection string is malformed or could not be read safely: percent-encode special characters in a URI's"
    " user name or password, and quote a value with spaces in the key=value form"
)
# Said in place of a message that may quote a connection string given as an argument (`_may_hold_dsn`).
_HIDDEN_ARGUMENTS = (
    "the arguments are wrong and may hold a connection string, so they are not shown: pass it after the command as one"
    f" quoted --dsn value, or set {ENV_DSN}"
)
_PASSWORD_KEY = re.compile(r"password[\s=:]", re.IGNORECASE)


def _may_hold_dsn(text: str) -> bool:
    """Whether *text* holds a sign of a connection string: a URI's `://`, or a password's key."""
    return "://" in text or _PASSWORD_KEY.search(text) is not None


class _Parser(argparse.ArgumentParser):
    """A parser whose error message never quotes what may be a connection string; `add_subparsers` uses it too."""

    def error(self, message: str) -> NoReturn:
        if _may_hold_dsn(message):
            message = _HIDDEN_ARGUMENTS
        super().error(message)


# Shared by every subcommand: each passes `parents=[_common]`.
_common = argparse.ArgumentParser(add_help=False)
_common.add_argument("--dsn", help=f"connection string (default: the {ENV_DSN} environment variable)")
_common.add_argument("--format", choices=("text", "json"), default="text", help="output format")


class _ClosableConnection(Connection, Protocol):
    """A connection the CLI opened itself, so it also closes it."""

    def close(self) -> object: ...


class UsageError(Exception):
    """A usage or environment problem; the CLI reports it and exits with code 2."""


_Number = TypeVar("_Number", int, float)


def _number_from(kind: Callable[[str], _Number], noun: str, minimum: int) -> Callable[[str], _Number]:
    """An argparse type: a number of *minimum* or more, converted by *kind* (`int` or `float`); *noun* names it."""

    def parse(text: str) -> _Number:
        try:
            value = kind(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not {noun}") from None
        if not value >= minimum:  # also refuses NaN
            raise argparse.ArgumentTypeError(f"{text!r} is less than {minimum}")
        return value

    return parse


def _integer_from(minimum: int) -> Callable[[str], int]:
    """An argparse type: an integer of *minimum* or more."""
    return _number_from(int, "an integer", minimum)


_non_negative_int = _integer_from(0)
_positive_int = _integer_from(1)
_non_negative_seconds = _number_from(float, "a number", 0)


def _table_name(text: str) -> tuple[str, str]:
    """An argparse type: SCHEMA.TABLE split at the first dot, both parts not empty."""
    schema, _, table = text.partition(".")
    if not schema or not table:
        raise argparse.ArgumentTypeError(f"expected SCHEMA.TABLE, got {text!r}")
    return schema, table


def _directory(text: str) -> str:
    """An argparse type: a path, refused when none exists there and it may be a connection string.

    A later message would quote it.
    """
    if _may_hold_dsn(text) and not os.path.exists(text):  # False, not an error, for a NUL byte or a name too long
        raise argparse.ArgumentTypeError(_HIDDEN_ARGUMENTS)
    return text


def _file(text: str) -> Path:
    """An argparse type: `_directory`'s check, as a `Path`."""
    return Path(_directory(text))


def build_parser() -> argparse.ArgumentParser:
    """Build the `chromie` parser; each subcommand sets `handler` with `set_defaults`."""
    # Declared as the base class so that `parents=[_common]` type-checks; the subcommands are `_Parser`s too.
    parser: argparse.ArgumentParser = _Parser(
        prog="chromie", description="the timeline of a PostgreSQL database: its ledger and drift"
    )
    parser.add_argument(
        "--version", action="version", version=f"chromie {__version__}", help="show the version and exit"
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    log = commands.add_parser("log", parents=[_common], help="show the ledger, newest first")
    log.add_argument("--changeset", help="only this changeset's rows")
    log.add_argument(
        "--limit",
        type=_non_negative_int,
        default=DEFAULT_LIMIT,
        help=f"the most rows to show (0: all; default: {DEFAULT_LIMIT})",
    )
    log.set_defaults(handler=_log)
    status = commands.add_parser(
        "status", parents=[_common], help="show the status of each step of a changeset directory"
    )
    status.add_argument(
        "directory", metavar="DIRECTORY", type=_directory, help="the directory of the changeset's .sql files"
    )
    status.add_argument("--changeset", help="the changeset name (default: the directory's name)")
    status.set_defaults(handler=_status)
    drift = commands.add_parser(
        "drift", parents=[_common], help="compare the live schema with the last recorded fingerprint"
    )
    drift.add_argument(
        "directory",
        nargs="?",
        metavar="DIRECTORY",
        type=_directory,
        help="the changeset directory whose applied steps' checks to run",
    )
    drift.add_argument("--changeset", help="the changeset name (default: the directory's name)")
    drift.add_argument("--schema", action="append", help="narrow the report to this schema (repeatable)")
    drift.set_defaults(handler=_drift)
    as_of = commands.add_parser("as-of", parents=[_common], help="show a table as it was at an epoch")
    as_of.add_argument("epoch", metavar="EPOCH", help="the epoch name")
    as_of.add_argument("table", metavar="SCHEMA.TABLE", type=_table_name, help="the table, schema-qualified")
    as_of.add_argument(
        "--limit",
        type=_non_negative_int,
        default=DEFAULT_LIMIT,
        help=f"the most rows to show (0: all; default: {DEFAULT_LIMIT})",
    )
    as_of.set_defaults(handler=_as_of)
    diff = commands.add_parser("diff", parents=[_common], help="compare two epochs row by row")
    diff.add_argument("old", metavar="OLD", help="the earlier epoch name")
    diff.add_argument("new", metavar="NEW", help="the later epoch name")
    diff.add_argument("--table", action="append", type=_table_name, help="compare only this table (repeatable)")
    diff.set_defaults(handler=_diff)
    epoch_list = commands.add_parser("epochs", parents=[_common], help="list the epochs, newest first")
    epoch_list.add_argument(
        "--limit",
        type=_non_negative_int,
        default=DEFAULT_LIMIT,
        help=f"the most rows to show (0: all; default: {DEFAULT_LIMIT})",
    )
    epoch_list.set_defaults(handler=_epochs)
    delete_epoch = commands.add_parser("delete-epoch", parents=[_common], help="delete epochs and their rows")
    delete_epoch.add_argument("epoch", nargs="+", metavar="EPOCH", help="an epoch name")
    delete_epoch.add_argument("--dry-run", action="store_true", help="report what would be deleted, delete nothing")
    delete_epoch.add_argument("--yes", action="store_true", help="skip the confirmation (required unattended)")
    delete_epoch.set_defaults(handler=_delete_epoch)
    walk = commands.add_parser(
        "timewalk", parents=[_common], help="rebuild the schema as of a ledger version in a scratch database"
    )
    walk.add_argument("version", metavar="VERSION", type=_positive_int, help="the ledger version to rebuild")
    walk.add_argument(
        "--scratch-dsn",
        help=f"connection string of the empty scratch database (default: the {ENV_SCRATCH_DSN} variable)",
    )
    walk.add_argument(
        "--changeset",
        dest="changesets",
        action="append",
        metavar="DIRECTORY",
        type=_directory,
        help="a changeset directory that supplies the steps the archive lacks (repeatable)",
    )
    walk.set_defaults(handler=_timewalk)
    show = commands.add_parser("show", parents=[_common], help="show the archived SQL of a ledger row")
    show.add_argument("version", metavar="VERSION", type=_positive_int, help="the ledger version to show")
    show.set_defaults(handler=_show)
    install = commands.add_parser(
        "install", parents=[_common], help="create or update the ledger: apply Caverns' own changeset"
    )
    install.set_defaults(handler=_install)
    apply = commands.add_parser(
        "apply", parents=[_common], help="apply the pending steps of a changeset directory to the database"
    )
    apply.add_argument(
        "directory", metavar="DIRECTORY", type=_directory, help="the directory of the changeset's .sql files"
    )
    apply.add_argument("--changeset", help="the changeset name (default: the directory's name)")
    for flag, meaning in (
        ("reapply", "run an edited or before-the-baseline step again and record it (repeatable)"),
        ("accept", "record a step as accepted without running it (repeatable)"),
        ("acknowledge", "run a step Murozond flags as not safe (repeatable)"),
    ):
        apply.add_argument(f"--{flag}", action="append", default=[], metavar="LABEL", help=meaning)
    apply.add_argument(
        "--on-drift",
        choices=("refuse", "warn"),
        default="refuse",
        help="when the live schema differs from the last fingerprint: refuse the run, or warn and record the drift",
    )
    apply.add_argument(
        "--lock-timeout",
        type=_non_negative_seconds,
        default=DEFAULT_LOCK_TIMEOUT,
        metavar="SECONDS",
        help=f"seconds to wait for a lock (0: the session's own; default: {DEFAULT_LOCK_TIMEOUT:g})",
    )
    apply.add_argument("--dry-run", action="store_true", help="show the plan, apply nothing")
    apply.add_argument("--yes", action="store_true", help="skip the confirmation (required unattended)")
    apply.set_defaults(handler=_apply)
    baseline = commands.add_parser(
        "baseline",
        parents=[_common],
        help="record an existing database as the starting point of a changeset directory, running nothing",
    )
    baseline.add_argument(
        "directory", metavar="DIRECTORY", type=_directory, help="the directory of the changeset's .sql files"
    )
    baseline.add_argument("--changeset", help="the changeset name (default: the directory's name)")
    baseline.add_argument("--through", metavar="LABEL", help="record the steps up to this one (default: every step)")
    baseline.add_argument(
        "--schema",
        action="append",
        dest="schemas",
        metavar="NAME",
        help=f"a schema to watch (repeatable; default: {_DEFAULT_SCHEMAS})",
    )
    baseline.add_argument(
        "--dump",
        type=_file,
        metavar="FILE",
        help="a plain-format, schema-only pg_dump file, kept for good (Timewalking restores it)",
    )
    baseline.add_argument("--dry-run", action="store_true", help="show the steps and schemas, record nothing")
    baseline.add_argument("--yes", action="store_true", help="skip the confirmation (required unattended)")
    baseline.set_defaults(handler=_baseline)
    return parser


def resolve_dsn(argument: str | None, environ: Mapping[str, str], variable: str = ENV_DSN) -> str | None:
    """Return the connection string: the argument, else the environment *variable* (`CAVERNS_DSN`), else None."""
    return argument or environ.get(variable) or None


def _may_quote_dsn(dsn: str) -> bool:
    """Whether the driver's message about a failed connection to *dsn* may hold part of a password.

    True when libpq cannot parse it, when an option other than `password` and `options` holds a `_MISREAD_MARKS`
    entry (`user`: a `_USER_MISREAD_MARKS` entry), when a URI has an `@` that may not end the user and password, and
    when a port is not a number up to 65535. A needless True only costs a less specific message; some misreadings pass
    (`caverns_of_time/README.md`).
    """
    from psycopg import ProgrammingError
    from psycopg.conninfo import conninfo_to_dict

    try:
        options = conninfo_to_dict(dsn)
    except ProgrammingError:
        return True
    if any(
        mark in str(value)
        for name, value in options.items()
        if name not in ("password", "options")
        for mark in (_USER_MISREAD_MARKS if name == "user" else _MISREAD_MARKS)
    ):
        return True
    if dsn.startswith(_URI_SCHEMES):
        rest = dsn.partition("://")[2]
        if rest.count("@") > 1 or "@" in rest.partition("/")[2]:
            return True
    # The length is tested before `int`, which refuses very long digit strings.
    return any(
        entry and not (len(entry) <= 5 and entry.isascii() and entry.isdigit() and int(entry) <= 65535)
        for entry in str(options.get("port") or "").split(",")
    )


def connect(dsn: str, *, target: str | None = None) -> _ClosableConnection:
    """Open a psycopg 3 connection (autocommit off).

    The failure message is the driver's, or `_MALFORMED_DSN` where that may hold part of a password (`_may_quote_dsn`,
    which does not detect every misreading). *target* names the database in it when it is not the main one (the
    scratch database).
    """
    try:
        import psycopg
    except ImportError as exc:
        raise UsageError("chromie needs the cli extra: pip install 'caverns-of-time[cli]'") from exc
    try:
        return psycopg.connect(dsn)
    except (psycopg.Error, UnicodeError) as exc:  # UnicodeError: a byte that is not UTF-8
        reason = _MALFORMED_DSN if isinstance(exc, UnicodeError) or _may_quote_dsn(dsn) else str(exc)
        raise UsageError(f"cannot connect{f' to {target}' if target else ''}: {reason}") from None


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(_TIME_FORMAT)


def _plural(count: int, noun: str) -> str:
    """`1 row`, `2 rows`."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _entry_json(entry: nozdormu.LedgerEntry) -> dict[str, object]:
    """One ledger row as JSON: every field, `recorded_at` as ISO 8601."""
    return {**asdict(entry), "recorded_at": entry.recorded_at.isoformat()}


def _written_table(entries: Sequence[nozdormu.LedgerEntry]) -> None:
    """Print the ledger rows a command just wrote."""
    console.table(["VERSION", "LABEL", "OUTCOME"], [(e.version, e.label, e.outcome) for e in entries], right=[0])


def _install(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie install`: create or update the ledger by applying Caverns' own changeset."""
    written = nozdormu.install(connection)
    if args.format == "json":
        console.emit_json({"rows": [_entry_json(e) for e in written]})
    elif written:
        _written_table(written)
        console.success(f"Install complete — {_plural(len(written), 'own step')} recorded.")
    else:
        console.info("Nothing to install — the ledger is up to date.")
    return EXIT_OK


def _action(step: nozdormu.StepStatus, args: argparse.Namespace) -> str:
    """What `apply` does with a step: `skip`, `accept`, `reapply`, `run`, or `refused` (the flags do not fit it).

    Mirrors `nozdormu._acknowledged` and `_plan`, so the two stay in step.
    """
    status, label = step.status, step.step.label
    statuses = nozdormu.Status
    if label in args.accept and status in (statuses.CONFLICT, statuses.UNKNOWN, statuses.BEFORE_BASELINE):
        return "accept"
    if label in args.reapply and status in (statuses.CONFLICT, statuses.BEFORE_BASELINE):
        return "reapply"
    if label not in args.accept and label not in args.reapply:
        if status is statuses.APPLIED:
            return "skip"
        if status is statuses.PENDING:
            return "run"
    return "refused"


_REFUSAL_HINTS = (
    (GuardRefused, "pass --acknowledge LABEL for each step to run it"),
    (
        PreflightRefused,
        "pass --reapply LABEL to run a conflict or before_baseline step again,"
        " or --accept LABEL to record a conflict, before_baseline or unknown step without running it",
    ),
    (DriftRefused, "pass --on-drift warn to apply anyway and record the drift"),
)  # GuardRefused first: it subclasses PreflightRefused


def _refusal_hint(error: CavernsError) -> str | None:
    """The flag that resolves a refusal of `apply`, None for any other error."""
    return next((hint for kind, hint in _REFUSAL_HINTS if isinstance(error, kind)), None)


def _print_plan(
    args: argparse.Namespace, name: str, statuses: Sequence[nozdormu.StepStatus], actions: Sequence[str]
) -> None:
    """Print the plan of `apply`: the `status` table with an ACTION column (JSON: each step with an `action`)."""
    risks = [murozond.classify(s.step.sql) for s in statuses]
    if args.format == "json":
        steps = [{**step, "action": action} for step, action in zip(_steps_json(statuses, risks), actions, strict=True)]
        console.emit_json({"changeset": name, "steps": steps})
    else:
        rows = [(*row, action) for row, action in zip(_step_rows(statuses, risks), actions, strict=True)]
        console.table(["LABEL", "STATUS", "VERSION", "RISK", "ACTION"], rows)


def _confirmed(args: argparse.Namespace, command: str, question: str) -> bool:
    """Ask *question* before *command* writes; a usage error unattended without `--yes`."""
    if args.yes:
        return True
    if not console.interactive():
        raise UsageError(f"{command} needs --yes when not run interactively")
    return console.confirm(question)


def _ledger_missing() -> UsageError:
    return UsageError("the ledger is not installed — run chromie install first.")


def _step_failed(label: str, version: int, error: str) -> None:
    """Report the step that failed and why."""
    console.error(f"Step failed: {label} (ledger version {version})\n{error}")


def _run_apply(args: argparse.Namespace, connection: Connection, changeset: nozdormu.Changeset) -> int:
    """Call `nozdormu.apply` and report; refusals name their flag (2), a failed step is a finding (1)."""
    try:
        written = nozdormu.apply(
            connection,
            changeset,
            reapply=args.reapply,
            accept=args.accept,
            acknowledge=args.acknowledge,
            on_drift=args.on_drift,
            lock_timeout=args.lock_timeout or None,
        )
    except StepFailed as exc:  # before main's CavernsError path: a failed step is a finding, not usage
        cause = recorded_error(exc.__cause__) if isinstance(exc.__cause__, Exception) else "no database error kept"
        _step_failed(exc.label, exc.version, cause)
        return EXIT_FINDING
    except CavernsError as exc:
        hint = _refusal_hint(exc)
        if hint is None:
            raise
        console.error(f"{exc}\n{hint}")
        return EXIT_USAGE
    if args.format == "json":
        console.emit_json({"changeset": changeset.name, "written": [_entry_json(e) for e in written]})
    elif not written:
        console.info(f"Nothing to apply — every step of changeset {changeset.name} is applied.")
    else:
        _written_table(written)
        console.success(f"Apply complete — {_plural(len(written), 'step')} recorded for changeset {changeset.name}.")
    return EXIT_OK


def _apply(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie apply`: apply a changeset directory's pending steps after showing the plan and confirming."""
    changeset = _directory_changeset(args.directory, args.changeset)
    try:
        statuses = nozdormu.preflight(connection, changeset)
    except LedgerNotInstalled:
        raise _ledger_missing() from None
    actions = [_action(s, args) for s in statuses]
    if all(a == "skip" for a in actions):  # the library still validates the flags' labels and writes nothing
        return _run_apply(args, connection, changeset)
    if args.dry_run or args.format == "text":
        _print_plan(args, changeset.name, statuses, actions)
    if args.dry_run:
        if args.format == "text":
            console.info("Dry run — nothing applied.")
        return EXIT_OK
    if "refused" in actions:  # the library's refusal names the flag; no confirmation for a run that cannot go on
        return _run_apply(args, connection, changeset)
    count = sum(a != "skip" for a in actions)
    if not _confirmed(args, "apply", f"Apply {_plural(count, 'step')} of changeset {changeset.name}?"):
        console.info("Aborted — no changes were made.")
        return EXIT_OK
    return _run_apply(args, connection, changeset)


def _baseline_labels(changeset: nozdormu.Changeset, through: str | None) -> list[str]:
    """The labels `baseline` records: the first through *through* (default every step); a usage error if absent.

    Mirrors `nozdormu._baseline_steps`, so the two stay in step.
    """
    labels = [step.label for step in changeset.steps]
    if through is None:
        return labels
    if through not in labels:
        raise UsageError(f"changeset {changeset.name!r} has no step {through!r} to baseline through")
    return labels[: labels.index(through) + 1]


def _baseline_dry_run(args: argparse.Namespace, name: str, labels: Sequence[str], schemas: str) -> int:
    """Report what `baseline` would record, record nothing; an unusable dump is refused as the real run does."""
    if args.dump is not None:
        _dump.load(args.dump)
    if args.format == "json":
        dump = None if args.dump is None else str(args.dump)
        console.emit_json({"changeset": name, "steps": labels, "schemas": args.schemas, "dump": dump})
        return EXIT_OK
    console.info(f"Would record {_plural(len(labels), 'step')} of changeset {name}: {', '.join(labels)}")
    console.info(f"Schemas watched: {schemas}")
    if args.dump is not None:
        console.info(f"Schema dump kept: {args.dump}")
    console.info("Dry run — nothing recorded.")
    return EXIT_OK


def _baseline(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie baseline`: record a database as a changeset's starting point after listing the steps and confirming."""
    changeset = _directory_changeset(args.directory, args.changeset)
    labels = _baseline_labels(changeset, args.through)
    try:
        nozdormu.history(connection, changeset=changeset.name, limit=1)  # before the prompt: a ledger is needed
    except LedgerNotInstalled:
        raise _ledger_missing() from None
    schemas = ", ".join(args.schemas) if args.schemas else _DEFAULT_SCHEMAS
    if args.dry_run:
        return _baseline_dry_run(args, changeset.name, labels, schemas)
    question = (
        f"Record {_plural(len(labels), 'step')} of changeset {changeset.name} through step {labels[-1]}"
        f" as already applied (schemas: {schemas})? A baseline cannot be undone."
    )
    if not _confirmed(args, "baseline", question):
        console.info("Aborted — no changes were made.")
        return EXIT_OK
    try:
        entry = nozdormu.baseline(connection, changeset, through=args.through, schemas=args.schemas, dump=args.dump)
    except LedgerNotInstalled:
        raise _ledger_missing() from None
    written = [e for e in nozdormu.history(connection, changeset=changeset.name)[::-1] if e.version <= entry.version]
    if args.format == "json":
        console.emit_json({"changeset": changeset.name, "written": [_entry_json(e) for e in written]})
        return EXIT_OK
    _written_table(written)
    first, last = written[0].version, written[-1].version
    versions = f"ledger version {first}" if first == last else f"ledger versions {first}–{last}"
    console.success(
        f"Baseline complete — changeset {changeset.name} recorded through step {labels[-1]}"
        f" ({versions}; schemas: {schemas})."
    )
    return EXIT_OK


def _log(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie log`: the ledger rows, newest first."""
    entries = nozdormu.history(connection, changeset=args.changeset, limit=args.limit or None)
    if args.format == "json":
        console.emit_json({"rows": [_entry_json(entry) for entry in entries]})
    elif not entries:
        scope = f"changeset {args.changeset} has no ledger rows" if args.changeset else "the ledger is empty"
        console.info(f"Nothing to show — {scope}.")
    else:
        rows = [(e.version, e.changeset, e.label, e.outcome, _utc(e.recorded_at), e.recorded_by) for e in entries]
        console.table(["VERSION", "CHANGESET", "LABEL", "OUTCOME", "RECORDED_AT (UTC)", "BY"], rows, right=[0])
    return EXIT_OK


def _directory_changeset(directory: str, name: str | None) -> nozdormu.Changeset:
    """The changeset of *directory*, named *name* or after the directory."""
    return nozdormu.Changeset.from_directory(name or Path(directory).resolve().name, directory)


def _step_rows(
    statuses: Sequence[nozdormu.StepStatus], risks: Sequence[murozond.Classification]
) -> list[tuple[str, str, int | None, str]]:
    """The (label, status, version, risk) row of each step, for `status` and the plan of `apply`."""
    return [
        (s.step.label, s.status.value, s.entry.version if s.entry else None, _risk_cell(risk))
        for s, risk in zip(statuses, risks, strict=True)
    ]


def _steps_json(
    statuses: Sequence[nozdormu.StepStatus], risks: Sequence[murozond.Classification]
) -> list[dict[str, object]]:
    """The JSON object of each step, for `status` and the plan of `apply`."""
    return [
        {
            "label": s.step.label,
            "status": s.status.value,
            "version": s.entry.version if s.entry else None,
            "risk": risk.risk.value,
            "findings": [asdict(f) for f in risk.findings],
        }
        for s, risk in zip(statuses, risks, strict=True)
    ]


def _status(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie status`: each step of a changeset directory against the ledger; 1 when a step is not applied."""
    changeset = _directory_changeset(args.directory, args.changeset)
    name = changeset.name
    statuses = nozdormu.preflight(connection, changeset)
    open_steps = [s for s in statuses if s.status is not nozdormu.Status.APPLIED]
    code = EXIT_FINDING if open_steps else EXIT_OK
    risks = [murozond.classify(s.step.sql) for s in statuses]
    if args.format == "json":
        console.emit_json({"changeset": name, "steps": _steps_json(statuses, risks)})
        return code
    console.table(["LABEL", "STATUS", "VERSION", "RISK"], _step_rows(statuses, risks))
    if open_steps:
        listed = ", ".join(f"{s.step.label} ({s.status.value})" for s in open_steps)
        console.error(f"{len(open_steps)} of {len(statuses)} steps of changeset {name} not applied: {listed}.")
    else:
        console.success(f"All {len(statuses)} steps of changeset {name} applied.")
    needing = [
        f"{s.step.label} ({risk.risk.value})"
        for s, risk in zip(statuses, risks, strict=True)
        if s.status not in (nozdormu.Status.APPLIED, nozdormu.Status.UNKNOWN) and risk.risk is not murozond.Risk.SAFE
    ]
    if needing:
        verb = "needs" if len(needing) == 1 else "need"
        console.warning(f"{_plural(len(needing), 'step')} {verb} an acknowledgement to apply: {', '.join(needing)}.")
    return code


def _risk_cell(classification: murozond.Classification) -> str:
    """A step's risk for the status table: the risk, then the distinct reasons of its findings when not safe."""
    if classification.risk is murozond.Risk.SAFE:
        return classification.risk.value
    reasons = ", ".join(dict.fromkeys(f.reason for f in classification.findings))
    return f"{classification.risk.value} ({reasons})"


_CHANGE_SYMBOLS = {"added": "+", "removed": "-", "changed": "~"}


def _difference_rows(differences: Sequence[infinite.Difference]) -> list[tuple[str, str, str]]:
    """The (symbol, kind, name) line of each schema difference."""
    return [(_CHANGE_SYMBOLS[d.change], d.kind, d.name) for d in differences]


def _drift(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie drift`: the live schema against the last recorded fingerprint; 1 when anything differs."""
    if args.directory is None and args.changeset:
        raise UsageError("--changeset needs a DIRECTORY")
    changeset = _directory_changeset(args.directory, args.changeset) if args.directory else None
    result = infinite.drift(connection, changeset, schemas=args.schema)
    disagreements = [(s.entry.changeset, s.step.label, s.entry.version) for s in result.disagreements if s.entry]
    found = bool(result.differences or result.disagreements)
    code = EXIT_FINDING if found else EXIT_OK
    if args.format == "json":
        console.emit_json(
            {
                "fingerprint_version": result.fingerprint_version,
                "schemas": list(result.schemas),
                "differences": [asdict(d) for d in result.differences],
                "disagreements": [
                    {"changeset": name, "label": label, "version": version} for name, label, version in disagreements
                ],
            }
        )
        return code
    version = result.fingerprint_version
    console.info(f"Comparing with the fingerprint at ledger version {version} (schemas: {', '.join(result.schemas)}).")
    rows = _difference_rows(result.differences)
    rows += [("~", "step", f"{name}/{label}: recorded applied, check now false") for name, label, _ in disagreements]
    console.table(None, rows)
    if found:
        console.error(f"Drift: {_plural(len(rows), 'difference')}.")
    else:
        console.success(f"No drift — the live schema matches the fingerprint at ledger version {version}.")
    return code


def _cell(value: object) -> str | None:
    """A value of a snapshotted row as a table cell: None stays None, a string as is, else its compact JSON."""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _as_of(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie as-of`: a table's rows as they were at an epoch."""
    schema, table = args.table
    at = epochs.as_of(connection, args.epoch, schema, table, limit=args.limit or None)
    taken_at, columns, row_count = at.epoch.taken_at, at.table.columns, at.table.row_count
    if args.format == "json":
        console.emit_json(
            {
                "epoch": at.epoch.name,
                "ledger_version": at.epoch.ledger_version,
                "taken_at": taken_at.isoformat(),
                "schema": schema,
                "table": table,
                "key": list(at.table.key),
                "columns": [asdict(column) for column in columns],
                "row_count": row_count,
                "rows": list(at.rows),
            }
        )
        return EXIT_OK
    console.info(
        f"{schema}.{table} at epoch {at.epoch.name} (ledger version {at.epoch.ledger_version},"
        f" taken {_utc(taken_at)} UTC): {_plural(row_count, 'row')}, key ({', '.join(at.table.key)})."
    )
    if at.rows:
        console.table([c.name for c in columns], [[_cell(row[c.name]) for c in columns] for row in at.rows])
    if len(at.rows) < row_count:
        console.info(f"Showing {len(at.rows)} of {row_count} rows — --limit 0 shows all.")
    return EXIT_OK


def _key_text(key: Mapping[str, object]) -> str:
    """A row's key as `id=42, code="x"`: each value as compact JSON."""
    return ", ".join(f"{name}={json.dumps(value, ensure_ascii=False)}" for name, value in key.items())


def _diff_lines(result: epochs.EpochDiff) -> list[tuple[str, str, str]]:
    """The (symbol, kind, name) line of each difference, table by table: the table, its columns, then its rows."""
    lines: list[tuple[str, str, str]] = []
    for t in result.tables:
        name = f"{t.schema}.{t.table}"
        if t.change != "changed":
            lines.append((_CHANGE_SYMBOLS[t.change], "table", name))
        for column in t.columns:
            detail = f": {column.old_type} → {column.new_type}" if column.change == "changed" else ""
            lines.append((_CHANGE_SYMBOLS[column.change], "column", f"{name}.{column.name}{detail}"))
        lines += [("+", "row", f"{name} ({_key_text(key)})") for key in t.added]
        lines += [("-", "row", f"{name} ({_key_text(key)})") for key in t.removed]
        lines += [("~", "row", f"{name} ({_key_text(row.key)}): {', '.join(row.old)}") for row in t.changed]
    return lines


def _diff(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie diff`: two epochs row by row; 1 when anything differs."""
    result = epochs.diff(connection, args.old, args.new, tables=args.table)
    code = EXIT_FINDING if result.tables else EXIT_OK
    if args.format == "json":
        console.emit_json(
            {
                "old": {"epoch": result.old.name, "ledger_version": result.old.ledger_version},
                "new": {"epoch": result.new.name, "ledger_version": result.new.ledger_version},
                "tables": [asdict(t) for t in result.tables],
            }
        )
        return code
    old, new = result.old, result.new
    console.info(
        f"Comparing epoch {old.name} (ledger version {old.ledger_version})"
        f" with {new.name} (ledger version {new.ledger_version})."
    )
    lines = _diff_lines(result)
    console.table(None, lines)
    if result.tables:
        console.error(f"{_plural(len(lines), 'difference')} in {_plural(len(result.tables), 'table')}.")
    else:
        console.success(f"No differences between epochs {old.name} and {new.name}.")
    return code


def _epoch_json(epoch: epochs.Epoch) -> dict[str, object]:
    """An epoch as the JSON of `epochs` and `delete-epoch`: its catalog row and its tables."""
    return {
        "epoch": epoch.epoch,
        "name": epoch.name,
        "ledger_version": epoch.ledger_version,
        "taken_at": epoch.taken_at.isoformat(),
        "taken_by": epoch.taken_by,
        "caverns_version": epoch.caverns_version,
        "deleted_at": epoch.deleted_at.isoformat() if epoch.deleted_at else None,
        "tables": [
            {
                "schema": t.schema,
                "table": t.table,
                "key": list(t.key),
                "columns": [asdict(column) for column in t.columns],
                "row_count": t.row_count,
            }
            for t in epoch.tables
        ],
    }


def _row_count(epoch: epochs.Epoch) -> int:
    return sum(table.row_count for table in epoch.tables)


def _epochs(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie epochs`: the epochs, newest first, deleted ones included."""
    found = epochs.catalog(connection, limit=args.limit or None)
    if args.format == "json":
        console.emit_json({"epochs": [_epoch_json(e) for e in found]})
    elif not found:
        console.info("Nothing to show — no epoch is recorded.")
    else:
        rows = [
            (
                e.epoch,
                e.name,
                e.ledger_version,
                _utc(e.taken_at),
                e.taken_by,
                len(e.tables),
                _row_count(e),
                _utc(e.deleted_at) if e.deleted_at else None,
            )
            for e in found
        ]
        headers = ["EPOCH", "NAME", "LEDGER", "TAKEN_AT (UTC)", "BY", "TABLES", "ROWS", "DELETED (UTC)"]
        console.table(headers, rows, right=[0, 2, 5, 6])
    return EXIT_OK


def _delete_epoch(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie delete-epoch`: delete epochs' rows after a confirmation."""
    plan = epochs.delete(connection, args.epoch, dry_run=True)  # the library validates, newest first
    if args.dry_run:
        if args.format == "json":
            console.emit_json({"epochs": [_epoch_json(e) for e in plan]})
            return EXIT_OK
        for e in plan:
            counted = f"{_plural(_row_count(e), 'row')} in {_plural(len(e.tables), 'table')}"
            console.info(f"Would delete epoch {e.name} ({counted}, taken {_utc(e.taken_at)} UTC).")
        console.info("Dry run — nothing deleted.")
        return EXIT_OK
    listed = ", ".join(e.name for e in plan)
    rows = _plural(sum(map(_row_count, plan)), "row")
    question = f"Delete {_plural(len(plan), 'epoch')} ({listed}) and their {rows}?"
    if not _confirmed(args, "delete-epoch", question):
        console.info("Aborted — no changes were made.")
        return EXIT_OK
    deleted = epochs.delete(connection, [e.name for e in plan])
    if args.format == "json":
        console.emit_json({"epochs": [_epoch_json(e) for e in deleted]})
    else:
        for e in deleted:
            console.success(
                f"Deleted epoch {e.name} ({_plural(_row_count(e), 'row')} in {_plural(len(e.tables), 'table')})."
            )
    return EXIT_OK


def _timewalk_json(result: timewalking.Timewalk) -> dict[str, object]:
    return {
        "version": result.version,
        "dump_version": result.dump_version,
        "replayed": [
            {"version": r.entry.version, "changeset": r.entry.changeset, "label": r.entry.label, "source": r.source}
            for r in result.replayed
        ],
        "skipped": [
            {"version": s.entry.version, "changeset": s.entry.changeset, "label": s.entry.label, "reason": s.reason}
            for s in result.skipped
        ],
        "fingerprint_version": result.fingerprint_version,
        "differences": [asdict(d) for d in result.differences],
    }


def _timewalk_rows(result: timewalking.Timewalk) -> list[tuple[int, str, str, str]]:
    """The replayed and the skipped rows in version order: (version, changeset, label, what became of it)."""
    rows = [(r.entry, r.source) for r in result.replayed] + [(s.entry, f"skipped ({s.reason})") for s in result.skipped]
    return [(e.version, e.changeset, e.label, fate) for e, fate in sorted(rows, key=lambda row: row[0].version)]


def _timewalk(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie timewalk`: rebuild the schema as of a ledger version in a scratch database and compare it with the
    fingerprint recorded there; 1 for a difference, a failed or accepted row left out, or a replay failure."""
    scratch_dsn = resolve_dsn(args.scratch_dsn, os.environ, ENV_SCRATCH_DSN)
    if scratch_dsn is None:
        raise UsageError(f"No scratch connection string — pass --scratch-dsn or set {ENV_SCRATCH_DSN}.")
    changesets = [_directory_changeset(directory, None) for directory in args.changesets or ()]
    scratch = connect(scratch_dsn, target="the scratch database")
    try:
        result = timewalking.timewalk(connection, scratch, args.version, changesets=changesets)
    except TimewalkFailed as exc:  # before main's CavernsError path: a replay failure is a finding, not usage
        _step_failed(exc.label, exc.version, exc.reason)
        console.warning("The scratch database is left as the failure left it.")
        return EXIT_FINDING
    finally:
        scratch.close()
    left_out = [s for s in result.skipped if s.reason in (timewalking.SKIPPED_FAILED, timewalking.SKIPPED_ACCEPTED)]
    code = EXIT_FINDING if result.differences or left_out else EXIT_OK
    if args.format == "json":
        console.emit_json(_timewalk_json(result))
        return code
    version = result.version
    console.info(f"Timewalk to ledger version {version} from the schema dump of version {result.dump_version}.")
    rows = _timewalk_rows(result)
    if rows:
        console.table(["VERSION", "CHANGESET", "LABEL", "REPLAYED"], rows, right=[0])
    else:
        console.info(f"Nothing to replay — no ledger row after the schema dump of version {result.dump_version}.")
    if left_out:
        console.warning(
            f"{_plural(len(left_out), 'failed or accepted row')} left out:"
            " the rebuilt schema may differ from the recorded one."
        )
    if result.fingerprint_version is None:
        console.info(f"No fingerprint recorded at version {version}: the rebuilt schema was not compared.")
        return code
    console.info(f"Comparing with the fingerprint at ledger version {result.fingerprint_version}.")
    console.table(None, _difference_rows(result.differences))
    if result.differences:
        console.error(f"Rebuild differs: {_plural(len(result.differences), 'difference')}.")
    else:
        console.success(f"The rebuilt schema matches the fingerprint recorded at version {version}.")
    return code


def _show(args: argparse.Namespace, connection: Connection) -> int:
    """`chromie show`: the SQL of a ledger row's step, as stored; 2 when none is archived or supplied."""
    shown = timewalking.show(connection, args.version)
    entry = shown.entry
    if shown.sql is None:
        console.error(
            f"Version {entry.version} (changeset {entry.changeset}, step {entry.label}) has no archived SQL"
            " — the row predates the step archive."
        )
        return EXIT_USAGE
    if args.format == "json":
        console.emit_json(
            {
                "version": entry.version,
                "changeset": entry.changeset,
                "label": entry.label,
                "checksum": entry.checksum,
                "outcome": entry.outcome,
                "source": shown.source,
                "sql": shown.sql,
            }
        )
    else:
        try:
            console.text(shown.sql)
        except UnicodeEncodeError:
            console.error(
                "stdout's encoding cannot write this SQL, so nothing was written: set PYTHONIOENCODING=utf-8"
                " or use --format json."
            )
            return EXIT_USAGE
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return the exit code."""
    try:
        with console.guarded_output():
            return _dispatch(argv)
    except OSError as exc:  # output that cannot be written (a full disk, say), at a write or at the flush on exit
        console.error(f"{type(exc).__name__}: {exc}")
        return EXIT_USAGE


def _dispatch(argv: Sequence[str] | None) -> int:
    """Parse the command line, connect and run the command; its exit code."""
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    args = build_parser().parse_args(argv)
    dsn = resolve_dsn(args.dsn, os.environ)
    if dsn is None:
        console.error(f"No connection string — pass --dsn or set {ENV_DSN}.")
        return EXIT_USAGE
    connection: _ClosableConnection | None = None
    try:
        connection = connect(dsn)
        return int(args.handler(args, connection))
    except (UsageError, CavernsError) as exc:
        console.error(str(exc))
        return EXIT_USAGE
    except Exception as exc:  # a driver, OS or unexpected error is an environment error, never a finding (exit 1)
        console.error(f"{type(exc).__name__}: {exc}")
        return EXIT_USAGE
    finally:
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
